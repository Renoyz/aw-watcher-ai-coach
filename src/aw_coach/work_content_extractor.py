"""Build stable work-content candidates from screenshot metadata."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from aw_coach.task_models import TaskSession, WorkContent

SOURCE_VERSION = 2
MAX_CLUSTER_GAP_SECONDS = 15 * 60
MAX_EVIDENCE_ITEMS = 10
OCR_SNIPPET_LENGTH = 120


def extract_work_content_from_screenshot_events(
    events: Sequence[Dict[str, Any]],
    *,
    task_sessions: Optional[Sequence[object]] = None,
) -> List[WorkContent]:
    """Group screenshots by covering task session, then by contiguous app/title."""
    parsed_events = []
    for row in events:
        timestamp = _parse_datetime(row.get("timestamp"))
        if timestamp is not None and _reportable_event(row):
            parsed_events.append((timestamp, dict(row)))
    parsed_events.sort(key=lambda item: item[0])
    if not parsed_events:
        return []

    sessions: List[TaskSession] = []
    for raw_session in task_sessions or []:
        session = _coerce_session(raw_session)
        if session is not None:
            sessions.append(session)
    matched: Dict[str, Tuple[TaskSession, List[Tuple[datetime, Dict[str, Any]]]]] = {}
    unmatched: List[Tuple[datetime, Dict[str, Any]]] = []

    for timestamp, event in parsed_events:
        session = _covering_session(timestamp, sessions)
        if session is None:
            unmatched.append((timestamp, event))
            continue
        key = str(session.session_uid or f"{session.task_id}|{session.started_at.isoformat()}")
        matched.setdefault(key, (session, []))[1].append((timestamp, event))

    output = [_from_session(session, rows) for session, rows in matched.values()]
    output.extend(_from_unmatched(unmatched))
    output.sort(key=lambda item: item.started_at)
    return output


def _coerce_session(value: object) -> Optional[TaskSession]:
    if isinstance(value, TaskSession):
        return value
    if isinstance(value, dict):
        try:
            return TaskSession.from_dict(value)
        except (TypeError, ValueError):
            return None
    return None


def _covering_session(
    timestamp: datetime, sessions: Iterable[TaskSession]
) -> Optional[TaskSession]:
    candidates = []
    for session in sessions:
        start = _same_awareness(session.started_at, timestamp)
        raw_end = session.ended_at or session.last_observed_at or session.started_at
        end = _same_awareness(raw_end, timestamp)
        if start <= timestamp <= end:
            candidates.append(session)
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda item: (
            item.confidence,
            _same_awareness(item.started_at, timestamp),
        ),
    )


def _same_awareness(value: datetime, reference: datetime) -> datetime:
    if reference.tzinfo is None and value.tzinfo is not None:
        return value.replace(tzinfo=None)
    if reference.tzinfo is not None and value.tzinfo is None:
        return value.astimezone()
    return value


def _from_session(
    session: TaskSession, rows: List[Tuple[datetime, Dict[str, Any]]]
) -> WorkContent:
    reference = rows[0][0]
    day_start = reference.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = day_start + timedelta(days=1)
    session_start = _same_awareness(session.started_at, reference)
    raw_end = session.ended_at or session.last_observed_at or session.started_at
    session_end = _same_awareness(raw_end, reference)
    clipped_start = max(session_start, day_start)
    clipped_end = min(session_end, day_end)
    interval_duration = max(0.0, (clipped_end - clipped_start).total_seconds())
    duration = (
        min(session.accumulated_sec, interval_duration)
        if session.accumulated_sec > 0
        else interval_duration
    )
    return WorkContent(
        date=day_start.date().isoformat(),
        task_id=session.task_id,
        title=session.label,
        project=session.project,
        started_at=clipped_start.isoformat(),
        ended_at=clipped_end.isoformat(),
        duration_sec=duration,
        intent=session.intent,
        outcome=session.outcome,
        confidence=max(float(session.confidence or 0.0), _average_confidence(rows)),
        evidence=_evidence(rows),
        source_version=SOURCE_VERSION,
    )


def _from_unmatched(
    rows: List[Tuple[datetime, Dict[str, Any]]]
) -> List[WorkContent]:
    clusters: List[List[Tuple[datetime, Dict[str, Any]]]] = []
    for row in rows:
        if not clusters:
            clusters.append([row])
            continue
        previous = clusters[-1][-1]
        same_context = _context_key(previous[1]) == _context_key(row[1])
        within_gap = (row[0] - previous[0]).total_seconds() <= MAX_CLUSTER_GAP_SECONDS
        if same_context and within_gap:
            clusters[-1].append(row)
        else:
            clusters.append([row])
    return [_from_cluster(cluster) for cluster in clusters]


def _from_cluster(rows: List[Tuple[datetime, Dict[str, Any]]]) -> WorkContent:
    start, first = rows[0]
    end = rows[-1][0]
    from aw_coach.reports.quality import visual_result

    vision = visual_result(first)
    app = str(first.get("app") or "").strip()
    title = str(
        vision.get("task_label")
        or vision.get("activity")
        or first.get("title")
        or app
        or "Unnamed work block"
    ).strip()
    raw_id = f"{start.date().isoformat()}|{_context_key(first)}|{start.isoformat()}"
    task_id = "work-content:" + hashlib.sha1(raw_id.encode("utf-8")).hexdigest()[:16]
    return WorkContent(
        date=start.date().isoformat(),
        task_id=task_id,
        title=title,
        project=(str(vision["project_hint"]) if vision.get("project_hint") else None),
        started_at=start.isoformat(),
        ended_at=end.isoformat(),
        duration_sec=max(0.0, (end - start).total_seconds()),
        confidence=_average_confidence(rows),
        evidence=_evidence(rows),
        source_version=SOURCE_VERSION,
    )


def _context_key(event: Dict[str, Any]) -> Tuple[str, str]:
    return (_normalize(event.get("app")), _normalize(event.get("title")))


def _normalize(value: Any) -> str:
    return " ".join(str(value or "").split()).casefold()


def _evidence(rows: List[Tuple[datetime, Dict[str, Any]]]) -> List[Dict[str, Any]]:
    from aw_coach.reports.quality import visual_result, visual_screen_state

    output = []
    for timestamp, event in rows[:MAX_EVIDENCE_ITEMS]:
        item: Dict[str, Any] = {"time": timestamp.isoformat()}
        for key in (
            "app", "title", "content_type", "activity_type", "trigger_reason",
            "diff_ratio", "confidence",
        ):
            value = event.get(key)
            if value not in (None, ""):
                item[key] = value
        vision = visual_result(event)
        for key in (
            "activity",
            "summary",
            "task_label",
            "project_hint",
            "category",
            "confidence",
        ):
            value = vision.get(key)
            if value not in (None, ""):
                item[f"vision_{key}"] = value
        item["screen_state"] = visual_screen_state(event)
        snippet = " ".join(str(event.get("ocr_text") or "").split())
        if snippet:
            item["ocr_snippet"] = (
                snippet if len(snippet) <= OCR_SNIPPET_LENGTH
                else snippet[: OCR_SNIPPET_LENGTH - 3] + "..."
            )
        output.append(item)
    return output


def _average_confidence(rows: List[Tuple[datetime, Dict[str, Any]]]) -> float:
    from aw_coach.reports.quality import visual_result

    values = []
    for _timestamp, event in rows:
        vision = visual_result(event)
        raw_confidence = vision.get("confidence", event.get("confidence"))
        if raw_confidence is None:
            continue
        try:
            values.append(float(raw_confidence))
        except (TypeError, ValueError):
            pass
    return sum(values) / len(values) if values else 0.0


def _reportable_event(event: Dict[str, Any]) -> bool:
    from aw_coach.reports.quality import visual_quality

    return visual_quality(event) not in {
        "unavailable",
        "parse_failed",
        "processing",
    }


def _parse_datetime(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
