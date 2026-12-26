"""Dashboard chart and timeline helpers."""

from __future__ import annotations

import html as html_lib
import json
from collections import defaultdict
from datetime import timedelta
from typing import Any, Dict, Iterable, List, Optional

from aw_coach.analyzer import AnalysisResult

EDITABLE_ACTIVITY_TYPES = (
    "programming",
    "writing",
    "meeting",
    "communication",
    "terminal",
    "ai_assisted",
    "research",
    "design",
    "entertainment",
    "admin",
    "social",
)


def safe_json(value: Any) -> str:
    return (
        json.dumps(value, ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )


def activity_color(activity: str) -> str:
    colors = {
        "programming": "#2563eb",
        "writing": "#7c3aed",
        "design": "#db2777",
        "research": "#d97706",
        "meeting": "#059669",
        "communication": "#10b981",
        "admin": "#64748b",
        "social": "#dc2626",
        "entertainment": "#4f46e5",
        "terminal": "#0ea5e9",
        "ai_assisted": "#0891b2",
    }
    return colors.get(activity, "#94a3b8")


def split_slice_by_hour(s):
    start = getattr(s, "start", None)
    end = getattr(s, "end", None)
    if start is None or end is None or end <= start:
        return []

    segments = []
    cursor = start
    while cursor < end:
        next_hour = cursor.replace(minute=0, second=0, microsecond=0) + timedelta(
            hours=1
        )
        segment_end = min(end, next_hour)
        duration = (segment_end - cursor).total_seconds()
        if duration > 0:
            segments.append((cursor, duration))
        cursor = segment_end
    return segments


def build_hourly_timeline(
    slices: Iterable[Any], rules: Iterable[Any]
) -> List[Dict[str, Any]]:
    if not slices or not rules:
        return []
    hourly: Dict[int, Dict[str, Any]] = defaultdict(
        lambda: {
            "duration": 0.0,
            "apps": set(),
            "titles": set(),
            "activities": defaultdict(float),
        }
    )

    for s, r in zip(slices, rules):
        if getattr(s, "is_afk", False) or getattr(r, "skip_analysis", False):
            continue
        for start, duration in split_slice_by_hour(s):
            hour = start.hour
            hourly[hour]["duration"] += duration
            hourly[hour]["apps"].add(getattr(s, "primary_app", "unknown"))
            title = getattr(s, "primary_title", "")
            if title:
                hourly[hour]["titles"].add(title)
            hourly[hour]["activities"][str(getattr(r, "activity_type", "unknown"))] += duration

    result: List[Dict[str, Any]] = []
    for hour in sorted(hourly.keys()):
        info = hourly[hour]
        activities = info["activities"]
        top_activity = (
            max(activities.items(), key=lambda x: x[1])[0] if activities else "unknown"
        )
        result.append(
            {
                "hour": hour,
                "duration": info["duration"] / 3600,
                "apps": list(info["apps"])[:3],
                "titles": list(info["titles"])[:2],
                "activity": top_activity,
            }
        )
    return result


def build_slice_timeline(
    slices: Iterable[Any], rules: Iterable[Any]
) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    if not slices or not rules:
        return items

    for index, (s, r) in enumerate(zip(slices, rules)):
        if getattr(s, "is_afk", False) or getattr(r, "skip_analysis", False):
            continue
        items.append(
            {
                "id": str(index),
                "start": s.start.strftime("%H:%M"),
                "end": s.end.strftime("%H:%M"),
                "duration": s.duration / 3600,
                "app": s.primary_app,
                "title": s.primary_title,
                "url": s.web_url,
                "activity": r.activity_type,
                "confidence": r.confidence,
                "method": r.method,
                "timestamp": s.start.isoformat(),
            }
        )
    return items


def render_hourly_timeline(items: List[Dict[str, Any]]) -> str:
    if not items:
        return '<p class="empty">No clear hourly timeline for this day.</p>'

    html_items = []
    for item in items:
        apps = html_lib.escape(", ".join(str(app) for app in item["apps"]), quote=True)
        titles = html_lib.escape("; ".join(str(t) for t in item["titles"][:2]), quote=True)
        title_html = f'<div class="timeline-titles">{titles}</div>' if titles else ""
        activity = html_lib.escape(str(item["activity"]), quote=True)
        color = activity_color(str(item["activity"]))
        html_items.append(
            f"""<div class=\"timeline-item\" style=\"border-left-color:{color}\">
  <div class=\"timeline-time\">{item["hour"]:02d}:00</div>
  <div class=\"timeline-content\">
    <div class=\"timeline-activity\">{activity}</div>
    <div class=\"timeline-apps\">{apps}</div>
    {title_html}
    <div class=\"timeline-duration\">{item["duration"]:.1f}h</div>
  </div>
</div>"""
        )
    return "\n".join(html_items)


def render_slice_timeline(items: List[Dict[str, Any]], interactive: bool = False) -> str:
    if not items:
        return '<p class="empty">No clear timeline slices for this day.</p>'

    html_items = []
    for item in items:
        title = html_lib.escape(str(item["title"] or ""), quote=True)
        app = html_lib.escape(str(item["app"] or "unknown"), quote=True)
        activity = html_lib.escape(str(item["activity"]), quote=True)
        confidence = float(item["confidence"])
        color = activity_color(str(item["activity"]))
        correction_control = ""
        if interactive:
            options = []
            for value in EDITABLE_ACTIVITY_TYPES:
                selected = " selected" if value == item["activity"] else ""
                options.append(f'<option value="{value}"{selected}>{value}</option>')
            correction_control = (
                '<label class="correction-control">'
                '<span class="sr-only">修正此时间段的活动分类</span>'
                '<select class="correction-select timeline-clickable" '
                f'data-slice-id="{html_lib.escape(item["id"], quote=True)}" '
                f'data-activity="{activity}" '
                f'aria-label="修正 {app} {title} 的活动分类">'
                + "".join(options)
                + "</select></label>"
            )
        html_items.append(
            f"""<div class="timeline-item" style="border-left-color:{color}">
  <div class="timeline-time">{item["start"]}-{item["end"]}</div>
  <div class="timeline-content">
    <div class="timeline-activity">{activity} <span class="confidence">{confidence:.2f}</span></div>
    <div class="timeline-apps">{app}</div>
    <div class="timeline-titles">{title}</div>
    <div class="timeline-duration">{item["duration"]:.2f}h</div>
    {correction_control}
  </div>
</div>"""
        )
    return "\n".join(html_items)


def render_activity_breakdown(breakdown) -> str:
    """Render a self-contained, script-free activity distribution chart."""
    if not breakdown:
        return '<p class="empty">暂无活动分布数据</p>'
    total = sum(max(0.0, float(value)) for value in breakdown.values())
    if total <= 0:
        return '<p class="empty">暂无活动分布数据</p>'

    rows = []
    for activity, hours in sorted(
        breakdown.items(), key=lambda item: float(item[1]), reverse=True
    ):
        safe_activity = html_lib.escape(str(activity), quote=True)
        safe_hours = max(0.0, float(hours))
        percent = safe_hours / total * 100
        color = activity_color(str(activity))
        rows.append(
            '<div class="breakdown-row">'
            f'<div class="breakdown-label"><span>{safe_activity}</span>'
            f'<span>{safe_hours:.2f}h · {percent:.0f}%</span></div>'
            '<div class="breakdown-track" role="img" '
            f'aria-label="{safe_activity} {safe_hours:.2f} 小时，占 {percent:.0f}%">'
            f'<span style="width:{percent:.2f}%;background:{color}"></span>'
            "</div></div>"
        )
    return "".join(rows)


def render_death_loops(loops: Iterable[Dict[str, Any]]) -> str:
    if not loops:
        return '<p class="empty">No task-switch loops detected.</p>'

    rendered = []
    for loop in list(loops)[:5]:
        apps = html_lib.escape(" / ".join(str(a) for a in loop.get("apps", [])), quote=True)
        count = html_lib.escape(
            str(loop.get("alternations", loop.get("count", 0))), quote=True
        )
        rendered.append(f'<div class="loop-item">{apps} - count {count}</div>')
    return "\n".join(rendered)


def render_suggestions(suggestions: Iterable[str]) -> str:
    suggestions = list(suggestions)
    if not suggestions:
        return "<li>No suggestions this round.</li>"
    return "".join(
        f"<li>{html_lib.escape(str(suggestion), quote=True)}</li>"
        for suggestion in suggestions
    )


def build_daily_overview(analysis: AnalysisResult) -> Dict[str, Any]:
    effective_hours = max(float(getattr(analysis, "effective_hours", 0.0)), 0.0)
    deep_work_hours = max(float(getattr(analysis, "deep_work_hours", 0.0)), 0.0)
    focus_score = int(getattr(analysis, "focus_score", 0))
    productivity_score = int(getattr(analysis, "productivity_score", 0))
    switch_count = int(getattr(analysis, "switch_count", 0))
    breakdown = getattr(analysis, "activity_breakdown", {}) or {}

    if effective_hours == 0:
        focus_level = "未检测到有效工作时间"
    elif focus_score >= 85:
        focus_level = "优秀"
    elif focus_score >= 70:
        focus_level = "良好"
    elif focus_score >= 55:
        focus_level = "一般"
    else:
        focus_level = "需要关注"

    deep_ratio = round((deep_work_hours / effective_hours) * 100, 1) if effective_hours else 0.0
    top_activity = max(breakdown, key=lambda item: breakdown[item]) if breakdown else "暂无数据"
    if breakdown:
        top_hours = round(float(breakdown[top_activity]), 2)
        summary = (
            f"Today is mainly {top_activity} work ({top_hours:.1f}h), "
            f"deep-work ratio {deep_ratio:.1f}%, with {focus_level} focus level."
        )
    else:
        summary = "No activity distribution yet; capture more data for a daily work overview."

    if effective_hours == 0:
        summary = "暂无数据。未检测到有效工作时间，请确认采集与本地分析是否正常。"

    return {
        "effective_hours": f"{effective_hours:.1f}h",
        "deep_work_hours": f"{deep_work_hours:.1f}h",
        "deep_ratio": f"{deep_ratio:.1f}%",
        "focus_score": focus_score,
        "analysis_version": int(getattr(analysis, "analysis_version", 1)),
        "task_coverage": round(float(getattr(analysis, "task_coverage", 0.0)), 3),
        "focus_confidence": str(getattr(analysis, "focus_confidence", "low")),
        "focus_switch_source": str(
            getattr(analysis, "focus_switch_source", "activity")
        ),
        "focus_level": focus_level,
        "productivity_score": productivity_score,
        "switch_count": switch_count,
        "top_activity": top_activity,
        "summary": summary,
    }


def build_activity_heatmap(slices, rules) -> Dict[str, Any]:
    cells: List[Dict[str, Any]] = [
        {
            "hour": hour,
            "value": 0.0,
            "duration_minutes": 0.0,
            "activity": "",
            "intensity": 0.0,
            "activities": {},
        }
        for hour in range(24)
    ]
    by_hour: Dict[int, Dict[str, Any]] = {
        hour: {"value": 0.0, "activities": defaultdict(float)}
        for hour in range(24)
    }

    for s, r in zip(slices or [], rules or []):
        if getattr(s, "is_afk", False) or getattr(r, "skip_analysis", False):
            continue
        act = str(getattr(r, "activity_type", "unknown"))
        for start, duration in split_slice_by_hour(s):
            hour = start.hour
            info = by_hour[hour]
            info["value"] += float(duration)
            info["activities"][act] += float(duration)

    max_value = max((info["value"] for info in by_hour.values()), default=0.0)
    for hour in range(24):
        info = by_hour[hour]
        dominant_activity = ""
        if info["activities"]:
            dominant_activity = max(info["activities"].items(), key=lambda x: x[1])[0]
        cells[hour]["value"] = round(info["value"] / 3600, 2)
        cells[hour]["duration_minutes"] = round(info["value"] / 60, 1)
        cells[hour]["activity"] = dominant_activity
        if max_value > 0:
            cells[hour]["intensity"] = round(min(info["value"] / max_value, 1.0), 3)

    return {"cells": cells, "max_value": round(max_value, 2)}


def render_activity_heatmap(heatmap: Dict[str, Any]) -> str:
    cells: Optional[List[Dict[str, Any]]] = (
        heatmap.get("cells") if isinstance(heatmap, dict) else None
    )
    has_activity = any(float(cell.get("value", 0.0)) > 0 for cell in (cells or []))
    if not cells or not has_activity:
        return '<div class="heatmap-grid"><p class="empty">本日暂无活动切片</p></div>'

    items = []
    for cell in cells:
        hour = int(cell.get("hour", 0))
        intensity = max(0.0, min(float(cell.get("intensity", 0.0)), 1.0))
        duration = html_lib.escape(
            str(cell.get("duration_minutes", 0.0)),
            quote=True,
        )
        activity = html_lib.escape(str(cell.get("activity", "") or "idle"), quote=True)
        label = f"{hour:02d}:00 · {duration} min · {activity}"
        items.append(
            f"""<span class=\"heatmap-cell\" style=\"--heat:{intensity:.3f}\" """
            f"""title=\"{html_lib.escape(label, quote=True)}\">{hour:02d}</span>"""
        )
    return '<div class="heatmap-grid">' + "".join(items) + "</div>"


def render_evidence_panel(interactive: bool = False) -> str:
    if not interactive:
        return (
            "<p class=\"empty\">"
            "视觉证据仅在显式开启后采集；截图不在本地持久化。"
            "开启远程视觉时，截图会发送到所配置的模型服务。</p>"
        )

    return """
    <div class=\"evidence-section\">
      <p id=\"evidence-loading\" class=\"note\">加载截图证据与每日洞察中...</p>
      <div id=\"evidence-panels\" style=\"display:none\">
        <h4>截图证据</h4>
        <ul id=\"screenshot-events-list\" class=\"evidence-list\"></ul>
        <h4>AI 建议</h4>
        <h4>每日洞察</h4>
        <ul id=\"daily-insights-list\" class=\"evidence-list\"></ul>
      </div>
    </div>
    """


def render_visual_timeline(items: List[Dict[str, Any]], status: str) -> str:
    if not items:
        message = (
            "视觉采集未启用；ActivityWatch 时间线仍可用。"
            if status == "disabled"
            else "当天暂无视觉数据；ActivityWatch 时间线仍可用。"
        )
        return f'<p class="empty">{message}</p>'

    rendered = []
    for item in items:
        start = html_lib.escape(str(item.get("start") or item.get("time") or ""))
        end = html_lib.escape(str(item.get("end") or ""))
        time_label = f"{start}–{end}" if end and end != start else start
        summary = html_lib.escape(str(item.get("summary") or ""), quote=True)
        category = html_lib.escape(str(item.get("category") or "其他"), quote=True)
        task_label = html_lib.escape(str(item.get("task_label") or ""), quote=True)
        confidence = max(0.0, min(float(item.get("confidence") or 0.0), 1.0))
        evidence_count = max(1, int(item.get("evidence_count") or 1))
        meta_parts = [category, f"confidence {confidence:.2f}"]
        if task_label:
            meta_parts.insert(1, task_label)
        meta_parts.append(f"{evidence_count} evidence")
        meta = " · ".join(meta_parts)
        rendered.append(
            '<div class="visual-timeline-item">'
            '<div class="visual-timeline-marker">'
            f'<div class="visual-timeline-time">{time_label}</div></div>'
            '<div class="visual-timeline-card">'
            f'<div class="visual-timeline-summary">{summary}</div>'
            f'<div class="visual-timeline-meta">{meta}</div>'
            "</div></div>"
        )
    return "".join(rendered)
