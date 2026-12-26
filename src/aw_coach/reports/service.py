"""Canonical report storage with Markdown compatibility exports."""

from __future__ import annotations

import hashlib
import os
import tempfile
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, cast

from aw_coach.reports.analysis import (
    STALE,
    extract_block,
    insert_block,
    render_block,
    upsert_analysis,
)
from aw_coach.reports.documents import daily_report_key, weekly_report_key
from aw_coach.storage import ReportVersionConflict


def file_digest(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return "missing"


def report_state(document: Optional[Dict[str, Any]], path: Path) -> Dict[str, Any]:
    doc = document or {}
    state = {k: doc.get(k) for k in ("id", "version", "candidate_revision", "source_fingerprint")}
    digest = file_digest(path)
    return dict(
        **state,
        export_digest=digest,
        external_edit=bool(
            doc
            and digest != "missing"
            and digest != hashlib.sha256(doc["content_md"].encode("utf-8")).hexdigest()
        ),
    )


class ReportService:
    def __init__(self, config: Any, storage: Any):
        self.config = config
        self.storage = storage

    def get(self, kind: str, period_start: date) -> Optional[Dict[str, Any]]:
        key = self._key(kind, period_start)
        document = cast(
            Optional[Dict[str, Any]],
            self.storage.get_report_document(report_key=key),
        )
        if document is not None:
            return document
        legacy = self.export_path(kind, period_start)
        if not legacy.exists():
            return None
        content = legacy.read_bytes().decode("utf-8")
        period_end = self._period_end(kind, period_start)
        return cast(
            Dict[str, Any],
            self.storage.import_report_if_missing(
                report_key=key,
                kind=kind,
                period_start=period_start.isoformat(),
                period_end=period_end.isoformat(),
                content_md=content,
            ),
        )

    def get_by_id(self, report_id: int) -> Optional[Dict[str, Any]]:
        return cast(
            Optional[Dict[str, Any]],
            self.storage.get_report_document(report_id=report_id),
        )

    def list(self, kind: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        if kind is not None:
            self._validate_kind(kind)
        return cast(
            List[Dict[str, Any]],
            self.storage.list_report_documents(kind=kind, limit=limit),
        )

    def state(self, day: date) -> Dict[str, Any]:
        doc = self.storage.get_report_document(report_key=daily_report_key(day))
        return report_state(doc, self.export_path("daily", day))

    def analysis_base(self, current: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if current and current.get("candidate_revision"):
            return cast(
                Optional[Dict[str, Any]],
                self.storage.get_report_revision(current["id"], current["candidate_revision"]),
            )
        return current

    @staticmethod
    def compose_daily(
        previous: Optional[Dict[str, Any]],
        content_md: str,
        source_fingerprint: str,
        analysis: Optional[str],
    ) -> str:
        if previous:
            same = previous["source_fingerprint"] == source_fingerprint
            block = extract_block(previous["content_md"])
            if analysis is None and block:
                return insert_block(content_md, block if same else render_block(STALE))
            if (
                analysis is not None
                and same
                and previous.get("origin", previous.get("current_origin"))
                in ("analysis", "generated")
            ):
                content_md = previous["content_md"]
        return upsert_analysis(content_md, analysis) if analysis is not None else content_md

    def save_analysis(
        self,
        *,
        period_start: date,
        content_md: str,
        facts: Sequence[Dict[str, Any]],
        source_fingerprint: str,
        analysis: str,
        expected: Dict[str, Any],
    ) -> Dict[str, Any]:
        return self.save_generated(
            kind="daily",
            period_start=period_start,
            content_md=content_md,
            facts=facts,
            source_fingerprint=source_fingerprint,
            analysis=analysis,
            expected=expected,
        )

    def save_generated(
        self,
        *,
        kind: str,
        period_start: date,
        content_md: str,
        facts: Sequence[Dict[str, Any]],
        source_fingerprint: str,
        status: str = "final",
        analysis: Optional[str] = None,
        expected: Optional[Dict[str, Any]] = None,
        background: bool = False,
    ) -> Dict[str, Any]:
        values: Dict[str, Any] = dict(
            report_key=self._key(kind, period_start),
            kind=kind,
            period_start=period_start.isoformat(),
            period_end=self._period_end(kind, period_start).isoformat(),
            content_md=content_md,
            facts=list(facts),
            source_fingerprint=source_fingerprint,
            status=status,
        )
        if kind != "daily":
            saved = self.storage.save_generated_report(**values)
            self._export_document(saved)
            return cast(Dict[str, Any], saved)

        path = self.export_path(kind, period_start)
        current = self.storage.get_report_document(report_key=values["report_key"])
        state = report_state(current, path)
        if expected is not None and expected != state:
            raise ReportVersionConflict(current or {})
        if state["external_edit"]:
            raise ValueError("Markdown export was edited independently. Review before saving.")
        if analysis is not None:
            if expected is None:
                raise ValueError("Missing analysis snapshot")
            values["origin"] = "analysis"
            render_block(analysis)
        if not current and state["export_digest"] != "missing":
            current = self.get(kind, period_start)
            if not current or current["source_fingerprint"] != "legacy:" + state["export_digest"]:
                raise ReportVersionConflict(current or {})
            state = report_state(current, path)
            if state["external_edit"]:
                raise ValueError("Markdown changed during import")
        previous = self.analysis_base(current)
        if previous and previous["source_fingerprint"] != source_fingerprint and background:
            return cast(Dict[str, Any], current)
        values["content_md"] = self.compose_daily(
            previous, content_md, source_fingerprint, analysis
        )
        if (
            previous
            and previous["source_fingerprint"] == source_fingerprint
            and analysis is not None
            and previous.get("origin", previous.get("current_origin")) in ("analysis", "generated")
        ):
            values["facts"] = previous["facts"]
        saved = self.storage.save_checked_daily(state, **values)
        self._export_document(saved, state["export_digest"])
        return cast(Dict[str, Any], saved)

    def _before_edit(self, report_id: int) -> Optional[str]:
        doc = self.get_by_id(report_id)
        if not doc or doc["kind"] != "daily":
            return None
        state = report_state(
            doc, self.export_path("daily", date.fromisoformat(doc["period_start"]))
        )
        if state["external_edit"]:
            raise ValueError("Markdown export was edited independently. Review before saving.")
        return str(state["export_digest"])

    def reexport_daily(self, day: date, expected_digest: str) -> Path:
        doc = self.storage.get_report_document(report_key=daily_report_key(day))
        if not doc:
            raise ValueError("No canonical daily report")
        if expected_digest != "missing" and not any(
            hashlib.sha256(r["content_md"].encode("utf-8")).hexdigest() == expected_digest
            for r in self.revisions(doc["id"])
        ):
            raise ValueError("Unrecognized Markdown edits. Preserve the file before recovery.")
        return self._export_document(doc, expected_digest)

    def save_edit(
        self, report_id: int, content_md: str, *, expected_version: int
    ) -> Dict[str, Any]:
        digest = self._before_edit(report_id)
        document = cast(
            Dict[str, Any],
            self.storage.save_report_edit(report_id, content_md, expected_version=expected_version),
        )
        self._export_document(document, digest)
        return document

    def revisions(self, report_id: int) -> List[Dict[str, Any]]:
        return cast(List[Dict[str, Any]], self.storage.get_report_revisions(report_id))

    def restore(
        self,
        report_id: int,
        revision: int,
        *,
        expected_version: Optional[int] = None,
        expected_candidate: Optional[int] = None,
    ) -> Dict[str, Any]:
        digest = self._before_edit(report_id)
        document = cast(
            Dict[str, Any],
            self.storage.restore_report_revision(
                report_id,
                revision,
                expected_version=expected_version,
                expected_candidate=expected_candidate,
            ),
        )
        self._export_document(document, digest)
        return document

    def export_path(self, kind: str, period_start: date) -> Path:
        self._validate_kind(kind)
        return Path(self.config.reports_dir) / kind / f"{period_start.isoformat()}.md"

    def _export_document(
        self, document: Dict[str, Any], expected_digest: Optional[str] = None
    ) -> Path:
        target = self.export_path(
            str(document["kind"]), date.fromisoformat(str(document["period_start"]))
        )
        try:
            if expected_digest is not None:
                latest = self.get_by_id(document["id"])
                if not latest or latest["version"] != document["version"]:
                    raise ReportVersionConflict(latest or {})
                if file_digest(target) != expected_digest:
                    raise OSError("Markdown changed while saving")
                if (
                    expected_digest
                    == hashlib.sha256(document["content_md"].encode("utf-8")).hexdigest()
                ):
                    return target
            _atomic_write(target, str(document["content_md"]), expected_digest)
        except OSError as exc:
            raise ValueError(
                f"SQLite committed, Markdown export failed: {exc}. Use export-daily to retry."
            ) from exc
        return target

    @staticmethod
    def _validate_kind(kind: str) -> None:
        if kind not in {"daily", "weekly"}:
            raise ValueError("report kind must be daily or weekly")

    def _key(self, kind: str, period_start: date) -> str:
        self._validate_kind(kind)
        if kind == "daily":
            return daily_report_key(period_start)
        return weekly_report_key(period_start)

    def _period_end(self, kind: str, period_start: date) -> date:
        self._validate_kind(kind)
        return period_start if kind == "daily" else period_start + timedelta(days=6)


def _atomic_write(path: Path, content: str, expected_digest: Optional[str] = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if expected_digest is not None and file_digest(path) != expected_digest:
            raise OSError("Markdown changed before replace")
        os.replace(temporary, path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


__all__ = ["ReportService"]
