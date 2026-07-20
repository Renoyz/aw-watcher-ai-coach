"""Canonical report storage with Markdown compatibility exports."""

from __future__ import annotations

import os
import tempfile
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, cast

from aw_coach.reports.documents import daily_report_key, weekly_report_key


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
        content = legacy.read_text(encoding="utf-8")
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

    def save_generated(
        self,
        *,
        kind: str,
        period_start: date,
        content_md: str,
        facts: Sequence[Dict[str, Any]],
        source_fingerprint: str,
        status: str = "final",
    ) -> Dict[str, Any]:
        period_end = self._period_end(kind, period_start)
        document = cast(
            Dict[str, Any],
            self.storage.save_generated_report(
                report_key=self._key(kind, period_start),
                kind=kind,
                period_start=period_start.isoformat(),
                period_end=period_end.isoformat(),
                content_md=content_md,
                facts=list(facts),
                source_fingerprint=source_fingerprint,
                status=status,
            ),
        )
        self._export_document(document)
        return document

    def save_edit(
        self, report_id: int, content_md: str, *, expected_version: int
    ) -> Dict[str, Any]:
        document = cast(
            Dict[str, Any],
            self.storage.save_report_edit(
                report_id, content_md, expected_version=expected_version
            ),
        )
        self._export_document(document)
        return document

    def revisions(self, report_id: int) -> List[Dict[str, Any]]:
        return cast(
            List[Dict[str, Any]], self.storage.get_report_revisions(report_id)
        )

    def restore(
        self,
        report_id: int,
        revision: int,
        *,
        expected_version: Optional[int] = None,
    ) -> Dict[str, Any]:
        document = cast(
            Dict[str, Any],
            self.storage.restore_report_revision(
                report_id, revision, expected_version=expected_version
            ),
        )
        self._export_document(document)
        return document

    def export_path(self, kind: str, period_start: date) -> Path:
        self._validate_kind(kind)
        return Path(self.config.reports_dir) / kind / f"{period_start.isoformat()}.md"

    def _export_document(self, document: Dict[str, Any]) -> Path:
        target = self.export_path(
            str(document["kind"]), date.fromisoformat(str(document["period_start"]))
        )
        _atomic_write(target, str(document["content_md"]))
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


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


__all__ = ["ReportService"]
