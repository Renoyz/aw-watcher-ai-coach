"""Markdown reports and CLI status output."""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import date
from typing import Any, Dict, Iterable, List, Optional

from aw_coach.analyzer import AnalysisResult
from aw_coach.config import Config
from aw_coach.daily_insights import render_daily_insights
from aw_coach.reports.suggestions import generate_rule_suggestions


def _bar(value: float, max_value: float, width: int = 20) -> str:
    if max_value <= 0:
        return ""
    filled = int(value / max_value * width)
    return "█" * filled + "░" * (width - filled)


def _energy_emoji(score: int, median: Optional[float] = None) -> str:
    if median is not None:
        if score >= median + 10:
            return "🟢"
        if score <= median - 10:
            return "🔴"
        return "🟡"
    if score >= 70:
        return "🟢"
    if score >= 50:
        return "🟡"
    return "🔴"


def _energy_trend(score: int, prev: Optional[int]) -> str:
    if prev is None:
        return ""
    if score > prev:
        return " ↑"
    if score < prev:
        return " ↓"
    return " →"


def render_visual_activity_details(
    events: List[dict],
    *,
    min_confidence: float = 0.55,
) -> str:
    """Render persisted visual events without exposing raw screenshot evidence."""
    ordered = sorted(
        events,
        key=lambda item: (str(item.get("timestamp") or ""), int(item.get("id") or 0)),
    )
    if not ordered:
        return "## 视觉活动明细\n\n今日无视觉事件。"

    status_counts = {
        "ok": 0,
        "failed": 0,
        "pending": 0,
        "disabled": 0,
        "unknown": 0,
    }
    low_confidence = 0
    normalized = []
    for event in ordered:
        status = str(event.get("vision_status") or "unknown").lower()
        if status not in status_counts:
            status = "unknown"
        status_counts[status] += 1
        vision = _visual_result(event)
        confidence = _optional_float(vision.get("confidence"))
        is_low_confidence = (
            status == "ok"
            and (confidence is None or confidence < min_confidence)
        )
        if is_low_confidence:
            low_confidence += 1
        normalized.append((event, status, vision, confidence, is_low_confidence))

    lines = [
        "## 视觉活动明细",
        "",
        (
            f"共 {len(ordered)} 条：成功 {status_counts['ok']}"
            f"（低置信度 {low_confidence}），"
            f"失败 {status_counts['failed']}，"
            f"处理中 {status_counts['pending']}，"
            f"本地分析 {status_counts['disabled']}，"
            f"未知 {status_counts['unknown']}。"
        ),
        "",
    ]
    for event, status, vision, confidence, is_low_confidence in normalized:
        status_label = _visual_status_label(status, is_low_confidence)
        headline = [
            _visual_event_time(event.get("timestamp")),
            f"**{status_label}**",
        ]
        category = _clean_visual_text(vision.get("category"), 60)
        if category:
            headline.append(category)
        if confidence is not None:
            headline.append(f"视觉置信度 {confidence:.2f}")
        lines.append("- " + " · ".join(headline))

        if status == "failed":
            error_code = str(event.get("vision_error_code") or "unknown")
            latency_ms = event.get("vision_latency_ms")
            error_line = f"  - 失败原因：{_visual_error_label(error_code)}"
            if isinstance(latency_ms, (int, float)) and latency_ms >= 0:
                error_line += f" · {float(latency_ms) / 1000:.1f}s"
            lines.append(error_line)

        task_label = _clean_visual_text(vision.get("task_label"), 120)
        project_hint = _clean_visual_text(vision.get("project_hint"), 120)
        task_parts = [value for value in (task_label, project_hint) if value]
        if task_parts:
            lines.append("  - 任务：" + " · ".join(task_parts))

        activity = _clean_visual_text(vision.get("activity"), 180)
        if activity:
            lines.append(f"  - 活动：{activity}")

        summary = _clean_visual_text(vision.get("summary"), 300)
        if summary:
            lines.append(f"  - 摘要：{summary}")

        app = _clean_visual_text(event.get("app"), 80)
        title = _clean_visual_text(event.get("title"), 180)
        source_parts = [value for value in (app, title) if value]
        if source_parts:
            lines.append("  - 应用：" + " / ".join(source_parts))

    return "\n".join(lines).rstrip()


def _daily_insight_kind(item: Any) -> str:
    if isinstance(item, dict):
        return str(item.get("kind") or "")
    return str(getattr(item, "kind", "") or "")


def _visual_result(event: Dict[str, Any]) -> Dict[str, Any]:
    value = event.get("vision")
    if isinstance(value, dict):
        return value
    value = event.get("vision_json")
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        if isinstance(parsed, dict):
            return parsed
    return {}


def _optional_float(value: Any) -> Optional[float]:
    try:
        return max(0.0, min(float(value), 1.0))
    except (TypeError, ValueError):
        return None


def _visual_status_label(status: str, low_confidence: bool) -> str:
    labels = {
        "ok": "成功",
        "failed": "失败",
        "pending": "处理中",
        "disabled": "本地分析",
        "unknown": "未知",
    }
    label = labels[status]
    if low_confidence:
        label += "（低置信度）"
    return label


def _visual_error_label(code: str) -> str:
    return {
        "timeout": "超时",
        "http_error": "HTTP 错误",
        "network_error": "网络错误",
        "invalid_http_json": "HTTP 响应无效",
        "invalid_response": "响应结构无效",
        "invalid_model_json": "模型 JSON 无效",
        "interrupted": "服务中断",
        "unknown": "未知错误",
    }.get(code, code or "未知错误")


def _visual_event_time(value: Any) -> str:
    text = str(value or "")
    if "T" in text and len(text) >= 16:
        return text[11:16]
    if " " in text and len(text) >= 16:
        return text[11:16]
    return _clean_visual_text(text, 32) or "--:--"


def _clean_visual_text(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split())
    text = text.replace("\\", "\\\\").replace("`", "\\`").replace("|", "\\|")
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def render_work_content(items: Iterable[Dict[str, Any]]) -> str:
    rows = []
    for item in items:
        if not isinstance(item, dict):
            continue
        start = _visual_event_time(item.get("started_at"))
        end = _visual_event_time(item.get("ended_at"))
        title = _clean_visual_text(item.get("title") or "Unnamed work block", 120)
        project = _clean_visual_text(item.get("project"), 80)
        summary = _clean_visual_text(item.get("summary") or title, 300)
        outcome = _clean_visual_text(item.get("outcome"), 80)
        next_step = _clean_visual_text(item.get("next_step"), 240)
        heading = f"### {start}–{end} · {title}"
        if project:
            heading += f" ({project})"
        details = [heading, "", summary]
        if outcome:
            details.append(f"- 结果：{outcome}")
        if next_step:
            details.append(f"- 下一步：{next_step}")
        rows.append("\n".join(details))
    if not rows:
        return ""
    return "## 主要工作内容\n\n" + "\n\n".join(rows)


class ReportGenerator:
    def __init__(self, config: Optional[Config] = None):
        self.config = config

    def generate_daily(
        self,
        report_date: date,
        analysis: AnalysisResult,
        use_ai: bool = False,
        project_breakdown: Optional[Dict[str, float]] = None,
        inbox_items: Optional[List[dict]] = None,
        daily_insights: Optional[List[dict]] = None,
        visual_events: Optional[List[dict]] = None,
        work_content_items: Optional[List[dict]] = None,
    ) -> str:
        sections = [
            self._header(report_date),
            self._overview_table(analysis),
        ]
        if project_breakdown is None and analysis.task_breakdown:
            project_breakdown = analysis.task_breakdown
        if project_breakdown:
            sections.append(self._project_breakdown_section(project_breakdown, analysis))
        work_content_section = render_work_content(work_content_items or [])
        if work_content_section:
            sections.append(work_content_section)
        sections.append(self._breakdown_section(analysis))
        if visual_events is not None:
            min_confidence = float(
                getattr(getattr(self.config, "vision", None), "min_confidence", 0.55)
            )
            sections.append(
                render_visual_activity_details(
                    visual_events,
                    min_confidence=min_confidence,
                )
            )
            daily_insights = [
                item
                for item in (daily_insights or [])
                if _daily_insight_kind(item) != "screenshot_context"
            ]
        sections.extend([
            self._energy_curve(analysis),
            self._suggestions_section(analysis, use_ai=use_ai),
        ])
        insights_section = render_daily_insights(daily_insights or [])
        if insights_section:
            sections.append(insights_section)
        inbox_section = self._inbox_section(inbox_items)
        if inbox_section:
            sections.append(inbox_section)
        return "\n\n".join(sections)

    def generate_status(self, analysis: AnalysisResult) -> str:
        lines = ["🧠 AI Coach - 实时状态", "━" * 36]

        if analysis.activity_breakdown:
            lines.append(f"  专注得分: {analysis.focus_score}/100")
            lines.append("")
            lines.append("  今日累计")
            lines.append("  " + "─" * 30)

            max_hours = max(analysis.activity_breakdown.values())
            for atype, hours in sorted(
                analysis.activity_breakdown.items(), key=lambda x: -x[1]
            ):
                bar = _bar(hours, max_hours, 12)
                h = int(hours)
                m = int((hours - h) * 60)
                lines.append(f"  {atype:<14} {bar}  {h}h {m:02d}m")

            if analysis.task_breakdown:
                lines.append("")
                lines.append("  任务分布")
                lines.append("  " + "─" * 30)
                max_task_hours = max(analysis.task_breakdown.values())
                for task, hours in sorted(
                    analysis.task_breakdown.items(), key=lambda x: -x[1]
                )[:5]:
                    bar = _bar(hours, max_task_hours, 12)
                    h = int(hours)
                    m = int((hours - h) * 60)
                    lines.append(f"  {task[:14]:<14} {bar}  {h}h {m:02d}m")

            lines.append("")
            lines.append(
                f"  有效工作: {analysis.effective_hours:.1f}h  |  "
                f"专注度: {analysis.focus_score}/100"
            )
            lines.append(f"  语义切换: {analysis.task_switch_count} 次")
            if analysis.switch_count != analysis.task_switch_count:
                lines.append(f"  活动切换: {analysis.switch_count} 次")
        else:
            lines.append("  暂无数据")

        return "\n".join(lines)

    def _header(self, report_date: date) -> str:
        return f"# 工作效率日报 - {report_date.isoformat()}"

    def _ai_collaboration_ratio(self, analysis: AnalysisResult) -> Optional[str]:
        breakdown = analysis.activity_breakdown
        ai_h = breakdown.get("ai_assisted", 0.0)
        prog_h = breakdown.get("programming", 0.0)
        total = ai_h + prog_h
        if total <= 0:
            return None
        pct = ai_h / total * 100
        return f"{pct:.0f}% ({ai_h:.1f}h / {total:.1f}h)"

    def _overview_table(self, analysis: AnalysisResult) -> str:
        productivity_line = (
            f"| 生产力得分 | {analysis.productivity_score}/100 |\n"
            if analysis.productivity_score > 0
            else ""
        )
        ai_ratio = self._ai_collaboration_ratio(analysis)
        ai_line = f"| AI 协作占比 | {ai_ratio} |\n" if ai_ratio else ""
        primary_switches = (
            analysis.task_switch_count
            if analysis.focus_switch_source == "task"
            else analysis.switch_count
        )
        switch_line = f"| 任务切换 | {primary_switches} 次 |\n"
        activity_switch_line = (
            f"| 活动类型切换 | {analysis.switch_count} 次 |\n"
            if analysis.switch_count != analysis.task_switch_count
            else ""
        )
        confidence_labels = {"high": "高", "medium": "中", "low": "低"}
        confidence = confidence_labels.get(
            analysis.focus_confidence, analysis.focus_confidence
        )
        return f"""## 今日概览

| 指标 | 数值 |
|------|------|
| 有效工作时长 | {analysis.effective_hours:.1f}h |
| 专注得分 | {analysis.focus_score}/100 |
| 专注口径 | Focus v{analysis.analysis_version} · {analysis.focus_switch_source} |
| 任务覆盖率 | {analysis.task_coverage * 100:.0f}% |
| 专注置信度 | {confidence} |
{productivity_line}{ai_line}{switch_line}{activity_switch_line}"""

    def _project_breakdown_section(
        self, project_breakdown: Dict[str, float], analysis: Optional[AnalysisResult] = None
    ) -> str:
        if not project_breakdown:
            return ""
        lines = ["## 任务/项目分布", ""]
        max_hours = max(project_breakdown.values())
        for project, hours in sorted(project_breakdown.items(), key=lambda x: -x[1]):
            bar = _bar(hours, max_hours, 20)
            lines.append(f"  {project:<20} {bar} {hours:.1f}h")
        return "\n".join(lines)

    def _breakdown_section(self, analysis: AnalysisResult) -> str:
        if not analysis.activity_breakdown:
            return "## 时间分布\n\n暂无数据"

        lines = ["## 时间分布", ""]
        max_hours = max(analysis.activity_breakdown.values())
        for atype, hours in sorted(
            analysis.activity_breakdown.items(), key=lambda x: -x[1]
        ):
            bar = _bar(hours, max_hours, 20)
            pct = hours / analysis.total_hours * 100 if analysis.total_hours > 0 else 0
            lines.append(f"  {atype:<14} {bar} {hours:.1f}h ({pct:.0f}%)")

        return "\n".join(lines)

    def _energy_curve(self, analysis: AnalysisResult) -> str:
        if not analysis.hourly_scores:
            return ""

        scores = [s for _, s in analysis.hourly_scores]
        median = float(sorted(scores)[len(scores) // 2])

        lines = ["## 精力曲线", ""]
        prev_score: Optional[int] = None
        for hour, score in analysis.hourly_scores:
            emoji = _energy_emoji(score, median=median)
            trend = _energy_trend(score, prev_score)
            lines.append(f"  {hour:02d}:00  {emoji} {score}{trend}")
            prev_score = score

        return "\n".join(lines)

    def _inbox_section(self, inbox_items: Optional[List[dict]]) -> str:
        if not inbox_items:
            return ""
        lines = ["## 待处理行动项", ""]
        for item in inbox_items[:5]:
            signal = item.get("signal_type", "signal")
            item_id = item.get("id", "?")
            occurrences = max(1, int(item.get("occurrence_count", 1) or 1))
            evidence = item.get("evidence", "")
            if len(evidence) > 60:
                evidence = evidence[:57] + "..."
            lines.append(
                f"- [#{item_id} · {signal} · {occurrences} 次] {evidence}"
            )
        lines.append("")
        lines.append("在 Dashboard 中处理，或运行 `aw-coach inbox list`。")
        return "\n".join(lines)

    def _suggestions_section(self, analysis: AnalysisResult, use_ai: bool = False) -> str:
        suggestions = self._generate_suggestions(analysis, is_weekly=False, use_ai=use_ai)
        if not suggestions:
            return "## 建议\n\n今日表现不错，继续保持！"

        lines = ["## 建议", ""]
        for i, suggestion in enumerate(suggestions, 1):
            lines.append(f"{i}. {suggestion}")

        return "\n".join(lines)

    def _generate_suggestions(
        self,
        analysis: AnalysisResult,
        is_weekly: bool = False,
        use_ai: bool = False,
    ) -> List[str]:
        if use_ai and self.config and self.config.ai.backend not in ("rule_only",):
            try:
                from aw_coach.ai.cost import CostController
                from aw_coach.ai.suggestions import generate_ai_suggestions
                from aw_coach.storage import Storage

                with Storage(self.config.db_path) as storage:
                    cost = CostController(self.config.cost, storage)
                    corrections = storage.get_corrections_last_30_days()
                    return generate_ai_suggestions(
                        analysis,
                        self.config,
                        corrections=corrections,
                        is_weekly=is_weekly,
                        cost_controller=cost,
                    )
            except Exception:
                pass
        return generate_rule_suggestions(analysis)

    def generate_weekly(
        self, week_start: date, daily_results: List[AnalysisResult], use_ai: bool = False
    ) -> str:
        if not daily_results:
            return "# 周报\n\n暂无数据"

        # Scores from different focus formulas are not comparable.  A weekly
        # report therefore uses only the newest analysis version present.
        newest_version = max(result.analysis_version for result in daily_results)
        daily_results = [
            result
            for result in daily_results
            if result.analysis_version == newest_version
        ]

        total_effective = sum(a.effective_hours for a in daily_results)
        avg_focus = int(sum(a.focus_score for a in daily_results) / len(daily_results))
        avg_productivity = int(
            sum(a.productivity_score for a in daily_results) / len(daily_results)
        )
        total_switches = sum(a.switch_count for a in daily_results)

        merged_breakdown: Dict[str, float] = defaultdict(float)
        for result in daily_results:
            for activity_type, hours in result.activity_breakdown.items():
                merged_breakdown[activity_type] += hours

        best_day = max(range(len(daily_results)), key=lambda i: daily_results[i].focus_score)
        worst_day = min(range(len(daily_results)), key=lambda i: daily_results[i].focus_score)

        breakdown_lines = []
        max_hours = max(merged_breakdown.values()) if merged_breakdown else 1
        for atype, hours in sorted(merged_breakdown.items(), key=lambda x: -x[1]):
            bar = _bar(hours, max_hours, 20)
            breakdown_lines.append(f"  {atype:<14} {bar} {hours:.1f}h")

        weekly_analysis = AnalysisResult(
            total_hours=sum(a.total_hours for a in daily_results),
            effective_hours=total_effective,
            deep_work_hours=sum(a.deep_work_hours for a in daily_results),
            focus_score=avg_focus,
            switch_count=total_switches,
            activity_breakdown=dict(merged_breakdown),
            hourly_scores=[],
            analysis_version=newest_version,
            task_coverage=(
                sum(item.task_coverage for item in daily_results)
                / len(daily_results)
            ),
            focus_confidence=(
                "low"
                if any(item.focus_confidence == "low" for item in daily_results)
                else "medium"
                if any(item.focus_confidence == "medium" for item in daily_results)
                else "high"
            ),
            focus_switch_source=(
                "task"
                if all(item.focus_switch_source == "task" for item in daily_results)
                else "activity"
            ),
        )

        return f"""# 周报 - {week_start.isoformat()} 起

## 本周概览

| 指标 | 数值 |
|------|------|
| 有效工作总时长 | {total_effective:.1f}h |
| 平均专注得分 | {avg_focus}/100 |
| 平均生产力得分 | {avg_productivity}/100 |
| 总任务切换 | {total_switches} 次 |
| 工作天数 | {len(daily_results)} 天 |

## 时间分布（周累计）

{chr(10).join(breakdown_lines)}

## 最佳/最差工作日

- 最佳: Day {best_day + 1} (专注度 {daily_results[best_day].focus_score}/100)
- 最差: Day {worst_day + 1} (专注度 {daily_results[worst_day].focus_score}/100)

## 建议

{self._weekly_suggestions(daily_results, weekly_analysis, use_ai=use_ai)}
"""

    def _weekly_suggestions(
        self,
        daily_results: List[AnalysisResult],
        weekly_analysis: AnalysisResult,
        use_ai: bool = False,
    ) -> str:
        if use_ai and self.config and self.config.ai.backend not in ("rule_only",):
            try:
                from aw_coach.ai.cost import CostController
                from aw_coach.ai.suggestions import generate_ai_suggestions
                from aw_coach.storage import Storage

                with Storage(self.config.db_path) as storage:
                    cost = CostController(self.config.cost, storage)
                    corrections = storage.get_corrections_last_30_days()
                    suggestions = generate_ai_suggestions(
                        weekly_analysis,
                        self.config,
                        corrections=corrections,
                        is_weekly=True,
                        cost_controller=cost,
                    )
                return "\n".join(f"- {suggestion}" for suggestion in suggestions)
            except Exception:
                pass

        suggestions = []
        avg_switches = sum(a.switch_count for a in daily_results) / len(daily_results)

        if avg_switches > 50:
            suggestions.append(
                f"平均每天切换 {avg_switches:.0f} 次，优先找出反复恢复上下文的任务。"
            )

        focus_scores = [a.focus_score for a in daily_results]
        if max(focus_scores) - min(focus_scores) > 30:
            suggestions.append("专注度波动较大，分析高效日的作息规律并复制到其他天。")

        if not suggestions:
            suggestions.append("本周表现稳定，继续保持当前节奏！")

        return "\n".join(f"- {suggestion}" for suggestion in suggestions)
