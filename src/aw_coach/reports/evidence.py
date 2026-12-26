"""Read a bounded, rule-only daily snapshot. Do not run generation or cache upserts."""

from __future__ import annotations

import hashlib
import json
import re
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from typing import Any, Dict, List, Optional
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener

from aw_coach.collector import DataCollector
from aw_coach.config import Config
from aw_coach.day_snapshot import _project_breakdown, _task_breakdown, build_day_snapshot
from aw_coach.reports.analysis import daily_fingerprint
from aw_coach.reports.documents import build_daily_report, daily_report_key
from aw_coach.reports.markdown import ReportGenerator
from aw_coach.reports.quality import visual_quality, visual_result
from aw_coach.reports.service import ReportService, report_state
from aw_coach.storage import Storage
from aw_coach.task_models import TaskSession
from aw_coach.time_utils import parse_stored_timestamp
from aw_coach.work_content_extractor import extract_work_content_from_screenshot_events
from aw_coach.work_content_summary import finalize_work_content_items

Data = Dict[str, Any]


class LocalReader(HTTPRedirectHandler):
    """The usual AW client creates queue files and may honor remote server settings."""

    def __init__(self) -> None:
        self.opener = build_opener(ProxyHandler({}), self)
        self.errors: List[str] = []

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None

    def _get(self, path: str) -> Any:
        with self.opener.open("http://127.0.0.1:5600/api/0/" + path, timeout=10) as response:
            return json.load(response)

    def get_buckets(self) -> Any:
        return self._get("buckets/")

    def get_events(self, bucket: str, *, start: datetime, end: datetime) -> List[Any]:
        from aw_core.models import Event

        query = urlencode(dict(start=start.isoformat(), end=end.isoformat(), limit=-1))
        try:
            rows = self._get(f"buckets/{quote(bucket, safe='')}/events?{query}")
            return [Event(**row) for row in rows]
        except (OSError, ValueError, TypeError, KeyError):
            self.errors.append(bucket.split("_", 1)[0])
            raise


@dataclass
class DailyEvidence:
    packet: Data
    markdown: str
    facts: List[Data]
    previous: Optional[Data] = None


_SENSITIVE = re.compile(
    r"(?i)://|@|(?:^|\W)(?:ou|om|oc|cli)_[\w-]+|(?:/|[a-z]:\\)[\w.~-]+|"
    r"(?:\d+\.){3}\d+|(?<!\d)1[3-9]\d{9}(?!\d)|password|token|secret|api.?key|"
    r"bearer|密码|凭据|私钥|密钥|sk-\S+|[\x00-\x1f`<>]|[a-zA-Z0-9_+/=-]{40,}"
)


def _safe(value: Any) -> str:
    text = str(value or "").strip()
    return "" if _SENSITIVE.search(text) else text[:180]


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


def _seconds(hours: Dict[str, float]) -> Dict[str, float]:
    seconds: Dict[str, float] = {}
    for key, value in hours.items():
        label = _safe(key) or "已隐藏"
        seconds[label] = seconds.get(label, 0) + value * 3600
    return {k: round(v, 6) for k, v in seconds.items()}


def _fragments(visual: List[Data], sessions: List[TaskSession]) -> List[Data]:
    candidates = extract_work_content_from_screenshot_events(visual, task_sessions=sessions)
    items = finalize_work_content_items(candidates, rule_only=True)
    result = []
    for item in items:
        row = item.to_dict()
        public = {
            k: _safe(row.get(k))
            for k in ("title", "summary", "next_step", "project", "intent", "outcome")
        }
        if not (public["title"] or public["summary"]):
            continue
        result.append(
            dict(
                **public,
                started_at=row["started_at"],
                ended_at=row["ended_at"],
                duration_sec=row["duration_sec"],
                confidence=row["confidence"],
                task_id="fragment-" + _digest(row)[:16],
            )
        )
    return result


def collect(config: Config, day: date, cutoff: Optional[str] = None) -> DailyEvidence:
    now = datetime.now().astimezone()
    end = (
        datetime.fromisoformat(cutoff).astimezone()
        if cutoff
        else min(now, datetime.combine(day + timedelta(days=1), time.min).astimezone())
    )
    if (
        end > now
        or not datetime.combine(day, time.min).astimezone()
        <= end
        <= datetime.combine(day + timedelta(days=1), time.min).astimezone()
    ):
        raise ValueError("Invalid local date or cutoff")
    key = day.isoformat()
    reader = LocalReader()
    issues = reader.errors
    with ExitStack() as stack:
        db = None
        if config.db_path.exists():
            db = stack.enter_context(Storage(config.db_path, readonly=True))
            db._conn.execute("BEGIN")
        doc = db.get_report_document(report_key=daily_report_key(day)) if db else None
        previous = ReportService(config, db).analysis_base(doc) if db else None
        state = report_state(doc, config.reports_dir / "daily" / f"{key}.md")
        confirmations = db.confirmations(key) if db else []
        truncated = 0
        visual = []
        observations = []
        if db:
            for row in db.get_screenshot_events(key, limit=1000):
                if parse_stored_timestamp(row["timestamp"]) >= end:
                    continue
                observations.append(row)
                if visual_quality(row, min_confidence=config.vision.min_confidence) == "usable":
                    # The general extractor falls back to window titles and OCR.
                    # Pass an allowlist so a private title cannot become a published heading.
                    v = visual_result(row)
                    visual.append(
                        dict(
                            id=row["id"],
                            timestamp=row["timestamp"],
                            vision_status="ok",
                            app=_safe(row.get("app")),
                            title=_safe(v.get("task_label") or v.get("activity")),
                            vision={
                                k: _safe(v.get(k))
                                for k in (
                                    "task_label",
                                    "activity",
                                    "summary",
                                    "project_hint",
                                    "category",
                                )
                            }
                            | {"confidence": v.get("confidence"), "screen_state": "active"},
                        )
                    )
            if len(observations) == 1000:
                truncated = max(
                    0, db.get_screenshot_source_state(key, before=end)["source_event_count"] - 1000
                )
            if truncated:
                issues.append("visual_limit")
    if state["external_edit"]:
        issues.append("external_edit")
    packet: Data = dict(
        date=key,
        cutoff=end.isoformat(),
        timezone=end.tzname(),
        document=state,
        usable=False,
        issues=issues,
        source="activitywatch_loopback",
    )
    try:
        with DataCollector(client=reader) as collector:
            snap = build_day_snapshot(
                day,
                config,
                collector=collector,
                end=end,
                confirmations=confirmations,
                observations=observations,
                truncated=truncated,
            )
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        issues.append("activitywatch_unavailable:" + type(exc).__name__)
        return DailyEvidence(packet, "", [])
    a = snap.analysis
    packet["quality"] = a.quality
    packet["effective_seconds"] = round(a.effective_hours * 3600, 6) if snap.slices else None
    if a.quality["pending_confirmations"]:
        issues.append("unmatched_confirmation")
    if a.quality["unknown_seconds"]:
        issues.append("afk_unknown")
    if not snap.slices or a.effective_hours <= 0:
        issues.append("no_effective_activity")
        return DailyEvidence(packet, "", [])
    sessions = [
        replace(
            t,
            label=_safe(t.label) or "未归属任务",
            project=_safe(t.project) or None,
            intent=_safe(t.intent),
            outcome=_safe(t.outcome),
        )
        for t in snap.task_sessions
    ]
    projects = _project_breakdown(sessions, a.effective_hours)
    a.task_breakdown = _task_breakdown(sessions, a.effective_hours)
    timeline = [
        dict(
            id="session-" + _digest(t.session_uid)[:16],
            label=_safe(t.label),
            project=_safe(t.project),
            start=t.started_at.isoformat(),
            end=t.ended_at.isoformat() if t.ended_at else None,
            seconds=t.accumulated_sec,
            confidence=t.confidence,
            outcome=_safe(t.outcome),
        )
        for t in sessions
    ]
    if sum(t.accumulated_sec for t in sessions) > a.effective_hours * 3600 + 1:
        issues.append("task_totals_scaled")
    fragments = _fragments(visual, sessions)
    summaries = [
        dict(
            id="visual-" + str(v["id"]),
            at=v["timestamp"],
            summary=_safe(visual_result(v).get("summary")),
        )
        for v in visual
        if _safe(visual_result(v).get("summary"))
    ]
    packet.update(
        usable=True,
        effective_seconds=round(a.effective_hours * 3600, 6),
        deep_work_seconds=round(a.deep_work_hours * 3600, 6),
        focus_score=a.focus_score,
        focus_confidence=a.focus_confidence,
        switches=a.switch_count,
        task_switches=a.task_switch_count,
        activity_seconds=_seconds(a.activity_breakdown),
        project_seconds=_seconds(projects),
        task_seconds=_seconds(a.task_breakdown),
        task_source="replay",
        task_coverage=a.task_coverage,
        timeline=timeline,
        fragments=fragments,
        visual=summaries,
        slices=len(snap.slices),
    )
    markdown, facts = build_daily_report(
        ReportGenerator(config),
        day,
        a,
        project_breakdown=projects,
        work_content_items=fragments,
        use_ai=False,
    )
    payload = [fact.to_dict() for fact in facts]
    packet["fingerprint"] = daily_fingerprint(
        day, a, snap.project_breakdown, snap.task_sessions, observations
    )
    packet["snapshot_fingerprint"] = _digest(
        [snap.source_fingerprint, timeline, fragments, summaries, payload]
    )
    return DailyEvidence(packet, markdown, payload, previous)
