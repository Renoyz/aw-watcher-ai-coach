"""Deterministic per-day analysis shared by reports and history repair."""

from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional

from aw_coach.analyzer import DISTRACTION_TYPES, AnalysisResult, PatternAnalyzer
from aw_coach.collector import ActivitySlice, DataCollector
from aw_coach.config import AnalysisConfig, Config
from aw_coach.reports.quality import visual_quality
from aw_coach.rules.engine import RuleEngine, RuleResult
from aw_coach.task_models import TaskEvidence, TaskSession
from aw_coach.task_signals import TRUSTED_TASK_CONFIDENCE, annotate_task_slices
from aw_coach.task_tracker import ORPHAN_SEC
from aw_coach.time_utils import parse_stored_timestamp

UNASSIGNED_TASK_LABEL = "未归属任务"
UNASSIGNED_PROJECT_LABEL = "未归属项目"


@dataclass
class DayAnalysisSnapshot:
    target: date
    slices: List[ActivitySlice]
    rules: List[RuleResult]
    analysis: AnalysisResult
    task_sessions: List[TaskSession]
    task_breakdown: Dict[str, float]
    project_breakdown: Dict[str, float]
    visual_events: List[Dict[str, Any]]
    inbox_items: List[Dict[str, Any]]
    source_fingerprint: str


def build_task_sessions_from_slices(
    slices: List[ActivitySlice],
    rules: List[RuleResult],
    *,
    heartbeat_gap_tolerance_seconds: int = 10,
) -> List[TaskSession]:
    """Replay stable task sessions using observed slice durations only."""
    sessions: List[TaskSession] = []
    current: Optional[TaskSession] = None

    def finish_current() -> None:
        nonlocal current
        if current is None:
            return
        if (
            current.accumulated_sec >= ORPHAN_SEC
            or current.blockers
            or current.source.get("user_confirmed")
        ):
            current.outcome = "blocked" if current.blockers else "progressed"
            sessions.append(current)
        current = None

    for item, rule in sorted(zip(slices, rules), key=lambda pair: pair[0].start):
        if (
            item.is_afk
            or getattr(rule, "skip_analysis", False)
            or rule.activity_type in DISTRACTION_TYPES
        ):
            finish_current()
            continue

        task_id = getattr(item, "task_id", None)
        label = getattr(item, "task_label", None)
        if not task_id or str(task_id).startswith("unknown:"):
            finish_current()
            continue
        if float(getattr(item, "task_confidence", 0.0) or 0.0) < TRUSTED_TASK_CONFIDENCE:
            finish_current()
            continue

        gap = 0.0
        if current is not None and current.ended_at is not None:
            gap = (item.start - current.ended_at).total_seconds()
        if (
            current is None
            or current.task_id != task_id
            or current.source.get("confirmed_uid") != item.confirmed_uid
            or gap > heartbeat_gap_tolerance_seconds
        ):
            finish_current()
            current = TaskSession(
                task_id=str(task_id),
                label=str(label or task_id),
                project=(
                    getattr(item, "semantic_project", None) or getattr(item, "git_repo", None)
                ),
                intent=rule.activity_type,
                started_at=item.start,
                ended_at=item.end,
                last_observed_at=item.end,
                accumulated_sec=0.0,
                confidence=float(getattr(item, "task_confidence", 0.0) or rule.confidence),
                source=_slice_task_source(item, rule),
            )

        if item.confirmed_uid:
            _merge_evidence(current, [TaskEvidence("user_confirmation", current.label, 1.0)])
        current.ended_at = item.end
        current.last_observed_at = item.end
        current.accumulated_sec += max(0.0, float(item.duration or 0.0))
        current.confidence = max(
            current.confidence,
            float(getattr(item, "task_confidence", 0.0) or rule.confidence),
        )
        if rule.activity_type not in current.modes:
            current.modes.append(rule.activity_type)
        _merge_evidence(
            current,
            [
                TaskEvidence("rule", rule.activity_type, rule.confidence),
                *(
                    [TaskEvidence("git", str(item.git_branch), current.confidence)]
                    if getattr(item, "git_branch", None)
                    else []
                ),
                *(
                    [TaskEvidence("url", str(item.web_url), current.confidence)]
                    if item.web_url
                    else []
                ),
            ],
        )
        current.source.update(_slice_task_source(item, rule))

    finish_current()
    return sessions


def _apply_confirmations(
    slices: List[ActivitySlice],
    rules: List[RuleResult],
    rows: List[Dict[str, Any]],
    end: datetime,
    tolerance: int = 10,
) -> tuple[List[ActivitySlice], List[RuleResult], int, int]:
    from aw_coach.task_models import stable_session_uid

    windows = []
    for row in rows:
        left = parse_stored_timestamp(row["started_at"])
        right = min(end, parse_stored_timestamp(row["ended_at"])) if row["ended_at"] else end
        if left < end:
            windows.append((left, right, row))
    if not windows:
        return slices, rules, 0, 0
    # A time overlap alone is ambiguous when the same task stopped and restarted.
    runs: List[tuple[datetime, datetime, str]] = []
    for item, rule in zip(slices, rules):
        if (
            item.is_afk
            or rule.skip_analysis
            or rule.activity_type in DISTRACTION_TYPES
            or not item.task_id
        ):
            continue
        start, stop = item.start.astimezone(), item.end.astimezone()
        if (
            runs
            and runs[-1][2] == item.task_id
            and (start - runs[-1][1]).total_seconds() <= tolerance
        ):
            runs[-1] = (runs[-1][0], stop, item.task_id)
        else:
            runs.append((start, stop, item.task_id))
    resolved = []
    for left, right, row in windows:
        spans = [(a, b) for a, b, task in runs if task == row["task_id"] and a < right and b > left]
        direct_spans = [
            (a, b) for a, b in spans if stable_session_uid(row["task_id"], a) == row["session_uid"]
        ]
        choices_for_row = direct_spans or spans
        if len(choices_for_row) == 1:
            a, b = choices_for_row[0]
            resolved.append((max(a, left), min(b, right), row))
    out, labels, matched = [], [], set()
    for item, rule in zip(slices, rules):
        start, stop = item.start.astimezone(), item.end.astimezone()
        overlaps = [(a, b, r) for a, b, r in resolved if a < stop and b > start]
        if (
            item.is_afk
            or rule.skip_analysis
            or rule.activity_type in DISTRACTION_TYPES
            or not overlaps
        ):
            out.append(item)
            labels.append(rule)
            continue
        edges = sorted(
            {start, stop} | {p for a, b, _ in overlaps for p in (a, b) if start < p < stop}
        )
        uid = stable_session_uid(item.task_id or "", start)
        for a, b in zip(edges, edges[1:]):
            part = replace(item, start=a, end=b, duration=(b - a).total_seconds())
            candidates = [r for left, right, r in overlaps if left <= a and right >= b]
            direct = [r for r in candidates if r["session_uid"] == uid]
            choices = direct or [r for r in candidates if r["task_id"] == item.task_id]
            if len(choices) == 1:
                record = choices[0]
                part.task_label = record["label"]
                part.task_confidence = 1.0
                part.confirmed_uid = record["session_uid"]
                matched.add(part.confirmed_uid)
            out.append(part)
            labels.append(rule)
    return out, labels, len(matched), len(windows) - len(matched)


def build_day_snapshot(
    target: date,
    config: Config,
    *,
    collector: Optional[DataCollector] = None,
    storage: Any = None,
    end: Optional[datetime] = None,
    raw: Optional[List[ActivitySlice]] = None,
    confirmations: Optional[List[Dict[str, Any]]] = None,
    observations: Optional[List[Dict[str, Any]]] = None,
    truncated: int = 0,
) -> DayAnalysisSnapshot:
    start = datetime.combine(target, datetime.min.time())
    midnight = start + timedelta(days=1)
    range_end = (end or (datetime.now() if target == date.today() else midnight)).astimezone()
    if raw is None:
        if collector is None:
            with DataCollector() as client:
                raw = client.fetch_range(start, range_end)
        else:
            raw = collector.fetch_range(start, range_end)
    slices = [replace(item) for item in raw]
    engine = RuleEngine.with_all_rules()
    rules = [engine.classify(s.primary_app, s.primary_title, s.web_url) for s in slices]
    settings = getattr(config, "analysis", None) or AnalysisConfig()
    matched = pending = 0
    tasks = getattr(config, "tasks", None)
    if tasks and tasks.enabled:
        if tasks.user_task_date and tasks.user_task_date != target.isoformat():
            tasks = tasks.model_copy(update={"user_task_id": "", "user_task_label": ""})
        annotate_task_slices(slices, rules, tasks)
        if confirmations is None and hasattr(storage, "confirmations"):
            confirmations = storage.confirmations(target.isoformat())
        slices, rules, matched, pending = _apply_confirmations(
            slices, rules, confirmations or [], range_end, settings.heartbeat_gap_tolerance_seconds
        )
    analyzer = PatternAnalyzer(settings)
    analysis = analyzer.analyze(slices, rules)
    analysis.report_date = target
    eligible = [
        (segment, rule)
        for item, rule in zip(slices, rules)
        if analyzer._activity_type(item, rule) not in DISTRACTION_TYPES
        for segment in analyzer._analysis_segments(item, rule)
    ]
    sessions = build_task_sessions_from_slices(
        [s for s, _ in eligible],
        [r for _, r in eligible],
        heartbeat_gap_tolerance_seconds=settings.heartbeat_gap_tolerance_seconds,
    )
    task_breakdown = _task_breakdown(sessions, analysis.effective_hours)
    project_breakdown = _project_breakdown(sessions, analysis.effective_hours)
    analysis.task_breakdown = task_breakdown
    analysis.project_breakdown = project_breakdown
    if observations is None:
        observations = _load_visual_events(storage, target)
        if hasattr(storage, "get_screenshot_source_state") and len(observations) == 1000:
            truncated = max(
                0,
                storage.get_screenshot_source_state(target.isoformat(), before=range_end)[
                    "source_event_count"
                ]
                - 1000,
            )
    visual_events = [r for r in observations if parse_stored_timestamp(r["timestamp"]) < range_end]
    inbox_items = _load_day_inbox(storage, target)
    window_sec = sum(s.duration for s in slices)
    unknown = sum(s.duration for s in slices if s.presence == "unknown" and not s.is_afk)
    hours = analysis.effective_hours
    confidence = getattr(getattr(config, "vision", None), "min_confidence", 0.55)
    counts = Counter(visual_quality(v, min_confidence=confidence) for v in visual_events)
    analysis.quality = dict(
        window_seconds=window_sec,
        unknown_seconds=unknown,
        afk_coverage=1 - unknown / window_sec if window_sec else None,
        task_coverage=1 - task_breakdown.get(UNASSIGNED_TASK_LABEL, 0) / hours if hours else None,
        project_coverage=1 - project_breakdown.get(UNASSIGNED_PROJECT_LABEL, 0) / hours
        if hours
        else None,
        visual=dict(counts, truncated=truncated),
        matched_confirmations=matched,
        pending_confirmations=pending,
        latest_window=slices[-1].end.isoformat() if slices else None,
        latest_visual=visual_events[-1]["timestamp"] if visual_events else None,
        gap_seconds=sum(
            max(0.0, (b.start - a.end).total_seconds())
            for a, b in zip(slices, slices[1:])
            if (b.start - a.end).total_seconds() > settings.heartbeat_gap_tolerance_seconds
        ),
    )
    fingerprint = _snapshot_fingerprint(
        target,
        slices,
        rules,
        analysis,
        sessions,
        visual_events,
        inbox_items,
    )
    return DayAnalysisSnapshot(
        target=target,
        slices=slices,
        rules=rules,
        analysis=analysis,
        task_sessions=sessions,
        task_breakdown=task_breakdown,
        project_breakdown=project_breakdown,
        visual_events=visual_events,
        inbox_items=inbox_items,
        source_fingerprint=fingerprint,
    )


def _task_breakdown(sessions: List[TaskSession], effective_hours: float) -> Dict[str, float]:
    totals: Dict[str, float] = defaultdict(float)
    for session in sessions:
        totals[session.label] += max(0.0, session.accumulated_sec)
    effective_seconds = max(0.0, effective_hours * 3600)
    known_seconds = sum(totals.values())
    if known_seconds > effective_seconds and known_seconds > 0:
        scale = effective_seconds / known_seconds
        totals = defaultdict(float, {key: value * scale for key, value in totals.items()})
        known_seconds = effective_seconds
    unassigned = max(0.0, effective_seconds - known_seconds)
    if unassigned > 0 or not totals:
        totals[UNASSIGNED_TASK_LABEL] += unassigned
    return {key: value / 3600 for key, value in totals.items()}


def _project_breakdown(
    sessions: List[TaskSession],
    effective_hours: float,
    *,
    min_confidence: float = TRUSTED_TASK_CONFIDENCE,
) -> Dict[str, float]:
    totals: Dict[str, float] = defaultdict(float)
    for session in sessions:
        project = str(session.project or "").strip()
        if not project or float(session.confidence or 0.0) < min_confidence:
            continue
        totals[project] += max(0.0, session.accumulated_sec)
    effective_seconds = max(0.0, effective_hours * 3600)
    known_seconds = sum(totals.values())
    if known_seconds > effective_seconds and known_seconds > 0:
        scale = effective_seconds / known_seconds
        totals = defaultdict(float, {key: value * scale for key, value in totals.items()})
        known_seconds = effective_seconds
    unassigned = max(0.0, effective_seconds - known_seconds)
    if unassigned > 0 or not totals:
        totals[UNASSIGNED_PROJECT_LABEL] += unassigned
    return {key: value / 3600 for key, value in totals.items()}


def _load_visual_events(storage: Any, target: date) -> List[Dict[str, Any]]:
    if storage is None or not hasattr(storage, "get_screenshot_events"):
        return []
    try:
        return list(storage.get_screenshot_events(target.isoformat(), limit=1000))
    except Exception:
        return []


def _load_day_inbox(storage: Any, target: date) -> List[Dict[str, Any]]:
    if storage is None or not hasattr(storage, "get_inbox_items"):
        return []
    try:
        rows = storage.get_inbox_items(dismissed=False, limit=1000)
    except Exception:
        return []
    result = []
    for row in rows:
        timestamp = row.get("timestamp") or row.get("last_seen_at")
        try:
            if timestamp and parse_stored_timestamp(str(timestamp)).astimezone().date() == target:
                result.append(row)
        except (TypeError, ValueError):
            continue
    return result


def _slice_task_source(item: ActivitySlice, rule: RuleResult) -> Dict[str, Any]:
    return {
        "replayed": True,
        "confirmed_uid": item.confirmed_uid,
        "user_confirmed": bool(item.confirmed_uid),
        "app": item.primary_app,
        "title": item.primary_title,
        "url": item.web_url,
        "git_repo": getattr(item, "git_repo", None),
        "git_branch": getattr(item, "git_branch", None),
        "semantic_project": getattr(item, "semantic_project", None),
        "rule_activity": rule.activity_type,
        "rule_confidence": rule.confidence,
    }


def _merge_evidence(session: TaskSession, evidence: List[TaskEvidence]) -> None:
    seen = {(item.source, item.value) for item in session.evidence}
    for item in evidence:
        if not item.value or (item.source, item.value) in seen:
            continue
        session.evidence.append(item)
        seen.add((item.source, item.value))


def _snapshot_fingerprint(
    target: date,
    slices: List[ActivitySlice],
    rules: List[RuleResult],
    analysis: AnalysisResult,
    sessions: List[TaskSession],
    visual_events: List[Dict[str, Any]],
    inbox_items: List[Dict[str, Any]],
) -> str:
    payload = {
        "date": target.isoformat(),
        "slices": [asdict(item) for item in slices],
        "rules": [
            {
                "activity_type": rule.activity_type,
                "confidence": rule.confidence,
                "method": rule.method,
                "skip_analysis": getattr(rule, "skip_analysis", False),
            }
            for rule in rules
        ],
        "analysis": asdict(analysis),
        "sessions": [session.to_dict() for session in sessions],
        "visual_events": visual_events,
        "inbox_items": inbox_items,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()
