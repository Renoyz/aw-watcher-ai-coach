"""Read-only comparison of raw local ActivityWatch data and stored coach records."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener

from aw_coach.analyzer import DISTRACTION_TYPES
from aw_coach.collector import DataCollector
from aw_coach.config import DEFAULT_CONFIG_PATH, DEFAULT_DATA_DIR, Config, tomllib
from aw_coach.day_snapshot import build_day_snapshot
from aw_coach.task_signals import TRUSTED_TASK_CONFIDENCE
from aw_coach.task_tracker import ORPHAN_SEC


class LocalReader(HTTPRedirectHandler):
    """Only GET from loopback. The ordinary AW client creates a queue and lock file."""

    def __init__(self) -> None:
        self.opener = build_opener(ProxyHandler({}), self)
        self.counts: Counter[str] = Counter()
        self.errors: list[str] = []

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None

    def get_buckets(self) -> Any:
        with self.opener.open("http://127.0.0.1:5600/api/0/buckets/", timeout=8) as r:
            return json.load(r)

    def get_events(self, bucket: str, *, start: Any, end: Any) -> list[Any]:
        from aw_core.models import Event

        query = urlencode(dict(start=start.isoformat(), end=end.isoformat(), limit=-1))
        url = f"http://127.0.0.1:5600/api/0/buckets/{quote(bucket, safe='')}/events?{query}"
        kind = bucket.split("_", 1)[0]
        try:
            with self.opener.open(url, timeout=12) as r:
                events = [Event(**row) for row in json.load(r)]
        except Exception:
            self.errors.append(kind)
            raise
        self.counts[kind] += len(events)
        if kind == "aw-coach-context":
            self.counts["cwd_context"] += sum(bool(e.data.get("process_cwd")) for e in events)
            self.counts["ssh_context"] += sum(bool(e.data.get("ssh_target")) for e in events)
            self.counts["git_context"] += sum(bool(e.data.get("git_repo")) for e in events)
        return events


def _stored(db: sqlite3.Connection, day: str) -> dict[str, Any]:
    def query(sql: str) -> Any:
        return db.execute(sql, (day,)).fetchone()

    sessions, seconds = query(
        "SELECT count(*),coalesce(sum(accumulated_sec),0) FROM task_sessions WHERE local_date=?"
    )
    items, points = query(
        "SELECT count(*),coalesce(sum(duration_sec=0),0) FROM work_content_items WHERE date=?"
    )
    snapshots, trusted = db.execute(
        """SELECT count(*), coalesce(sum(CASE WHEN json_valid(state_json)
           THEN json_extract(state_json,'$.state.task_confidence')>=? ELSE 0 END),0)
           FROM state_snapshots WHERE date(timestamp,'localtime')=?""",
        (TRUSTED_TASK_CONFIDENCE, day),
    ).fetchone()
    report = query("SELECT content_md FROM report_documents WHERE kind='daily' AND period_start=?")
    card = report[0].partition("## 明日启动卡")[2].split("\n## ")[0] if report else ""
    visual = query("SELECT count(*) FROM screenshot_events WHERE date(timestamp,'localtime')=?")
    return dict(
        day=day,
        stored_sessions=sessions,
        stored_seconds=round(seconds, 3),
        snapshots=snapshots,
        trusted_snapshots=trusted,
        visual=visual[0],
        content=items,
        point_items=points,
        reports=int(report is not None),
        legacy_noise=int("unknown mode persisted" in card.casefold()),
    )


def _replay(row: dict[str, Any], collector: DataCollector, cfg: Config) -> list[str]:
    snap = build_day_snapshot(date.fromisoformat(row["day"]), cfg, collector=collector)
    eligible = [
        s
        for s, rule in zip(snap.slices, snap.rules)
        if not s.is_afk and not rule.skip_analysis and rule.activity_type not in DISTRACTION_TYPES
    ]
    trusted = [
        s
        for s in eligible
        if s.task_id
        and not s.task_id.startswith("unknown:")
        and s.task_confidence >= TRUSTED_TASK_CONFIDENCE
    ]
    seconds = sum(s.accumulated_sec for s in snap.task_sessions)
    row.update(
        slices=len(snap.slices),
        eligible=len(eligible),
        trusted=len(trusted),
        effective_seconds=round(snap.analysis.effective_hours * 3600, 3),
        replay_sessions=len(snap.task_sessions),
        replay_seconds=round(seconds, 3),
    )
    reasons = []
    if not snap.slices:
        reasons.append("no_activity")
    elif not cfg.tasks.enabled:
        reasons.append("tasks_disabled")
    elif not eligible:
        reasons.append("no_eligible_activity")
    elif not trusted:
        reasons.append("no_trusted_identity")
        if row["trusted_snapshots"]:
            reasons.append("live_identity_not_reconstructed")
    elif not snap.task_sessions:
        reasons.append(f"segments_below_{ORPHAN_SEC}s")
    if not snap.task_sessions and row["stored_sessions"]:
        reasons.append("empty_replay_would_erase_records")
    if not row["stored_sessions"] and (row["snapshots"] or snap.task_sessions):
        reasons.append("missing_ledger_cause_unconfirmed")
    elif (
        len(snap.task_sessions) != row["stored_sessions"]
        or abs(seconds - row["stored_seconds"]) > 1
    ):
        reasons.append("ledger_differs")
    return reasons


def audit(root: Path, start: date, end: date) -> dict[str, Any]:
    source = root / "baseline"
    if source.is_dir():
        config = source / DEFAULT_CONFIG_PATH.name
    else:
        source, config = DEFAULT_DATA_DIR, DEFAULT_CONFIG_PATH
    # Do not call load_config (chmod), Storage in writable mode, or report auto-import.
    raw = tomllib.loads(config.read_text(encoding="utf-8")) if config.exists() else {}
    cfg = Config.model_validate({k: raw[k] for k in ("tasks", "analysis") if k in raw})
    uri = (source / "aw-coach.db").resolve().as_uri() + "?mode=ro"
    reader = LocalReader()
    rows = []
    with closing(sqlite3.connect(uri, uri=True)) as db, DataCollector(client=reader) as collector:
        db.execute("BEGIN")
        for offset in range((end - start).days + 1):
            day = (start + timedelta(days=offset)).isoformat()
            row = _stored(db, day)
            reader.counts.clear()
            reader.errors.clear()
            try:
                reasons = _replay(row, collector, cfg)
            except (OSError, TimeoutError) as exc:
                reasons = ["source_unavailable", type(exc).__name__]
            except Exception as exc:
                reasons = ["replay_failed", type(exc).__name__]
            if reader.errors:
                reasons.append("incomplete_source")
            row.update(
                raw=dict(reader.counts), failed_sources=reader.errors.copy(), reasons=reasons
            )
            rows.append(row)
    return {
        "ledger_source": "backup" if source == root / "baseline" else "local",
        "days": rows,
        "summary": dict(Counter(r for d in rows for r in d["reasons"])),
    }
