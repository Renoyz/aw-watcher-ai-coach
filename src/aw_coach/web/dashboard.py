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
    action_center: bool = False,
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
    show_action_center = interactive or action_center
    action_center_nav = (
        '<a href="#action-center">待处理 <span id="inbox-open-count" '
        'class="nav-badge">0</span></a>'
        '<a href="#message-feed">消息 <span id="message-unread-count" '
        'class="nav-badge">0</span></a>'
        if show_action_center
        else ""
    )
    action_center_panel = (
        """
    <section id="action-center" class="section">
      <div class="section-heading">
        <h2>待处理行动项</h2>
        <div class="section-actions">
          <button id="inbox-handle-all" class="secondary-button" type="button">
            全部标记已处理
          </button>
          <button id="inbox-dismiss-all" class="secondary-button" type="button">全部忽略</button>
        </div>
      </div>
      <div id="inbox-status" class="action-status" role="status" aria-live="polite"></div>
      <div id="inbox-list" class="action-list"><p class="empty">正在加载待处理行动项…</p></div>
    </section>

    <section id="message-feed" class="section">
      <div class="section-heading">
        <h2>消息</h2>
        <button id="message-read-all" class="secondary-button" type="button">全部标记已读</button>
      </div>
      <div id="message-status" class="action-status" role="status" aria-live="polite"></div>
      <div id="message-list" class="action-list"><p class="empty">正在加载消息…</p></div>
    </section>
        """
        if show_action_center
        else ""
    )
    action_center_script_tag = (
        '<script src="action-center.js"></script>'
        if action_center and not interactive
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
            "action_center_nav": action_center_nav,
            "action_center_panel": action_center_panel,
            "action_center_script_tag": action_center_script_tag,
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
    if not (
        getattr(screenshot_config, "enabled", False)
        and getattr(screenshot_config, "consent_granted", True)
    ):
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
    action_center = getattr(config, "db_path", None) is not None
    legacy_html = dashboard_html(
        config,
        target,
        analysis,
        slices=slices,
        rules=rules,
        action_center=action_center,
    )
    web_dir = config.reports_dir / "web"
    web_dir.mkdir(parents=True, exist_ok=True)
    legacy_path = web_dir / "legacy.html"
    legacy_path.write_text(legacy_html, encoding="utf-8")
    html = render_template(
        "dashboard_v2.html", {"target_date": target.isoformat()}
    )
    html_path = web_dir / "index.html"
    html_path.write_text(html, encoding="utf-8")
    (web_dir / "index-v2.html").write_text(html, encoding="utf-8")
    assets_dir = web_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    static_dir = resources.files("aw_coach").joinpath("web").joinpath("static")
    for name in ("visual-timeline.css", "visual-timeline.js"):
        assets_dir.joinpath(name).write_text(
            static_dir.joinpath(name).read_text(encoding="utf-8"),
            encoding="utf-8",
        )
    if action_center:
        (web_dir / "action-center.js").write_text(
            _action_center_script(), encoding="utf-8"
        )
    return html_path


def generate_report_page(config: Config, target: date, markdown: str) -> Path:
    from aw_coach.reports.presentation import split_report_audit

    main_markdown, audit_markdown = split_report_audit(markdown)
    html = render_template(
        "report.html",
        {
            "target_date": target.isoformat(),
            "report_main": html_lib.escape(main_markdown, quote=True),
            "report_audit": html_lib.escape(audit_markdown, quote=True),
            "audit_hidden": "" if audit_markdown else "hidden",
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
  "design", "entertainment", "admin", "social", "communication", "terminal", "ai_assisted"
];
const activityColors = {
  programming: "#2563eb", writing: "#7c3aed", design: "#db2777",
  research: "#d97706", meeting: "#059669", admin: "#64748b",
  social: "#dc2626", entertainment: "#4f46e5", communication: "#10b981",
  terminal: "#0ea5e9", ai_assisted: "#0891b2"
};
const endpoint = {
  summary: "/api/summary",
  corrections: "/api/corrections",
  screenshotEvents: "/api/screenshot-events",
  dailyInsights: "/api/daily-insights",
  visualTimeline: "/api/visual-timeline",
  workContent: "/api/work-content",
  inbox: "/api/inbox",
  inboxBulk: "/api/inbox/bulk-respond",
  messages: "/api/messages",
  messagesRead: "/api/messages/read"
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
const inboxList = document.getElementById("inbox-list");
const inboxStatus = document.getElementById("inbox-status");
const inboxOpenCount = document.getElementById("inbox-open-count");
const inboxHandleAll = document.getElementById("inbox-handle-all");
const inboxDismissAll = document.getElementById("inbox-dismiss-all");
const messageList = document.getElementById("message-list");
const messageStatus = document.getElementById("message-status");
const messageUnreadCount = document.getElementById("message-unread-count");
const messageReadAll = document.getElementById("message-read-all");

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

function setActionStatus(node, message, isError = false) {
  if (!node) return;
  node.textContent = message;
  node.className = isError ? "action-status error" : "action-status";
}

async function postJson(url, payload) {
  const response = await fetch(url, {
    method: "POST",
    headers: {"Content-Type": "application/json", "Accept": "application/json"},
    body: JSON.stringify(payload)
  });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(body.error || "操作失败");
  return body;
}

function actionButton(label, action, itemId, primary = false) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = primary ? "action-button primary" : "action-button danger";
  button.dataset.action = action;
  button.dataset.itemId = String(itemId);
  button.textContent = label;
  return button;
}

function renderInbox(payload) {
  if (!inboxList) return;
  const items = Array.isArray(payload.items) ? payload.items : [];
  const count = Number(payload.counts && payload.counts.open || items.length);
  if (inboxOpenCount) inboxOpenCount.textContent = String(count);
  inboxList.replaceChildren();
  if (items.length === 0) {
    const empty = document.createElement("p");
    empty.className = "empty";
    empty.textContent = "暂无待处理行动项。";
    inboxList.appendChild(empty);
    return;
  }
  items.forEach((item) => {
    const card = document.createElement("article");
    card.className = "action-card";
    card.dataset.itemId = String(item.id);
    const title = document.createElement("div");
    title.className = "action-card-title";
    title.textContent = item.signal_type || "行动项";
    const meta = document.createElement("div");
    meta.className = "action-card-meta";
    const occurrences = Number(item.occurrence_count || 1);
    meta.textContent = `${item.local_last_seen || item.local_timestamp || ""} · ` +
      `严重度 ${Number(item.severity || 0).toFixed(1)} · 出现 ${occurrences} 次`;
    const body = document.createElement("div");
    body.className = "action-card-body";
    body.textContent = item.evidence || item.reason || "";
    const actions = document.createElement("div");
    actions.className = "action-card-actions";
    actions.appendChild(actionButton("标记已处理", "accept", item.id, true));
    actions.appendChild(actionButton("忽略", "dismiss", item.id));
    card.appendChild(title);
    card.appendChild(meta);
    card.appendChild(body);
    card.appendChild(actions);
    inboxList.appendChild(card);
  });
}

function safeDetailLink(value) {
  if (!value) return null;
  try {
    const url = new URL(value, window.location.origin);
    if (!['http:', 'https:'].includes(url.protocol)) return null;
    const link = document.createElement("a");
    link.className = "message-link";
    link.href = url.href;
    link.textContent = "查看详情";
    link.rel = "noreferrer";
    return link;
  } catch (error) {
    return null;
  }
}

function renderMessages(payload) {
  if (!messageList) return;
  const items = Array.isArray(payload.items) ? payload.items : [];
  const unread = Number(payload.counts && payload.counts.unread || 0);
  if (messageUnreadCount) messageUnreadCount.textContent = String(unread);
  messageList.replaceChildren();
  if (items.length === 0) {
    const empty = document.createElement("p");
    empty.className = "empty";
    empty.textContent = "暂无消息。";
    messageList.appendChild(empty);
    return;
  }
  items.forEach((item) => {
    const card = document.createElement("article");
    card.className = item.status === "unread" ? "action-card unread" : "action-card";
    const title = document.createElement("div");
    title.className = "action-card-title";
    title.textContent = item.title || item.kind || "AI Coach 消息";
    const meta = document.createElement("div");
    meta.className = "action-card-meta";
    const readState = item.status === "unread" ? "未读" : "已读";
    meta.textContent = `${item.local_timestamp || ""} · ${readState}`;
    const body = document.createElement("div");
    body.className = "action-card-body";
    body.textContent = item.body || "";
    card.appendChild(title);
    card.appendChild(meta);
    card.appendChild(body);
    const actions = document.createElement("div");
    actions.className = "action-card-actions";
    const link = safeDetailLink(item.detail_url);
    if (link) actions.appendChild(link);
    if (item.status === "unread") {
      actions.appendChild(actionButton("标记已读", "read", item.id, true));
    }
    card.appendChild(actions);
    messageList.appendChild(card);
  });
}

async function loadActionCenter() {
  if (!inboxList || !messageList) return;
  try {
    const [inboxResponse, messageResponse] = await Promise.all([
      fetch(endpoint.inbox, {headers: {"Accept": "application/json"}}),
      fetch(endpoint.messages, {headers: {"Accept": "application/json"}})
    ]);
    const inboxPayload = await inboxResponse.json().catch(() => ({}));
    const messagePayload = await messageResponse.json().catch(() => ({}));
    if (!inboxResponse.ok || !messageResponse.ok) throw new Error("行动中心加载失败");
    renderInbox(inboxPayload);
    renderMessages(messagePayload);
  } catch (error) {
    setActionStatus(inboxStatus, error.message || "行动中心加载失败", true);
  }
}

if (inboxList) {
  inboxList.addEventListener("click", async (event) => {
    const button = event.target.closest("button[data-action]");
    if (!button) return;
    button.disabled = true;
    try {
      await postJson("/api/inbox/respond", {
        id: Number(button.dataset.itemId),
        action: button.dataset.action
      });
      setActionStatus(inboxStatus, "行动项已更新。");
      await loadActionCenter();
    } catch (error) {
      setActionStatus(inboxStatus, error.message || "更新失败", true);
      button.disabled = false;
    }
  });
}

async function respondToVisibleInbox(action) {
  if (!inboxList) return;
  const ids = Array.from(inboxList.querySelectorAll("[data-item-id]"))
    .map((node) => Number(node.dataset.itemId)).filter((value) => value > 0);
  if (ids.length === 0) return;
  await postJson(endpoint.inboxBulk, {ids, action});
  await loadActionCenter();
}

if (inboxHandleAll) inboxHandleAll.addEventListener("click", async () => {
  try {
    await respondToVisibleInbox("accept");
    setActionStatus(inboxStatus, "可见行动项已全部标记为已处理。");
  } catch (error) {
    setActionStatus(inboxStatus, error.message || "批量更新失败", true);
  }
});
if (inboxDismissAll) inboxDismissAll.addEventListener("click", async () => {
  try {
    await respondToVisibleInbox("dismiss");
    setActionStatus(inboxStatus, "可见行动项已全部忽略。");
  } catch (error) {
    setActionStatus(inboxStatus, error.message || "批量更新失败", true);
  }
});

if (messageList) messageList.addEventListener("click", async (event) => {
  const button = event.target.closest('button[data-action="read"]');
  if (!button) return;
  button.disabled = true;
  try {
    await postJson(endpoint.messagesRead, {ids: [Number(button.dataset.itemId)]});
    setActionStatus(messageStatus, "消息已标记为已读。");
    await loadActionCenter();
  } catch (error) {
    setActionStatus(messageStatus, error.message || "更新失败", true);
    button.disabled = false;
  }
});

if (messageReadAll) messageReadAll.addEventListener("click", async () => {
  try {
    await postJson(endpoint.messagesRead, {all: true});
    setActionStatus(messageStatus, "全部消息已标记为已读。");
    await loadActionCenter();
  } catch (error) {
    setActionStatus(messageStatus, error.message || "更新失败", true);
  }
});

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
loadActionCenter();
"""


def _action_center_script() -> str:
    return """
const actionEndpoints = {
  inbox: "/api/inbox",
  inboxRespond: "/api/inbox/respond",
  inboxBulk: "/api/inbox/bulk-respond",
  messages: "/api/messages",
  messagesRead: "/api/messages/read"
};
const inboxList = document.getElementById("inbox-list");
const inboxStatus = document.getElementById("inbox-status");
const inboxOpenCount = document.getElementById("inbox-open-count");
const inboxHandleAll = document.getElementById("inbox-handle-all");
const inboxDismissAll = document.getElementById("inbox-dismiss-all");
const messageList = document.getElementById("message-list");
const messageStatus = document.getElementById("message-status");
const messageUnreadCount = document.getElementById("message-unread-count");
const messageReadAll = document.getElementById("message-read-all");

function setStatus(node, message, isError = false) {
  if (!node) return;
  node.textContent = message;
  node.className = isError ? "action-status error" : "action-status";
}

async function postAction(url, payload) {
  const response = await fetch(url, {
    method: "POST",
    headers: {"Content-Type": "application/json", "Accept": "application/json"},
    body: JSON.stringify(payload)
  });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(body.error || "操作失败");
  return body;
}

function makeButton(label, action, itemId, primary = false) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = primary ? "action-button primary" : "action-button danger";
  button.dataset.action = action;
  button.dataset.itemId = String(itemId);
  button.textContent = label;
  return button;
}

function renderInbox(payload) {
  const items = Array.isArray(payload.items) ? payload.items : [];
  const count = Number(payload.counts && payload.counts.open || items.length);
  if (inboxOpenCount) inboxOpenCount.textContent = String(count);
  inboxList.replaceChildren();
  if (items.length === 0) {
    const empty = document.createElement("p");
    empty.className = "empty";
    empty.textContent = "暂无待处理行动项。";
    inboxList.appendChild(empty);
    return;
  }
  items.forEach((item) => {
    const card = document.createElement("article");
    card.className = "action-card";
    card.dataset.itemId = String(item.id);
    const title = document.createElement("div");
    title.className = "action-card-title";
    title.textContent = item.signal_type || "行动项";
    const meta = document.createElement("div");
    meta.className = "action-card-meta";
    meta.textContent = `${item.local_last_seen || item.local_timestamp || ""} · ` +
      `严重度 ${Number(item.severity || 0).toFixed(1)} · ` +
      `出现 ${Number(item.occurrence_count || 1)} 次`;
    const body = document.createElement("div");
    body.className = "action-card-body";
    body.textContent = item.evidence || item.reason || "";
    const actions = document.createElement("div");
    actions.className = "action-card-actions";
    actions.appendChild(makeButton("标记已处理", "accept", item.id, true));
    actions.appendChild(makeButton("忽略", "dismiss", item.id));
    card.append(title, meta, body, actions);
    inboxList.appendChild(card);
  });
}

function detailLink(value) {
  if (!value) return null;
  try {
    const url = new URL(value, window.location.origin);
    if (!["http:", "https:"].includes(url.protocol)) return null;
    const link = document.createElement("a");
    link.className = "message-link";
    link.href = url.href;
    link.textContent = "查看详情";
    link.rel = "noreferrer";
    return link;
  } catch (error) {
    return null;
  }
}

function renderMessages(payload) {
  const items = Array.isArray(payload.items) ? payload.items : [];
  const unread = Number(payload.counts && payload.counts.unread || 0);
  if (messageUnreadCount) messageUnreadCount.textContent = String(unread);
  messageList.replaceChildren();
  if (items.length === 0) {
    const empty = document.createElement("p");
    empty.className = "empty";
    empty.textContent = "暂无消息。";
    messageList.appendChild(empty);
    return;
  }
  items.forEach((item) => {
    const card = document.createElement("article");
    card.className = item.status === "unread" ? "action-card unread" : "action-card";
    const title = document.createElement("div");
    title.className = "action-card-title";
    title.textContent = item.title || item.kind || "AI Coach 消息";
    const meta = document.createElement("div");
    meta.className = "action-card-meta";
    const readState = item.status === "unread" ? "未读" : "已读";
    meta.textContent = `${item.local_timestamp || ""} · ${readState}`;
    const body = document.createElement("div");
    body.className = "action-card-body";
    body.textContent = item.body || "";
    const actions = document.createElement("div");
    actions.className = "action-card-actions";
    const link = detailLink(item.detail_url);
    if (link) actions.appendChild(link);
    if (item.status === "unread") {
      actions.appendChild(makeButton("标记已读", "read", item.id, true));
    }
    card.append(title, meta, body, actions);
    messageList.appendChild(card);
  });
}

async function loadActionCenter() {
  try {
    const [inboxResponse, messageResponse] = await Promise.all([
      fetch(actionEndpoints.inbox, {headers: {"Accept": "application/json"}}),
      fetch(actionEndpoints.messages, {headers: {"Accept": "application/json"}})
    ]);
    const inbox = await inboxResponse.json().catch(() => ({}));
    const messages = await messageResponse.json().catch(() => ({}));
    if (!inboxResponse.ok || !messageResponse.ok) throw new Error("行动中心加载失败");
    renderInbox(inbox);
    renderMessages(messages);
  } catch (error) {
    setStatus(inboxStatus, error.message || "行动中心加载失败", true);
  }
}

inboxList.addEventListener("click", async (event) => {
  const button = event.target.closest("button[data-action]");
  if (!button) return;
  button.disabled = true;
  try {
    await postAction(actionEndpoints.inboxRespond, {
      id: Number(button.dataset.itemId), action: button.dataset.action
    });
    setStatus(inboxStatus, "行动项已更新。");
    await loadActionCenter();
  } catch (error) {
    setStatus(inboxStatus, error.message || "更新失败", true);
    button.disabled = false;
  }
});

async function respondVisible(action) {
  const ids = Array.from(inboxList.querySelectorAll("[data-item-id]"))
    .map((node) => Number(node.dataset.itemId)).filter((value) => value > 0);
  if (!ids.length) return;
  await postAction(actionEndpoints.inboxBulk, {ids, action});
  await loadActionCenter();
}

inboxHandleAll.addEventListener("click", async () => {
  try {
    await respondVisible("accept");
    setStatus(inboxStatus, "可见行动项已全部标记为已处理。");
  } catch (error) {
    setStatus(inboxStatus, error.message || "批量更新失败", true);
  }
});
inboxDismissAll.addEventListener("click", async () => {
  try {
    await respondVisible("dismiss");
    setStatus(inboxStatus, "可见行动项已全部忽略。");
  } catch (error) {
    setStatus(inboxStatus, error.message || "批量更新失败", true);
  }
});
messageList.addEventListener("click", async (event) => {
  const button = event.target.closest('button[data-action="read"]');
  if (!button) return;
  try {
    await postAction(actionEndpoints.messagesRead, {ids: [Number(button.dataset.itemId)]});
    setStatus(messageStatus, "消息已标记为已读。");
    await loadActionCenter();
  } catch (error) {
    setStatus(messageStatus, error.message || "更新失败", true);
  }
});
messageReadAll.addEventListener("click", async () => {
  try {
    await postAction(actionEndpoints.messagesRead, {all: true});
    setStatus(messageStatus, "全部消息已标记为已读。");
    await loadActionCenter();
  } catch (error) {
    setStatus(messageStatus, error.message || "更新失败", true);
  }
});
loadActionCenter();
"""
