"""Rule-based report suggestions."""

from __future__ import annotations

from typing import Iterable, List, Mapping, Optional

from aw_coach.analyzer import AnalysisResult


def generate_rule_suggestions(
    analysis: AnalysisResult,
    *,
    visual_events: Optional[Iterable[Mapping]] = None,
    min_visual_confidence: float = 0.55,
) -> List[str]:
    suggestions: List[str] = []

    # A low-confidence day should ask for better attribution instead of turning
    # weak measurements into behavioural advice.
    if analysis.focus_confidence == "low":
        return suggestions

    primary_switches = (
        analysis.task_switch_count
        if analysis.focus_switch_source == "task"
        else analysis.switch_count
    )
    if primary_switches > 20:
        suggestions.append("今日切换较频繁，优先找出反复恢复上下文的任务或外部卡点。")

    entertainment = analysis.activity_breakdown.get("entertainment", 0)
    if entertainment > 2.0:
        suggestions.append(f"今日娱乐时间 {entertainment:.1f}h，注意平衡。")

    if analysis.hourly_metrics:
        from aw_coach.reports.quality import hourly_visual_availability

        availability = hourly_visual_availability(
            visual_events or [], min_confidence=min_visual_confidence
        )
        eligible = []
        for metric in analysis.hourly_metrics:
            samples, unavailable = availability.get(metric.hour, (0, 0))
            visually_blocked = samples >= 2 and unavailable / samples >= 0.5
            if (
                metric.confidence != "low"
                and metric.effective_hours * 60 >= 20
                and metric.score >= 60
                and not visually_blocked
            ):
                eligible.append(metric)
        if eligible:
            best_hour = max(eligible, key=lambda item: item.score)
            suggestions.append(
                f"{best_hour.hour}:00 左右是今日相对专注时段，可优先安排重要任务。"
            )

    social = analysis.activity_breakdown.get("social", 0)
    if social > 1.5:
        suggestions.append(f"社交应用使用 {social:.1f}h，考虑集中处理消息。")

    return suggestions[:5]
