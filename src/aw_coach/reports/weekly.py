"""Confidence-aware weekly aggregation shared by report renderers."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from aw_coach.analyzer import AnalysisResult


@dataclass(frozen=True)
class WeeklyAggregate:
    all_days: List[AnalysisResult]
    focus_days: List[AnalysisResult]
    newest_analysis_version: int
    total_hours: float
    effective_hours: float
    activity_breakdown: Dict[str, float]
    activity_switch_count: int
    focus_sample_ratio: float
    task_coverage: float
    focus_confidence: str
    average_focus: Optional[int]
    average_productivity: Optional[int]
    task_switch_count: Optional[int]
    project_breakdown: Dict[str, float]
    work_content_items: List[Dict[str, Any]]
    work_content_days: int

    @property
    def has_trusted_focus(self) -> bool:
        return self.average_focus is not None


def aggregate_weekly(
    daily_results: Sequence[AnalysisResult],
    *,
    project_breakdown: Optional[Dict[str, float]] = None,
    work_content_items: Optional[Sequence[Dict[str, Any]]] = None,
    work_content_days: int = 0,
) -> Optional[WeeklyAggregate]:
    if not daily_results:
        return None

    all_days = list(daily_results)
    newest_version = max(item.analysis_version for item in all_days)
    comparable = [
        item for item in all_days if item.analysis_version == newest_version
    ]
    focus_days = [
        item for item in comparable if item.focus_confidence != "low"
    ]
    total_effective = sum(item.effective_hours for item in all_days)
    focus_hours = sum(item.effective_hours for item in focus_days)
    sample_ratio = focus_hours / total_effective if total_effective else 0.0
    task_coverage = (
        sum(item.task_coverage * item.effective_hours for item in focus_days)
        / focus_hours
        if focus_hours
        else 0.0
    )

    if (
        focus_hours < 1.0
        or sample_ratio < 0.60
        or task_coverage < 0.60
    ):
        confidence = "low"
    elif (
        sample_ratio >= 0.80
        and task_coverage >= 0.80
        and all(item.focus_confidence == "high" for item in focus_days)
    ):
        confidence = "high"
    else:
        confidence = "medium"

    average_focus: Optional[int] = None
    average_productivity: Optional[int] = None
    task_switch_count: Optional[int] = None
    if confidence != "low" and focus_hours:
        average_focus = round(
            sum(item.focus_score * item.effective_hours for item in focus_days)
            / focus_hours
        )
        average_productivity = round(
            sum(item.productivity_score * item.effective_hours for item in focus_days)
            / focus_hours
        )
        if all(item.focus_switch_source == "task" for item in focus_days):
            task_switch_count = sum(item.task_switch_count for item in focus_days)

    merged: Dict[str, float] = defaultdict(float)
    for item in all_days:
        for activity, hours in item.activity_breakdown.items():
            merged[activity] += hours

    return WeeklyAggregate(
        all_days=all_days,
        focus_days=focus_days,
        newest_analysis_version=newest_version,
        total_hours=sum(item.total_hours for item in all_days),
        effective_hours=total_effective,
        activity_breakdown=dict(merged),
        activity_switch_count=sum(item.switch_count for item in all_days),
        focus_sample_ratio=sample_ratio,
        task_coverage=task_coverage,
        focus_confidence=confidence,
        average_focus=average_focus,
        average_productivity=average_productivity,
        task_switch_count=task_switch_count,
        project_breakdown={
            str(project): max(0.0, float(hours or 0.0))
            for project, hours in (project_breakdown or {}).items()
        },
        work_content_items=_aggregate_work_content(work_content_items or []),
        work_content_days=max(0, min(len(all_days), int(work_content_days or 0))),
    )


def _aggregate_work_content(
    items: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    grouped: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for value in items:
        if not isinstance(value, dict):
            continue
        try:
            confidence = float(value.get("confidence") or 0.0)
        except (TypeError, ValueError):
            continue
        summary = _clean(value.get("summary") or value.get("title"), 240)
        title = _clean(value.get("title"), 120)
        project = _clean(value.get("project"), 120)
        task_id = _clean(value.get("task_id"), 120)
        if confidence < 0.55 or not summary:
            continue
        if title.casefold() in {"work", "research", "coding", "工作", "研究"} and not project:
            continue
        key = (
            project.casefold(),
            task_id.casefold(),
            " ".join(summary.casefold().split()),
        )
        try:
            duration = max(0.0, float(value.get("duration_sec") or 0.0))
        except (TypeError, ValueError):
            duration = 0.0
        existing = grouped.get(key)
        if existing is None:
            row = dict(value)
            row["summary"] = summary
            row["title"] = title
            row["project"] = project
            row["confidence"] = confidence
            row["duration_sec"] = duration
            grouped[key] = row
            continue
        existing["duration_sec"] = float(existing["duration_sec"]) + duration
        if confidence > float(existing.get("confidence") or 0.0):
            for field in ("outcome", "next_step", "title", "project"):
                if value.get(field):
                    existing[field] = value[field]
            existing["confidence"] = confidence
    return sorted(
        grouped.values(),
        key=lambda item: (
            -float(item.get("duration_sec") or 0.0),
            str(item.get("project") or ""),
            str(item.get("summary") or ""),
        ),
    )[:8]


def _clean(value: object, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]
