"""Markdown reports and CLI status output."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from aw_coach.analyzer import AnalysisResult
from aw_coach.config import Config
from aw_coach.daily_insights import render_daily_insights
from aw_coach.reports.quality import (
    visual_confidence,
    visual_quality,
    visual_result,
    visual_screen_state,
)
from aw_coach.reports.suggestions import generate_rule_suggestions
from aw_coach.reports.weekly import aggregate_weekly
from aw_coach.work_content_summary import (
    is_generic_next_step,
    is_generic_work_title,
)

AUDIT_HEADING = "## 审计详情"
UNASSIGNED_PROJECT_LABELS = {"未归属项目", "未归属任务", "unknown"}
CONFIDENCE_LABELS = {"high": "高", "medium": "中", "low": "低"}


def _bar(value: float, max_value: float, width: int = 20) -> str:
    if max_value <= 0:
        return ""
    filled = int(value / max_value * width)
    return "█" * filled + "░" * (width - filled)


def _energy_emoji(score: int, median: Optional[float] = None) -> str:
    del median  # Kept for compatibility; report colours use absolute thresholds.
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
    heading_level: int = 2,
) -> str:
    """Render persisted visual events without exposing raw screenshot evidence."""
    ordered = sorted(
        events,
        key=lambda item: (str(item.get("timestamp") or ""), int(item.get("id") or 0)),
    )
    heading = "#" * max(2, min(heading_level, 6)) + " 视觉活动明细"
    if not ordered:
        return f"{heading}\n\n今日无视觉事件。"

    quality_counts: Dict[str, int] = defaultdict(int)
    normalized = []
    for event in ordered:
        status = str(event.get("vision_status") or "unknown").lower()
        vision = visual_result(event)
        confidence = visual_confidence(event)
        quality = visual_quality(event, min_confidence=min_confidence)
        quality_counts[quality] += 1
        normalized.append((event, status, vision, confidence, quality))

    lines = [
        heading,
        "",
        (
            f"共 {len(ordered)} 条：可用 {quality_counts['usable']}，"
            f"低置信度 {quality_counts['low_confidence']}，"
            f"无有效画面 {quality_counts['unavailable']}，"
            f"解析失败 {quality_counts['parse_failed']}，"
            f"处理中 {quality_counts['processing']}，"
            f"本地记录 {quality_counts['local_only']}，"
            f"未知 {quality_counts['unknown']}。"
        ),
        "",
    ]
    for event, status, vision, confidence, quality in normalized:
        status_label = _visual_status_label(status, quality)
        headline = [
            _visual_event_time(event.get("timestamp")),
            f"**{status_label}**",
        ]
        category = _clean_visual_text(vision.get("category"), 60)
        if category:
            headline.append(category)
        if status == "ok":
            headline.append(f"视觉置信度 {confidence:.2f}")
        lines.append("- " + " · ".join(headline))

        if status == "failed":
            error_code = str(event.get("vision_error_code") or "unknown")
            latency_ms = event.get("vision_latency_ms")
            error_line = f"  - 失败原因：{_visual_error_label(error_code)}"
            if isinstance(latency_ms, (int, float)) and latency_ms >= 0:
                error_line += f" · {float(latency_ms) / 1000:.1f}s"
            lines.append(error_line)

        screen_state = visual_screen_state(event)
        if screen_state != "unknown":
            screen_labels = {
                "active": "活动画面",
                "locked": "锁屏",
                "blank": "空白/全黑",
                "idle": "待机",
            }
            lines.append(f"  - 屏幕状态：{screen_labels.get(screen_state, screen_state)}")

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
    return visual_result(event)


def _optional_float(value: Any) -> Optional[float]:
    try:
        return max(0.0, min(float(value), 1.0))
    except (TypeError, ValueError):
        return None


def _visual_status_label(status: str, quality: str) -> str:
    quality_labels = {
        "usable": "解析成功",
        "low_confidence": "解析成功（低置信度）",
        "unavailable": "无有效画面",
        "parse_failed": "解析失败",
        "processing": "处理中",
        "local_only": "本地记录",
        "unknown": "未知",
    }
    if quality in quality_labels:
        return quality_labels[quality]
    return "解析成功" if status == "ok" else "未知"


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


def render_work_content(
    items: Iterable[Dict[str, Any]], *, heading_level: int = 2
) -> str:
    rows = []
    for item in items:
        if not isinstance(item, dict):
            continue
        start = _visual_event_time(item.get("started_at"))
        end = _visual_event_time(item.get("ended_at"))
        title = _clean_visual_text(item.get("title") or "Unnamed work block", 120)
        project = _clean_visual_text(item.get("project"), 80)
        summary = _clean_visual_text(item.get("summary") or title, 300)
        raw_outcome = str(item.get("outcome") or "").lower()
        outcome = {"completed": "已完成", "blocked": "受阻"}.get(raw_outcome, "")
        next_step = _clean_visual_text(item.get("next_step"), 240)
        if is_generic_next_step(next_step):
            next_step = ""
        detail_heading = "#" * max(3, min(heading_level + 1, 6))
        heading = f"{detail_heading} {start}–{end} · {title}"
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
    section_heading = "#" * max(2, min(heading_level, 6))
    return f"{section_heading} 原始工作片段\n\n" + "\n\n".join(rows)


def _select_accomplishments(
    items: Iterable[Dict[str, Any]], *, min_confidence: float = 0.55
) -> List[Dict[str, Any]]:
    selected = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        title = str(raw.get("title") or "").strip()
        summary = str(raw.get("summary") or "").strip()
        project = str(raw.get("project") or "").strip()
        try:
            confidence = float(raw.get("confidence") or 0.0)
        except (TypeError, ValueError):
            confidence = 0.0
        if confidence < min_confidence:
            continue
        if is_generic_work_title(title) and not project:
            continue
        if not summary or is_generic_work_title(summary):
            continue
        selected.append(dict(raw))
    return sorted(
        selected,
        key=lambda item: (
            -float(item.get("duration_sec") or 0.0),
            -float(item.get("confidence") or 0.0),
            str(item.get("started_at") or ""),
        ),
    )[:5]


def _render_accomplishments(items: Sequence[Dict[str, Any]]) -> str:
    if not items:
        return "## 今日成果\n\n暂无足够可靠的成果摘要，请先确认任务归属。"
    lines = ["## 今日成果", ""]
    outcome_labels = {"completed": "已完成", "blocked": "受阻"}
    for item in items:
        title = _clean_visual_text(item.get("title"), 100)
        project = _clean_visual_text(item.get("project"), 60)
        summary = _clean_visual_text(item.get("summary"), 240)
        label = f"{project} · {title}" if project and project != title else title
        line = f"- **{label}**"
        if summary and summary.casefold() != title.casefold():
            line += f"：{summary}"
        outcome = outcome_labels.get(str(item.get("outcome") or "").lower())
        if outcome:
            line += f" （{outcome}）"
        lines.append(line)
    return "\n".join(lines)


def _insight_value(item: Any, key: str, default: Any = "") -> Any:
    if isinstance(item, Mapping):
        return item.get(key, default)
    return getattr(item, key, default)


def _visual_quality_summary(events: Sequence[dict], min_confidence: float) -> str:
    if not events:
        return ""
    counts: Dict[str, int] = defaultdict(int)
    for event in events:
        counts[visual_quality(event, min_confidence=min_confidence)] += 1
    issues = (
        counts["low_confidence"]
        + counts["unavailable"]
        + counts["parse_failed"]
    )
    if not issues:
        return f"视觉证据 {counts['usable']}/{len(events)} 条可用。"
    return (
        f"视觉证据 {counts['usable']}/{len(events)} 条可用；"
        f"低置信度 {counts['low_confidence']} 条，"
        f"无有效画面 {counts['unavailable']} 条，"
        f"解析失败 {counts['parse_failed']} 条。"
    )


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
        min_confidence = float(
            getattr(getattr(self.config, "vision", None), "min_confidence", 0.55)
        )
        insights = [
            item
            for item in (daily_insights or [])
            if visual_events is None
            or _daily_insight_kind(item) != "screenshot_context"
        ]
        accomplishments = _select_accomplishments(
            work_content_items or [], min_confidence=min_confidence
        )
        projects = project_breakdown or {}
        sections = [
            self._header(report_date),
            self._daily_conclusion(analysis, accomplishments),
            _render_accomplishments(accomplishments),
            self._tomorrow_start_card(analysis, accomplishments, insights, inbox_items),
            self._overview_table(analysis),
        ]
        quality = getattr(analysis, "quality", {})
        if quality.get("unknown_seconds"):
            minutes = quality["unknown_seconds"] / 60
            sections.append(f"> 离开状态缺失或冲突 {minutes:.1f} 分钟，工时沿用原口径。")
        if quality.get("pending_confirmations"):
            sections.append(f"> 有 {quality['pending_confirmations']} 条人工确认需要核对归属。")
        if projects:
            sections.append(self._project_breakdown_section(projects, analysis))
        sections.append(self._breakdown_section(analysis))
        risks = self._risks_and_confirmations(
            analysis,
            insights,
            visual_events or [],
            min_confidence=min_confidence,
            use_ai=use_ai,
        )
        if risks:
            sections.append(risks)

        audit_sections = [AUDIT_HEADING, self._audit_metrics(analysis)]
        work_content_section = render_work_content(
            work_content_items or [], heading_level=3
        )
        if work_content_section:
            audit_sections.append(work_content_section)
        audit_sections.append(self._energy_curve(analysis, heading_level=3))
        if visual_events is not None:
            audit_sections.append(
                render_visual_activity_details(
                    visual_events,
                    min_confidence=min_confidence,
                    heading_level=3,
                )
            )
        insights_section = render_daily_insights(insights)
        if insights_section:
            audit_sections.append(insights_section.replace("## ", "### ", 1))
        inbox_section = self._inbox_section(inbox_items, heading_level=3)
        if inbox_section:
            audit_sections.append(inbox_section)
        sections.append("\n\n".join(part for part in audit_sections if part))
        return "\n\n".join(part for part in sections if part)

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

    def _daily_conclusion(
        self,
        analysis: AnalysisResult,
        accomplishments: Sequence[Dict[str, Any]],
    ) -> str:
        if accomplishments:
            labels = []
            for item in accomplishments[:2]:
                label = str(item.get("project") or item.get("title") or "").strip()
                if label and label not in labels:
                    labels.append(label)
            lead = "今天主要推进了 " + "、".join(labels) + "。" if labels else ""
        else:
            lead = f"今日记录有效工作 {analysis.effective_hours:.1f}h。"

        if analysis.focus_confidence == "low":
            interpretation = "任务归属覆盖不足，本日报不评价专注表现。"
        elif analysis.productivity_score >= 70 and analysis.focus_score < 50:
            interpretation = "记录以生产性活动为主，但连续专注偏弱。"
        elif analysis.focus_score >= 70:
            interpretation = "今日专注连续性较好。"
        else:
            interpretation = "今日专注表现属于中等水平。"
        return f"## 今日结论\n\n{lead}{interpretation}"

    def _tomorrow_start_card(
        self,
        analysis: AnalysisResult,
        accomplishments: Sequence[Dict[str, Any]],
        insights: Sequence[Any],
        inbox_items: Optional[List[dict]],
    ) -> str:
        actions: List[str] = []
        for item in accomplishments:
            next_step = str(item.get("next_step") or "").strip()
            if not is_generic_next_step(next_step) and next_step not in actions:
                actions.append(next_step)
            if len(actions) >= 3:
                break
        if analysis.focus_confidence != "low":
            for item in insights:
                try:
                    confidence = float(_insight_value(item, "confidence", 0.0) or 0.0)
                except (TypeError, ValueError):
                    confidence = 0.0
                suggestion = str(_insight_value(item, "suggestion", "") or "").strip()
                if confidence >= 0.7 and suggestion and suggestion not in actions:
                    actions.append(suggestion)
                if len(actions) >= 3:
                    break
        for item in inbox_items or []:
            if len(actions) >= 3:
                break
            evidence = _clean_visual_text(item.get("evidence"), 100)
            if not evidence:
                continue
            action = f"处理 #{item.get('id', '?')}：{evidence}"
            if action not in actions:
                actions.append(action)

        if not actions:
            return "## 明日启动卡\n\n- 暂无可靠下一步，请在 Dashboard 确认主任务。"
        return "## 明日启动卡\n\n" + "\n".join(
            f"{index}. {action}" for index, action in enumerate(actions[:3], 1)
        )

    def _risks_and_confirmations(
        self,
        analysis: AnalysisResult,
        insights: Sequence[Any],
        visual_events: Sequence[dict],
        *,
        min_confidence: float,
        use_ai: bool,
    ) -> str:
        risks: List[str] = []
        if analysis.focus_confidence == "low":
            risks.append(
                f"任务覆盖率仅 {analysis.task_coverage * 100:.0f}%，"
                "已隐藏最佳时段和行为推断，建议先确认未归属任务。"
            )
        else:
            risks.extend(
                self._generate_suggestions(
                    analysis,
                    is_weekly=False,
                    use_ai=use_ai,
                    visual_events=visual_events,
                    min_visual_confidence=min_confidence,
                )[:2]
            )
            for item in insights:
                try:
                    confidence = float(_insight_value(item, "confidence", 0.0) or 0.0)
                except (TypeError, ValueError):
                    confidence = 0.0
                title = str(_insight_value(item, "title", "") or "").strip()
                if confidence >= 0.7 and title and title not in risks:
                    risks.append(title)
                if len(risks) >= 3:
                    break
        quality = _visual_quality_summary(visual_events, min_confidence)
        if quality:
            risks.append(quality)
        if not risks:
            return ""
        return "## 风险与待确认\n\n" + "\n".join(
            f"- {item}" for item in risks[:3]
        )

    def _audit_metrics(self, analysis: AnalysisResult) -> str:
        return (
            "### 完整指标口径\n\n"
            f"- 任务切换：{analysis.task_switch_count} 次\n"
            f"- 活动类型切换：{analysis.switch_count} 次\n"
            f"- 专注口径：Focus v{analysis.analysis_version} · "
            f"{analysis.focus_switch_source}\n"
            f"- 专注置信度："
            f"{CONFIDENCE_LABELS.get(analysis.focus_confidence, analysis.focus_confidence)}"
        )

    def _ai_collaboration_ratio(self, analysis: AnalysisResult) -> Optional[str]:
        breakdown = analysis.activity_breakdown
        ai_h = breakdown.get("ai_assisted", 0.0) + breakdown.get("terminal", 0.0)
        prog_h = breakdown.get("programming", 0.0)
        total = ai_h + prog_h
        if total <= 0:
            return None
        pct = ai_h / total * 100
        return f"{pct:.0f}% ({ai_h:.1f}h / {total:.1f}h)"

    def _overview_table(self, analysis: AnalysisResult) -> str:
        productivity_line = (
            f"| 生产性活动得分 | {analysis.productivity_score}/100 |\n"
            if analysis.productivity_score > 0
            else ""
        )
        ai_ratio = self._ai_collaboration_ratio(analysis)
        ai_line = f"| 开发活动中的 AI 协作占比 | {ai_ratio} |\n" if ai_ratio else ""
        primary_switches = (
            analysis.task_switch_count
            if analysis.focus_switch_source == "task"
            else analysis.switch_count
        )
        switch_label = (
            "任务切换"
            if analysis.focus_switch_source == "task"
            else "活动类型切换"
        )
        switch_line = f"| {switch_label} | {primary_switches} 次 |\n"
        confidence = CONFIDENCE_LABELS.get(
            analysis.focus_confidence, analysis.focus_confidence
        )
        focus_value = f"{analysis.focus_score}/100"
        if analysis.focus_confidence == "low":
            focus_value += "（低置信度，仅供参考）"
        return f"""## 核心指标

| 指标 | 数值 |
|------|------|
| 有效工作时长 | {analysis.effective_hours:.1f}h |
| 专注得分 | {focus_value} |
| 任务覆盖率 | {analysis.task_coverage * 100:.0f}% |
| 专注置信度 | {confidence} |
{productivity_line}{ai_line}{switch_line}"""

    def _project_breakdown_section(
        self, project_breakdown: Dict[str, float], analysis: Optional[AnalysisResult] = None
    ) -> str:
        if not project_breakdown:
            return ""
        lines = ["## 项目投入", ""]
        known_hours = sum(
            hours
            for project, hours in project_breakdown.items()
            if project not in UNASSIGNED_PROJECT_LABELS
        )
        effective = float(getattr(analysis, "effective_hours", 0.0) or 0.0)
        coverage = min(1.0, known_hours / effective) if effective > 0 else 0.0
        lines.append(f"项目归属覆盖率：{coverage * 100:.0f}%")
        lines.append("")
        max_hours = max(project_breakdown.values())
        for project, hours in sorted(project_breakdown.items(), key=lambda x: -x[1]):
            bar = _bar(hours, max_hours, 20)
            label = "未归属项目" if project in UNASSIGNED_PROJECT_LABELS else project
            lines.append(f"  {label:<20} {bar} {hours:.1f}h")
        return "\n".join(lines)

    def _breakdown_section(self, analysis: AnalysisResult) -> str:
        if not analysis.activity_breakdown:
            return "## 活动构成\n\n暂无数据"

        lines = ["## 活动构成", ""]
        max_hours = max(analysis.activity_breakdown.values())
        breakdown_total = sum(analysis.activity_breakdown.values())
        for atype, hours in sorted(
            analysis.activity_breakdown.items(), key=lambda x: -x[1]
        ):
            bar = _bar(hours, max_hours, 20)
            pct = hours / breakdown_total * 100 if breakdown_total > 0 else 0
            lines.append(f"  {atype:<14} {bar} {hours:.1f}h ({pct:.0f}%)")

        return "\n".join(lines)

    def _energy_curve(self, analysis: AnalysisResult, *, heading_level: int = 2) -> str:
        if not analysis.hourly_scores:
            return ""

        heading = "#" * max(2, min(heading_level, 6))
        lines = [f"{heading} 分时专注", ""]
        prev_score: Optional[int] = None
        for hour, score in analysis.hourly_scores:
            emoji = _energy_emoji(score)
            trend = _energy_trend(score, prev_score)
            lines.append(f"  {hour:02d}:00  {emoji} {score}{trend}")
            prev_score = score

        return "\n".join(lines)

    def _inbox_section(
        self, inbox_items: Optional[List[dict]], *, heading_level: int = 2
    ) -> str:
        if not inbox_items:
            return ""
        heading = "#" * max(2, min(heading_level, 6))
        lines = [f"{heading} 待处理行动项", ""]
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

    def _suggestions_section(
        self,
        analysis: AnalysisResult,
        use_ai: bool = False,
        visual_events: Optional[Sequence[dict]] = None,
    ) -> str:
        suggestions = self._generate_suggestions(
            analysis,
            is_weekly=False,
            use_ai=use_ai,
            visual_events=visual_events,
        )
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
        visual_events: Optional[Sequence[dict]] = None,
        min_visual_confidence: float = 0.55,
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
        return generate_rule_suggestions(
            analysis,
            visual_events=visual_events,
            min_visual_confidence=min_visual_confidence,
        )

    def generate_weekly(
        self,
        week_start: date,
        daily_results: List[AnalysisResult],
        use_ai: bool = False,
        *,
        project_breakdown: Optional[Dict[str, float]] = None,
        work_content_items: Optional[Sequence[Dict[str, Any]]] = None,
        work_content_days: int = 0,
    ) -> str:
        aggregate = aggregate_weekly(
            daily_results,
            project_breakdown=project_breakdown,
            work_content_items=work_content_items,
            work_content_days=work_content_days,
        )
        if aggregate is None:
            return "# 周报\n\n暂无数据"

        breakdown_lines = []
        max_hours = (
            max(aggregate.activity_breakdown.values())
            if aggregate.activity_breakdown
            else 1
        )
        for atype, hours in sorted(
            aggregate.activity_breakdown.items(), key=lambda item: -item[1]
        ):
            bar = _bar(hours, max_hours, 20)
            breakdown_lines.append(f"  {atype:<14} {bar} {hours:.1f}h")

        weekly_analysis = AnalysisResult(
            total_hours=aggregate.total_hours,
            effective_hours=aggregate.effective_hours,
            deep_work_hours=sum(a.deep_work_hours for a in aggregate.all_days),
            focus_score=aggregate.average_focus or 0,
            productivity_score=aggregate.average_productivity or 0,
            switch_count=aggregate.activity_switch_count,
            activity_breakdown=aggregate.activity_breakdown,
            hourly_scores=[],
            analysis_version=aggregate.newest_analysis_version,
            task_coverage=aggregate.task_coverage,
            focus_confidence=aggregate.focus_confidence,
            focus_switch_source=(
                "task" if aggregate.task_switch_count is not None else "activity"
            ),
            task_switch_count=aggregate.task_switch_count or 0,
        )

        sample = f"{len(aggregate.focus_days)}/{len(aggregate.all_days)} 天"
        confidence = CONFIDENCE_LABELS[aggregate.focus_confidence]
        focus_value = (
            f"{aggregate.average_focus}/100（{confidence}置信度，{sample}）"
            if aggregate.has_trusted_focus
            else "暂无可信结果"
        )
        productivity_value = (
            f"{aggregate.average_productivity}/100"
            if aggregate.average_productivity is not None
            else "暂无可信结果"
        )
        table_rows = [
            f"| 有效工作总时长 | {aggregate.effective_hours:.1f}h |",
            f"| 平均专注得分 | {focus_value} |",
            f"| 平均生产力得分 | {productivity_value} |",
        ]
        if aggregate.task_switch_count is not None:
            task_label = (
                "总任务切换"
                if len(aggregate.focus_days) == len(aggregate.all_days)
                else "可信样本任务切换"
            )
            table_rows.append(
                f"| {task_label} | {aggregate.task_switch_count} 次 |"
            )
        table_rows.extend(
            [
                f"| 总活动类型切换 | {aggregate.activity_switch_count} 次 |",
                f"| 工作天数 | {len(aggregate.all_days)} 天 |",
            ]
        )
        coverage_note = (
            f"任务归属覆盖 {aggregate.task_coverage * 100:.0f}%，"
            f"专注可信样本 {sample}，"
            f"样本占有效时长 {aggregate.focus_sample_ratio * 100:.0f}%。"
        )

        best_worst = ""
        if aggregate.has_trusted_focus and len(aggregate.focus_days) >= 2:
            best = max(aggregate.focus_days, key=lambda item: item.focus_score)
            worst = min(aggregate.focus_days, key=lambda item: item.focus_score)

            def report_day(item: AnalysisResult) -> str:
                if item.report_date is not None:
                    return item.report_date.isoformat()
                index = next(
                    (
                        position
                        for position, candidate in enumerate(aggregate.all_days)
                        if candidate is item
                    ),
                    0,
                )
                return (week_start + timedelta(days=index)).isoformat()

            best_worst = (
                "\n\n## 最佳/最差工作日\n\n"
                f"- 最佳: {report_day(best)} (专注度 {best.focus_score}/100)\n"
                f"- 最差: {report_day(worst)} (专注度 {worst.focus_score}/100)"
            )

        suggestions = self._weekly_suggestions(
            aggregate.focus_days,
            weekly_analysis,
            use_ai=use_ai,
        )
        project_lines = [
            f"- {project}: {hours:.1f}h"
            for project, hours in sorted(
                aggregate.project_breakdown.items(),
                key=lambda item: (-item[1], item[0]),
            )
            if project.casefold() not in UNASSIGNED_PROJECT_LABELS and hours > 0
        ][:8]
        project_section = (
            "\n\n## 项目投入\n\n" + "\n".join(project_lines)
            if project_lines
            else ""
        )
        outcome_lines = []
        next_step_lines = []
        for item in aggregate.work_content_items:
            summary = " ".join(str(item.get("summary") or "").split())
            project = " ".join(str(item.get("project") or "").split())
            outcome = " ".join(str(item.get("outcome") or "").split())
            prefix = f"[{project}] " if project else ""
            suffix = f"（{outcome}）" if outcome else ""
            outcome_lines.append(f"- {prefix}{summary}{suffix}")
            next_step = " ".join(str(item.get("next_step") or "").split())
            if next_step and not is_generic_next_step(next_step):
                next_step_lines.append(f"- {prefix}{next_step}")
        work_section = ""
        if outcome_lines:
            work_section = (
                "\n\n## 本周成果\n\n"
                + "\n".join(outcome_lines)
                + (
                    "\n\n## 未完成与下一步\n\n" + "\n".join(next_step_lines)
                    if next_step_lines
                    else ""
                )
                + (
                    f"\n\n工作内容覆盖 {aggregate.work_content_days}/"
                    f"{len(aggregate.all_days)} 天。"
                )
            )
        return (
            f"# 周报 - {week_start.isoformat()} 起\n\n"
            "## 本周概览\n\n"
            "| 指标 | 数值 |\n"
            "|------|------|\n"
            + "\n".join(table_rows)
            + f"\n\n{coverage_note}\n\n"
            "## 时间分布（周累计）\n\n"
            + "\n".join(breakdown_lines)
            + best_worst
            + project_section
            + work_section
            + f"\n\n## 建议\n\n{suggestions}\n"
        )

    def _weekly_suggestions(
        self,
        daily_results: List[AnalysisResult],
        weekly_analysis: AnalysisResult,
        use_ai: bool = False,
    ) -> str:
        if weekly_analysis.focus_confidence == "low":
            return (
                "- 当前任务归属覆盖或同版本可信样本不足，"
                "先补充任务标注，再比较专注度与任务切换。"
            )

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
        avg_switches = (
            sum(a.task_switch_count for a in daily_results) / len(daily_results)
            if weekly_analysis.focus_switch_source == "task" and daily_results
            else 0.0
        )

        if avg_switches > 10:
            suggestions.append(
                f"平均每天切换 {avg_switches:.0f} 次，优先找出反复恢复上下文的任务。"
            )

        focus_scores = [a.focus_score for a in daily_results]
        if max(focus_scores) - min(focus_scores) > 30:
            suggestions.append("专注度波动较大，分析高效日的作息规律并复制到其他天。")

        if not suggestions:
            suggestions.append("本周表现稳定，继续保持当前节奏！")

        return "\n".join(f"- {suggestion}" for suggestion in suggestions)
