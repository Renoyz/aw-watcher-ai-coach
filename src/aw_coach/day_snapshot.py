"""Deterministic per-day analysis shared by reports and history repair."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date, datetime
from typing import Any, Dict, List, Optional

from aw_coach.analyzer import DISTRACTION_TYPES, AnalysisResult, PatternAnalyzer
from aw_coach.collector import ActivitySlice, DataCollector
from aw_coach.config import Config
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
        if current.accumulated_sec >= ORPHAN_SEC or current.blockers:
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
            or gap > heartbeat_gap_tolerance_seconds
        ):
            finish_current()
            current = TaskSession(
                task_id=str(task_id),
                label=str(label or task_id),
                project=(
                    getattr(item, "semantic_project", None)
                    or getattr(item, "git_repo", None)
                ),
                intent=rule.activity_type,
                started_at=item.start,
                ended_at=item.end,
                last_observed_at=item.end,
                accumulated_sec=0.0,
                confidence=float(
                    getattr(item, "task_confidence", 0.0) or rule.confidence
                ),
                source=_slice_task_source(item, rule),
            )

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


def build_day_snapshot(
    target: date,
    config: Config,
    *,
    collector: Optional[DataCollector] = None,
    storage: Any = None,
    end: Optional[datetime] = None,
) -> DayAnalysisSnapshot:
    collector = collector or DataCollector()
    start = datetime.combine(target, datetime.min.time())
    range_end = end or datetime.combine(target, datetime.max.time())
    if target == date.today() and end is None:
        range_end = datetime.now()

    slices = collector.fetch_range(start, range_end)
    engine = RuleEngine.with_all_rules()
    rules = [
        engine.classify(item.primary_app, item.primary_title, item.web_url)
        for item in slices
    ]
    if config.tasks.enabled:
        annotate_task_slices(slices, rules, config.tasks)
    analysis = PatternAnalyzer(config.analysis).analyze(slices, rules)
    sessions = build_task_sessions_from_slices(
        slices,
        rules,
        heartbeat_gap_tolerance_seconds=(
            config.analysis.heartbeat_gap_tolerance_seconds
        ),
    )
    task_breakdown = _task_breakdown(sessions, analysis.effective_hours)
    project_breakdown = _project_breakdown(sessions, analysis.effective_hours)
    visual_events = _load_visual_events(storage, target)
    inbox_items = _load_day_inbox(storage, target)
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


def _task_breakdown(
    sessions: List[TaskSession], effective_hours: float
) -> Dict[str, float]:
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
