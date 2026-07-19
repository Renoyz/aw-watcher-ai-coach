"""HTML dashboard rendering from package templates."""

from __future__ import annotations

import html as html_lib
from datetime import date
from importlib import resources
from pathlib import Path
from typing import Any, Dict, List, Tuple

from aw_coach.analyzer import AnalysisResult
from aw_coach.config import Config
from aw_coach.reports.markdown import ReportGenerator
from aw_coach.storage import Storage
from aw_coach.vision_timeline import build_visual_timeline
from aw_coach.web.helpers import (
    build_activity_heatmap,
    build_daily_overview,
    build_hourly_timeline,
    build_slice_timeline,
    render_activity_breakdown,
    render_activity_heatmap,
    render_death_loops,
    render_evidence_panel,
    render_hourly_timeline,
    render_slice_timeline,
    render_suggestions,
    render_visual_timeline,
)


def render_template(name: str, context: dict) -> str:
    template = (
        resources.files("aw_coach")
        .joinpath("web")
        .joinpath("templates")
        .joinpath(name)
        .read_text(encoding="utf-8")
    )
    for key, value in context.items():
        template = template.replace("{{ " + key + " }}", str(value))
    return template


def dashboard_html(
    config: Config,
    target: date,
    analysis: AnalysisResult,
    slices=None,
    rules=None,
    interactive: bool = False,
    script_nonce: str = "",
) -> str:
    suggestions = ReportGenerator(config)._generate_suggestions(analysis, is_weekly=False)
    timeline_items = (
        build_slice_timeline(slices, rules)
        if interactive
        else build_hourly_timeline(slices, rules)
    )
    timeline_html = (
        render_slice_timeline(timeline_items, interactive=True)
        if interactive
        else render_hourly_timeline(timeline_items)
    )

    breakdown = analysis.activity_breakdown
    continuous_focus_hours = getattr(analysis, "continuous_focus_hours", None)
    if continuous_focus_hours is None:
        continuous_focus_hours = analysis.deep_work_hours
    overview = build_daily_overview(analysis)
    heatmap = build_activity_heatmap(slices, rules)
    heatmap_html = render_activity_heatmap(heatmap)
    evidence_panel = render_evidence_panel(interactive=interactive)
    visual_items, visual_status = _load_visual_timeline(config, target)
    visual_timeline_html = render_visual_timeline(visual_items, visual_status)
    correction_panel = (
        '<div id="correction-status" class="correction-status" '
        'role="status" aria-live="polite"></div>'
        if interactive
        else ""
    )
    ai_summary_hint = (
        "AI summary is generated from local activity analysis."
        if interactive
        else "Static report does not include LLM features; run `aw-coach serve` for AI summary."
    )
    ai_summary_placeholder = (
        "Click button to generate AI summary."
        if interactive
        else "Static report mode: AI summary is disabled."
    )
    interactive_script = _interactive_script() if interactive else ""
    escaped_nonce = html_lib.escape(script_nonce, quote=True)
    interactive_script_tag = (
        f'<script nonce="{escaped_nonce}">{interactive_script}</script>'
        if interactive
        else ""
    )

    return render_template(
        "dashboard.html",
        {
            "target_date": target.isoformat(),
            "effective_hours": overview["effective_hours"],
            "continuous_focus_hours": f"{continuous_focus_hours:.1f}h",
            "focus_score": overview["focus_score"],
            "productivity_score": overview["productivity_score"],
            "switch_count": overview["switch_count"],
            "death_loop_count": len(analysis.death_loops),
            "breakdown_html": render_activity_breakdown(breakdown),
            "timeline_html": timeline_html,
            "death_loops_html": render_death_loops(analysis.death_loops),
            "suggestions_html": render_suggestions(suggestions),
            "workbench_summary": html_lib.escape(overview["summary"], quote=True),
            "focus_level": overview["focus_level"],
            "deep_work_ratio": overview["deep_ratio"],
            "top_activity": overview["top_activity"],
            "heatmap_html": heatmap_html,
            "evidence_panel_html": evidence_panel,
            "visual_timeline_html": visual_timeline_html,
            "correction_panel": correction_panel,
            "ai_summary_hint": ai_summary_hint,
            "ai_summary_disabled": "" if interactive else "disabled",
            "ai_summary_placeholder": ai_summary_placeholder,
            "interactive_script_tag": interactive_script_tag,
        },
    )


def _load_visual_timeline(
    config: Config,
    target: date,
) -> Tuple[List[Dict[str, Any]], str]:
    screenshot_config = getattr(config, "screenshot", None)
    if not getattr(screenshot_config, "enabled", False):
        return [], "disabled"
    db_path = getattr(config, "db_path", None)
    if db_path is None:
        return [], "collecting"

    try:
        storage = Storage(db_path)
    except Exception:
        return [], "unavailable"
    try:
        day = target.isoformat()
        vision_config = getattr(config, "vision", None)
        items = build_visual_timeline(
            storage.get_task_timeline(day),
            storage.get_screenshot_events(day),
            min_confidence=float(
                getattr(vision_config, "min_confidence", 0.55)
            ),
        )
        return items, "ready" if items else "collecting"
    finally:
        storage.close()


def generate_html_dashboard(
    config: Config,
    target: date,
    analysis: AnalysisResult,
    slices=None,
    rules=None,
) -> Path:
    html = dashboard_html(config, target, analysis, slices=slices, rules=rules)
    web_dir = config.reports_dir / "web"
    web_dir.mkdir(parents=True, exist_ok=True)
    html_path = web_dir / "index.html"
    html_path.write_text(html, encoding="utf-8")
    return html_path


def generate_report_page(config: Config, target: date, markdown: str) -> Path:
    html = render_template(
        "report.html",
        {
            "target_date": target.isoformat(),
            "report_markdown": html_lib.escape(markdown, quote=True),
        },
    )
    report_dir = config.reports_dir / "web" / "reports"
    report_dir.mkdir(parents=True, exist_ok=True)
    html_path = report_dir / f"{target.isoformat()}.html"
    html_path.write_text(html, encoding="utf-8")
    return html_path


def _interactive_script() -> str:
    return """
const validTypes = [
  "programming", "writing", "meeting", "research",
  "design", "entertainment", "admin", "social"
];
const activityColors = {
  programming: "#2563eb", writing: "#7c3aed", design: "#db2777",
  research: "#d97706", meeting: "#059669", admin: "#64748b",
  social: "#dc2626", entertainment: "#4f46e5"
};
const endpoint = {
  summary: "/api/summary",
  corrections: "/api/corrections",
  screenshotEvents: "/api/screenshot-events",
  dailyInsights: "/api/daily-insights",
  visualTimeline: "/api/visual-timeline",
  workContent: "/api/work-content"
};
const statusBox = document.getElementById("correction-status");
const summaryButton = document.getElementById("ai-summary-button");
const summaryStatus = document.getElementById("ai-summary-status");
const summaryOutput = document.getElementById("ai-summary-output");
const timeline = document.querySelector(".timeline");
const evidenceLoading = document.getElementById("evidence-loading");
const evidencePanels = document.getElementById("evidence-panels");
const screenshotEventsList = document.getElementById("screenshot-events-list");
const dailyInsightsList = document.getElementById("daily-insights-list");
const visualTimelineList = document.getElementById("visual-timeline-list");
const workContentList = document.getElementById("work-content-list");

function showStatus(message, isError = false) {
  if (!statusBox) return;
  statusBox.textContent = message;
  statusBox.className = isError ? "correction-status error" : "correction-status";
}

function showSummaryStatus(message, isError = false) {
  if (!summaryStatus) return;
  summaryStatus.textContent = message;
  summaryStatus.className = isError ? "summary-status error" : "summary-status";
}

function renderSummary(payload) {
  if (!summaryOutput) return;
  summaryOutput.replaceChildren();
  if (payload.summary) {
    summaryOutput.textContent = payload.summary;
    return;
  }
  if (Array.isArray(payload.suggestions) && payload.suggestions.length > 0) {
    const list = document.createElement("ul");
    payload.suggestions.forEach((item) => {
      const li = document.createElement("li");
      li.textContent = item;
      list.appendChild(li);
    });
    summaryOutput.appendChild(list);
    return;
  }
  summaryOutput.textContent = "No summary available.";
}

function renderEvidenceList(events, listNode) {
  if (!listNode) return;
  listNode.replaceChildren();
  if (!Array.isArray(events) || events.length === 0) {
    const empty = document.createElement("li");
    empty.textContent = "暂无可展示证据。";
    listNode.appendChild(empty);
    return;
  }
  events.forEach((event) => {
    const li = document.createElement("li");
    const time = event.time || "";
    const note = event.note || event.text || event.summary || "";
    li.textContent = `${time} ${note}`.trim();
    listNode.appendChild(li);
  });
}

function renderVisualTimeline(items, status) {
  if (!visualTimelineList) return;
  visualTimelineList.replaceChildren();
  if (!Array.isArray(items) || items.length === 0) {
    const empty = document.createElement("p");
    empty.className = "empty";
    empty.textContent = status === "disabled"
      ? "视觉采集未启用；上方 ActivityWatch 时间线仍可用。"
      : "当天暂无视觉数据；上方 ActivityWatch 时间线仍可用。";
    visualTimelineList.appendChild(empty);
    return;
  }
  items.forEach((item) => {
    const row = document.createElement("div");
    row.className = "visual-timeline-item";

    const marker = document.createElement("div");
    marker.className = "visual-timeline-marker";
    const time = document.createElement("div");
    time.className = "visual-timeline-time";
    time.textContent = item.time || item.start || "";
    marker.appendChild(time);

    const card = document.createElement("div");
    card.className = "visual-timeline-card";
    const summary = document.createElement("div");
    summary.className = "visual-timeline-summary";
    summary.textContent = item.summary || "";
    const meta = document.createElement("div");
    meta.className = "visual-timeline-meta";
    const confidence = Number(item.confidence || 0).toFixed(2);
    meta.textContent = `${item.category || "其他"} · confidence ${confidence}`;

    card.appendChild(summary);
    card.appendChild(meta);
    row.appendChild(marker);
    row.appendChild(card);
    visualTimelineList.appendChild(row);
  });
}

function renderWorkContent(items) {
  if (!workContentList) return;
  workContentList.replaceChildren();
  if (!Array.isArray(items) || items.length === 0) {
    const empty = document.createElement("p");
    empty.className = "empty";
    empty.textContent = "No work-content blocks are available for this day.";
    workContentList.appendChild(empty);
    return;
  }
  items.forEach((item) => {
    const row = document.createElement("div");
    row.className = "visual-timeline-item";
    const marker = document.createElement("div");
    marker.className = "visual-timeline-marker";
    const start = String(item.started_at || "").slice(11, 16);
    const end = String(item.ended_at || "").slice(11, 16);
    marker.textContent = `${start}-${end}`;
    const card = document.createElement("div");
    card.className = "visual-timeline-card";
    const summary = document.createElement("div");
    summary.className = "visual-timeline-summary";
    summary.textContent = item.summary || item.title || "Unnamed work block";
    const meta = document.createElement("div");
    meta.className = "visual-timeline-meta";
    meta.textContent = [item.project, item.outcome, item.next_step].filter(Boolean).join(" · ");
    card.appendChild(summary);
    card.appendChild(meta);
    row.appendChild(marker);
    row.appendChild(card);
    workContentList.appendChild(row);
  });
}

async function loadWorkbenchData() {
  if (!evidenceLoading || !evidencePanels) {
    return;
  }

  evidenceLoading.textContent = "Loading screenshot evidence and insights...";
  try {
    const responses = await Promise.all([
      fetch(endpoint.screenshotEvents, {method: "GET"}),
      fetch(endpoint.dailyInsights, {method: "GET"}),
      fetch(endpoint.visualTimeline, {method: "GET"}),
      fetch(endpoint.workContent, {method: "GET"}),
    ]);
    const [
      screenshotResponse,
      insightsResponse,
      visualTimelineResponse,
      workContentResponse
    ] = responses;
    const screenshots = await screenshotResponse.json().catch(() => ({}));
    const insights = await insightsResponse.json().catch(() => ({}));
    const visualTimeline = await visualTimelineResponse.json().catch(() => ({}));
    const workContent = await workContentResponse.json().catch(() => ({}));

    const allResponsesOk = responses.every((response) => response.ok);
    if (!allResponsesOk) {
      showSummaryStatus("Workbench data failed to load.", true);
      return;
    }

    renderEvidenceList(screenshots.events || screenshots, screenshotEventsList);
    renderEvidenceList(
      insights.items || insights.insights || insights,
      dailyInsightsList
    );
    renderVisualTimeline(
      visualTimeline.items || visualTimeline,
      visualTimeline.status || "collecting"
    );
    renderWorkContent(workContent.items || workContent);
    evidencePanels.style.display = "block";
  } catch (error) {
    showSummaryStatus(error.message || "Workbench load failed", true);
  } finally {
    evidenceLoading.style.display = "none";
  }
}

if (summaryButton) {
  summaryButton.addEventListener("click", async () => {
    summaryButton.disabled = true;
    showSummaryStatus("Generating...");
    try {
      const response = await fetch(endpoint.summary, {
        method: "POST",
        headers: {"Accept": "application/json"}
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) {
        throw new Error(payload.error || "生成失败");
      }
      renderSummary(payload);
      showSummaryStatus("Done");
    } catch (error) {
      showSummaryStatus(error.message || "Generation failed", true);
    } finally {
      summaryButton.disabled = false;
    }
  });
}

function buildTimelineItem(item) {
  const row = document.createElement("div");
  row.className = "timeline-item";
  row.style.borderLeftColor = activityColors[item.activity] || "#94a3b8";

  const time = document.createElement("div");
  time.className = "timeline-time";
  time.textContent = `${item.start}-${item.end}`;
  row.appendChild(time);

  const content = document.createElement("div");
  content.className = "timeline-content";
  const activity = document.createElement("div");
  activity.className = "timeline-activity";
  activity.appendChild(document.createTextNode(`${item.activity} `));
  const confidence = document.createElement("span");
  confidence.className = "confidence";
  confidence.textContent = Number(item.confidence || 0).toFixed(2);
  activity.appendChild(confidence);
  content.appendChild(activity);

  [["timeline-apps", item.app || "unknown"], ["timeline-titles", item.title || ""],
   ["timeline-duration", `${Number(item.duration || 0).toFixed(2)}h`]].forEach(([name, value]) => {
    const element = document.createElement("div");
    element.className = name;
    element.textContent = value;
    content.appendChild(element);
  });

  const label = document.createElement("label");
  label.className = "correction-control";
  const hidden = document.createElement("span");
  hidden.className = "sr-only";
  hidden.textContent = "修正此时间段的活动分类";
  label.appendChild(hidden);
  const select = document.createElement("select");
  select.className = "correction-select timeline-clickable";
  select.dataset.sliceId = item.id;
  select.dataset.activity = item.activity;
  select.setAttribute("aria-label", `修正 ${item.app || "unknown"} 的活动分类`);
  validTypes.forEach((value) => {
    const option = document.createElement("option");
    option.value = value;
    option.textContent = value;
    option.selected = value === item.activity;
    select.appendChild(option);
  });
  label.appendChild(select);
  content.appendChild(label);
  row.appendChild(content);
  return row;
}

function renderTimeline(items) {
  if (!timeline) return;
  timeline.replaceChildren();
  if (!Array.isArray(items) || items.length === 0) {
    const empty = document.createElement("p");
    empty.className = "empty";
    empty.textContent = "暂无详细时间段数据";
    timeline.appendChild(empty);
    return;
  }
  items.forEach((item) => timeline.appendChild(buildTimelineItem(item)));
}

if (timeline) {
  timeline.addEventListener("change", async (event) => {
    const select = event.target.closest(".correction-select");
    if (!select) return;
    const current = select.dataset.activity || "unknown";
    const next = select.value;
    if (next === current) return;
    if (!validTypes.includes(next)) {
      select.value = current;
      showStatus(`无效分类: ${next}`, true);
      return;
    }
    select.disabled = true;
    try {
      const response = await fetch("/api/corrections", {
        method: "POST",
        headers: {"Content-Type": "application/json", "Accept": "application/json"},
        body: JSON.stringify({slice_id: select.dataset.sliceId, corrected_type: next})
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(payload.error || "纠错保存失败");
      select.dataset.activity = next;
      const row = select.closest(".timeline-item");
      if (row) row.style.borderLeftColor = activityColors[next] || "#94a3b8";
      const activity = row && row.querySelector(".timeline-activity");
      if (activity) {
        activity.replaceChildren(document.createTextNode(`${next} `));
        const confidence = document.createElement("span");
        confidence.className = "confidence";
        confidence.textContent = "用户纠正";
        activity.appendChild(confidence);
      }
      showStatus(`已保存纠错: ${payload.app} → ${next}`);
    } catch (error) {
      select.value = current;
      showStatus(error.message || "纠错保存失败", true);
    } finally {
      select.disabled = false;
    }
  });
}

async function refreshTimeline() {
  try {
    const response = await fetch("/api/timeline", {headers: {"Accept": "application/json"}});
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(payload.error || "刷新失败");
    renderTimeline(payload.items);
  } catch (error) {
    showStatus(`自动刷新失败: ${error.message || "网络错误"}`, true);
  }
}

window.setInterval(refreshTimeline, 60000);
loadWorkbenchData();
"""
