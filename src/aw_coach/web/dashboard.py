"""HTML dashboard rendering from package templates."""

from __future__ import annotations

import html as html_lib
from datetime import date
from importlib import resources
from pathlib import Path

from aw_coach.analyzer import AnalysisResult
from aw_coach.config import Config
from aw_coach.reports.markdown import ReportGenerator
from aw_coach.web.helpers import (
    build_hourly_timeline,
    build_slice_timeline,
    render_activity_breakdown,
    render_death_loops,
    render_hourly_timeline,
    render_slice_timeline,
    render_suggestions,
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
    correction_panel = (
        '<div id="correction-status" class="correction-status" '
        'role="status" aria-live="polite"></div>'
        if interactive
        else ""
    )
    ai_summary_hint = (
        "基于今日活动、切换循环与近期纠错生成。"
        if interactive
        else "静态页面不调用 LLM；运行 aw-coach serve 后可生成。"
    )
    ai_summary_placeholder = (
        "点击按钮后会生成本次工作总结。"
        if interactive
        else "本页为静态只读面板。"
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
            "effective_hours": f"{analysis.effective_hours:.1f}",
            "continuous_focus_hours": f"{continuous_focus_hours:.1f}",
            "focus_score": analysis.focus_score,
            "productivity_score": analysis.productivity_score,
            "switch_count": analysis.switch_count,
            "death_loop_count": len(analysis.death_loops),
            "breakdown_html": render_activity_breakdown(breakdown),
            "timeline_html": timeline_html,
            "death_loops_html": render_death_loops(analysis.death_loops),
            "suggestions_html": render_suggestions(suggestions),
            "correction_panel": correction_panel,
            "ai_summary_hint": ai_summary_hint,
            "ai_summary_disabled": "" if interactive else "disabled",
            "ai_summary_placeholder": ai_summary_placeholder,
            "interactive_script_tag": interactive_script_tag,
        },
    )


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
const statusBox = document.getElementById("correction-status");
const summaryButton = document.getElementById("ai-summary-button");
const summaryStatus = document.getElementById("ai-summary-status");
const summaryOutput = document.getElementById("ai-summary-output");
const timeline = document.querySelector(".timeline");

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
  summaryOutput.textContent = "暂无总结。";
}

if (summaryButton) {
  summaryButton.addEventListener("click", async () => {
    summaryButton.disabled = true;
    showSummaryStatus("生成中...");
    try {
      const response = await fetch("/api/summary", {
        method: "POST",
        headers: {"Accept": "application/json"}
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) {
        throw new Error(payload.error || "生成失败");
      }
      renderSummary(payload);
      showSummaryStatus("已生成");
    } catch (error) {
      showSummaryStatus(error.message || "生成失败", true);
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
"""
