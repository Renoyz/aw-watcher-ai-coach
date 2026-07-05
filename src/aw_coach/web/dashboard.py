"""HTML dashboard rendering from package templates."""

from __future__ import annotations

import html as html_lib
from datetime import date
from importlib import resources
from pathlib import Path

from aw_coach.analyzer import AnalysisResult
from aw_coach.reports.markdown import ReportGenerator
from aw_coach.web.helpers import (
    build_activity_heatmap,
    build_daily_overview,
    build_hourly_timeline,
    build_slice_timeline,
    render_activity_heatmap,
    render_death_loops,
    render_evidence_panel,
    render_hourly_timeline,
    render_suggestions,
    render_slice_timeline,
    safe_json,
)


def render_template(name: str, context: dict) -> str:
    template = (
        resources.files("aw_coach")
        .joinpath("web", "templates", name)
        .read_text(encoding="utf-8")
    )
    for key, value in context.items():
        template = template.replace("{{ " + key + " }}", str(value))
    return template


def dashboard_html(
    config: object,
    target: date,
    analysis: AnalysisResult,
    slices=None,
    rules=None,
    interactive: bool = False,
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

    overview = build_daily_overview(analysis)
    heatmap = build_activity_heatmap(slices, rules)
    heatmap_html = render_activity_heatmap(heatmap)
    evidence_panel = render_evidence_panel(interactive=interactive)

    correction_panel = (
        '<div id="correction-status" class="correction-status"></div>'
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

    return render_template(
        "dashboard.html",
        {
            "target_date": target.isoformat(),
            "effective_hours": overview["effective_hours"],
            "deep_work_hours": overview["deep_work_hours"],
            "focus_score": overview["focus_score"],
            "productivity_score": overview["productivity_score"],
            "switch_count": analysis.switch_count,
            "death_loop_count": len(analysis.death_loops),
            "labels_json": safe_json(list(analysis.activity_breakdown.keys())),
            "values_json": safe_json(
                [round(v, 2) for v in analysis.activity_breakdown.values()]
            ),
            "timeline_html": timeline_html,
            "death_loops_html": render_death_loops(analysis.death_loops),
            "suggestions_html": render_suggestions(suggestions),
            "workbench_summary": html_lib.escape(overview["summary"], quote=True),
            "focus_level": overview["focus_level"],
            "deep_work_ratio": overview["deep_ratio"],
            "top_activity": overview["top_activity"],
            "heatmap_html": heatmap_html,
            "evidence_panel_html": evidence_panel,
            "correction_panel": correction_panel,
            "ai_summary_hint": ai_summary_hint,
            "ai_summary_disabled": "" if interactive else "disabled",
            "ai_summary_placeholder": ai_summary_placeholder,
            "interactive_script": interactive_script,
        },
    )


def generate_html_dashboard(
    config: object,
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


def generate_report_page(config: object, target: date, markdown: str) -> Path:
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
const endpoint = {
  summary: "/api/summary",
  corrections: "/api/corrections",
  screenshotEvents: "/api/screenshot-events",
  dailyInsights: "/api/daily-insights",
  visualTimeline: "/api/visual-timeline"
};
const statusBox = document.getElementById("correction-status");
const summaryButton = document.getElementById("ai-summary-button");
const summaryStatus = document.getElementById("ai-summary-status");
const summaryOutput = document.getElementById("ai-summary-output");
const evidenceLoading = document.getElementById("evidence-loading");
const evidencePanels = document.getElementById("evidence-panels");
const screenshotEventsList = document.getElementById("screenshot-events-list");
const dailyInsightsList = document.getElementById("daily-insights-list");
const visualTimelineList = document.getElementById("visual-timeline-list");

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

function renderVisualTimeline(items) {
  if (!visualTimelineList) return;
  visualTimelineList.replaceChildren();
  if (!Array.isArray(items) || items.length === 0) {
    const empty = document.createElement("p");
    empty.className = "empty";
    empty.textContent = "暂无视觉活动时间线";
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

async function loadWorkbenchData() {
  if (!evidenceLoading || !evidencePanels) {
    return;
  }

  evidenceLoading.textContent = "Loading screenshot evidence and insights...";
  try {
    const [screenshotResponse, insightsResponse, visualTimelineResponse] = await Promise.all([
      fetch(endpoint.screenshotEvents, {method: "GET"}),
      fetch(endpoint.dailyInsights, {method: "GET"}),
      fetch(endpoint.visualTimeline, {method: "GET"}),
    ]);
    const screenshots = await screenshotResponse.json().catch(() => ({}));
    const insights = await insightsResponse.json().catch(() => ({}));
    const visualTimeline = await visualTimelineResponse.json().catch(() => ({}));

    if (!screenshotResponse.ok || !insightsResponse.ok || !visualTimelineResponse.ok) {
      showSummaryStatus("Workbench data failed to load.", true);
      return;
    }

    renderEvidenceList(screenshots.events || screenshots, screenshotEventsList);
    renderEvidenceList(
      insights.items || insights.insights || insights,
      dailyInsightsList
    );
    renderVisualTimeline(visualTimeline.items || visualTimeline);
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
      const response = await fetch(endpoint.summary, {method: "POST"});
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) {
        showSummaryStatus(payload.error || "Generation failed", true);
        return;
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

document.querySelectorAll(".timeline-clickable").forEach((item) => {
  item.addEventListener("click", async () => {
    const current = item.dataset.activity || "unknown";
    const next = window.prompt(`Correct classification (${validTypes.join(", ")})`, current);
    if (!next) return;
    if (!validTypes.includes(next)) {
      showStatus(`Invalid type: ${next}`, true);
      return;
    }
    const response = await fetch(endpoint.corrections, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({slice_id: item.dataset.sliceId, corrected_type: next})
    });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) {
      showStatus(payload.error || "Correction failed", true);
      return;
    }
    item.dataset.activity = next;
    const activity = item.querySelector(".timeline-activity");
    if (activity) activity.firstChild.textContent = next + " ";
    showStatus(`Saved correction: ${payload.app} -> ${next}`);
  });
});

loadWorkbenchData();
"""
