"use strict";

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

const labels = {
  programming: "开发", ai_assisted: "AI 协作", terminal: "终端", writing: "写作", research: "调研",
  meeting: "会议", communication: "沟通", social: "社交", design: "设计", admin: "行政",
  entertainment: "娱乐", unknown: "其他", sensitive: "其他"
};

const state = {
  date: document.body.dataset.defaultDate,
  day: null,
  activity: "all",
  keyOnly: false,
  reviewOnly: false,
  selectedStage: null,
  rawCursor: null,
  rawLoading: false,
  rawQuery: "",
  undoAction: null,
  toastTimer: null,
  lastFocus: new Map(),
  pendingRefresh: false,
  refreshing: false
};

function node(tag, className, text) {
  const value = document.createElement(tag);
  if (className) value.className = className;
  if (text !== undefined && text !== null) value.textContent = String(text);
  return value;
}

function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("class", "icon");
  svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
  use.setAttribute("href", `#i-${name}`);
  svg.append(use);
  return svg;
}

async function api(path, options = {}) {
  const init = {headers: {Accept: "application/json"}, ...options};
  if (Object.prototype.hasOwnProperty.call(options, "body")) {
    init.headers = {...init.headers, "Content-Type": "application/json"};
    init.body = JSON.stringify(options.body);
  }
  const response = await fetch(path, init);
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(payload.error || `请求失败 (${response.status})`);
    error.status = response.status;
    throw error;
  }
  return payload;
}

function formatDuration(seconds) {
  const total = Math.max(0, Math.round(Number(seconds) || 0));
  if (total < 60) return "<1m";
  const totalMinutes = Math.round(total / 60);
  const hours = Math.floor(totalMinutes / 60);
  const minutes = totalMinutes % 60;
  if (hours) return `${hours}h ${String(minutes).padStart(2, "0")}m`;
  return `${minutes}m`;
}

function stageDurationLabel(stage) {
  const active = Math.max(0, Number(stage.duration_sec) || 0);
  const span = Math.max(0, Number(stage.span_sec) || 0);
  if (!(stage.sources?.window > 0)) {
    return span >= 60 ? `视觉跨度 ${formatDuration(span)}` : "瞬时视觉证据";
  }
  const activeLabel = `有效 ${formatDuration(active)}`;
  if (span > 0 && Math.abs(span - active) >= 60) {
    return `${activeLabel} / 跨度 ${formatDuration(span)}`;
  }
  return activeLabel;
}

function formatChineseDate(value) {
  const date = new Date(`${value}T12:00:00`);
  return {
    short: `${date.getMonth() + 1}月${date.getDate()}日`,
    long: `${date.getFullYear()}年${date.getMonth() + 1}月${date.getDate()}日`,
    weekday: new Intl.DateTimeFormat("zh-CN", {weekday: "long"}).format(date)
  };
}

function typeClass(type) {
  return `type-${Object.prototype.hasOwnProperty.call(labels, type) ? type : "unknown"}`;
}

function filterGroup(type) {
  if (type === "ai_assisted") return "programming";
  if (type === "social") return "meeting";
  if (["programming", "writing", "research", "meeting", "design", "admin"].includes(type)) return type;
  return "other";
}

async function loadDay() {
  $("#timeline-loading").hidden = false;
  $("#stage-list").replaceChildren();
  $("#stage-empty").hidden = true;
  try {
    const payload = await api(`/api/v2/day?date=${encodeURIComponent(state.date)}`);
    state.day = payload;
    renderDay(payload);
  } catch (error) {
    $("#timeline-loading").hidden = true;
    $("#stage-empty").hidden = false;
    $("#stage-empty strong").textContent = "工作回顾加载失败";
    $("#stage-empty p").textContent = error.message;
    showToast(error.message, true);
  }
}

function renderDay(day) {
  const dateInfo = formatChineseDate(day.date);
  $("#current-date").textContent = `${dateInfo.short}${day.date === today() ? " · 今天" : ""}`;
  $("#current-weekday").textContent = dateInfo.weekday;
  $("#rail-date").textContent = dateInfo.long;
  $("#rail-weekday").textContent = dateInfo.weekday;
  $("#date-picker").value = day.date;
  $("#updated-at").textContent = `${new Date(day.generated_at).toLocaleTimeString("zh-CN", {hour: "2-digit", minute: "2-digit"})} 已更新`;
  $("#hero-title").textContent = day.headline;
  $("#effective-time").textContent = formatDuration(day.overview.effective_seconds);
  $("#deep-time").textContent = formatDuration(day.overview.deep_work_seconds);
  $("#primary-activity").textContent = day.overview.primary_activity_label;
  $("#review-count").textContent = String(day.overview.review_count);
  $("#raw-count").textContent = String(day.counts.raw_events);
  $("#stage-count").textContent = `${day.counts.stages} 个阶段`;
  $("#open-report").href = `/report-editor.html?kind=daily&start=${encodeURIComponent(day.date)}`;
  renderQuality(day);
  renderPrivacy(day.status);
  renderVisionHealth(day.status?.visual || {}, day.visual_attempts || []);
  renderTimeMap(day.time_map);
  renderFilterCounts(day.stages);
  renderStages();
  renderInsights(day);
  $("#timeline-loading").hidden = true;
}

let trendRequest = 0;
const percent = value => value == null ? "未知" : Math.round(value * 100) + "%";
const elapsed = seconds => seconds == null ? "未知" : seconds ? formatDuration(seconds) : "0m";

function renderQuality(day) {
  const q = day.quality || {}, v = q.visual || {};
  $("#coverage-caption").textContent = "离开状态覆盖 " + percent(q.afk_coverage) +
    " · 任务归属 " + percent(q.task_coverage) + " · 项目归属 " + percent(q.project_coverage);
  $("#quality-detail").textContent = "状态未知 " + elapsed(q.unknown_seconds) +
    " · 窗口间缺口 " + elapsed(q.gap_seconds) + " · 待核对确认 " + (q.pending_confirmations ?? 0) +
    " · 可用视觉记录 " + (v.usable ?? 0) + " · 低置信 " + (v.low_confidence ?? 0) +
    " · 解析失败 " + (v.parse_failed ?? 0) + " · 截断 " + (v.truncated ?? 0);
  if ($("#activity-trends").open) loadTrends();
}

async function loadTrends() {
  const request = ++trendRequest, day = state.date;
  const project = $("#trend-project"), out = $("#trend-result");
  const query = new URLSearchParams({date: day, days: $("#trend-period").value, project: project.value});
  out.textContent = "正在读取本机活动…";
  try {
    const data = await api("/api/v2/trends?" + query);
    if (request !== trendRequest || day !== state.date) return;
    const names = new Set([...data.projects, data.project]);
    project.replaceChildren(new Option("全部项目", ""));
    for (const name of names) if (name) project.add(new Option(name, name));
    project.value = data.project;
    out.replaceChildren();
    for (const period of [data.current, data.previous]) {
      const rate = period.switches_per_hour;
      const title = period.start + " 至 " + period.end + " · 有样本 " + period.sample_days + "/" + data.days + " 天";
      out.append(node("strong", "", title), node("p", "", "有效 " + elapsed(period.effective_seconds) +
        " · 连续专注 " + elapsed(period.deep_work_seconds) + " · 每有效小时切换 " +
        (rate == null ? "未知" : rate.toFixed(1) + " 次") + " · 离开状态覆盖 " + percent(period.afk_coverage)));
      const series = node("div", "trend-days");
      for (const item of period.daily) {
        const label = item.status === "ok" ? elapsed(item.effective_seconds) :
          ({missing: "无记录", unavailable: "不可用", no_project_evidence: "无项目证据"})[item.status];
        const button = node("button", item.status);
        button.type = "button";
        button.append(node("span", "", item.date.slice(5)), node("strong", "", label));
        button.title = item.date + " · 打开当日记录";
        button.addEventListener("click", () => {
          state.date = item.date;
          $("#activity-trends").open = false;
          resetDay();
        });
        series.append(button);
      }
      out.append(series);
    }
  } catch (error) {
    if (request === trendRequest && day === state.date) out.textContent = error.message;
  }
}

$("#activity-trends").addEventListener("toggle", event => {
  if (event.currentTarget.open) loadTrends();
  else trendRequest++;
});
$("#trend-period").addEventListener("change", loadTrends);
$("#trend-project").addEventListener("change", loadTrends);

function renderPrivacy(status) {
  const button = $("#privacy-status");
  button.classList.toggle("disabled", status.state === "disabled");
  const copy = status.state === "disabled" ? "视觉分析未开启" : status.state === "ready" ? "视觉分析已开启" : "视觉数据采集中";
  $("span:last-child", button).textContent = copy;
  button.dataset.message = `${copy}。原始截图不持久化；Kimi 返回 JSON 仅保存在本机并可在证据详情中展开。`;
}

async function reviewScreenshotPrivacy(promptOnlyWhenRequired = false) {
  try {
    const privacy = await api("/api/privacy");
    const button = $("#privacy-status");
    const active = privacy.screenshot_enabled;
    const pending = privacy.review_required;
    $("span:last-child", button).textContent = pending ? "需要隐私确认" : active ? "本地采样已开启" : "本地采样已关闭";
    button.dataset.message = `本地采样${active ? "已开启" : "已关闭"}；原始截图不落盘；远程视觉${privacy.remote_vision_enabled ? "已单独开启" : "未开启"}。`;
    if (promptOnlyWhenRequired && !pending) return;
    const accepted = window.confirm(
      "是否启用本地截图采样？\n\n默认最多每 10 分钟一帧；原始截图不会写入磁盘；本机可能保存少量 OCR 片段作为报告证据；远程视觉仍需单独开启。\n\n确定=同意启用，取消=拒绝并保持关闭。"
    );
    const updated = await api("/api/privacy/consent", {method: "POST", body: {accepted}});
    $("span:last-child", button).textContent = updated.screenshot_enabled ? "本地采样已开启" : "本地采样已关闭";
    showToast(updated.screenshot_enabled ? "已记录同意，本地采样将在下一周期生效。" : "已记录拒绝，本地采样保持关闭。");
  } catch (error) {
    showToast(error.message, true);
  }
}

function renderVisionHealth(metrics, visual_attempts) {
  const attempts = Number(metrics.attempts) || 0;
  const succeeded = Number(metrics.succeeded) || 0;
  const failed = Number(metrics.failed) || 0;
  const cadence = Number(metrics.interval_minutes) || 0;
  const latest = metrics.latest_success_at ? String(metrics.latest_success_at).slice(11, 16) : "暂无";
  $("#vision-health-summary").textContent = `成功 ${succeeded}/${attempts} · 失败 ${failed} · ${cadence}分钟周期 · 最近成功 ${latest}`;
  const list = $("#vision-attempts");
  list.replaceChildren();
  visual_attempts.slice(-16).forEach(item => {
    const button = node("button", `vision-attempt status-${item.status || "unknown"}`);
    button.type = "button";
    button.dataset.attemptId = item.id;
    const latency = item.latency_ms ? ` · ${(Number(item.latency_ms) / 1000).toFixed(1)}s` : "";
    button.title = `${item.time || ""} · ${visualStatusLabel(item.status, item.error_code)}${latency}`;
    button.setAttribute("aria-label", button.title);
    button.addEventListener("click", () => openVisualAttempt(item.id));
    list.append(button);
  });
  if (!visual_attempts.length) list.append(node("span", "vision-attempt-empty", "当天暂无调用"));
}

function visualStatusLabel(status, errorCode = "") {
  if (status === "ok") return "成功";
  if (status === "pending") return "处理中";
  if (status === "failed") return `失败：${visualErrorLabel(errorCode)}`;
  if (status === "disabled") return "本地分析";
  if (status === "no_key") return "本地分析：缺少视觉密钥";
  if (status === "budget_blocked") return `本地分析：${visualErrorLabel(errorCode)}`;
  if (status === "circuit_open") return "本地分析：远程视觉熔断";
  return status || "未知";
}

function visualErrorLabel(code) {
  return {
    timeout: "超时", http_error: "HTTP 错误", network_error: "网络错误",
    invalid_http_json: "HTTP 响应无效", invalid_response: "响应结构无效",
    invalid_model_json: "模型 JSON 无效", interrupted: "服务中断", no_key: "缺少密钥",
    pricing_missing: "未配置模型价格", monthly_budget: "月度预算不足",
    circuit_open: "远程视觉熔断",
    unknown: "未知错误"
  }[code] || code || "未知错误";
}

async function openVisualAttempt(attemptId) {
  const list = $("#feed-list");
  $("#feed-title").textContent = "视觉调用详情";
  list.replaceChildren(node("div", "feed-empty", "加载中…"));
  openLayer($("#feed-modal"), $("[data-close-feed]"));
  try {
    const payload = await api(`/api/v2/visual-attempts/${encodeURIComponent(attemptId)}?date=${encodeURIComponent(state.date)}`);
    const item = payload.attempt;
    const card = node("article", "feed-item visual-attempt-detail");
    card.append(
      node("h3", "", `${item.time || "--:--"} · ${visualStatusLabel(item.status, item.error_code)}`),
      node("p", "", [item.app, item.title].filter(Boolean).join(" / ") || "无应用上下文"),
      node("small", "", `耗时 ${item.latency_ms ? `${(Number(item.latency_ms) / 1000).toFixed(1)}s` : "未知"} · HTTP ${item.http_status || "—"} · Request ID ${item.request_id || "—"}`)
    );
    if (item.raw_response) {
      const details = node("details", "raw-response");
      details.append(node("summary", "", "查看 Kimi 原始返回"));
      const raw = node("pre", ""); raw.textContent = prettyRawResponse(item.raw_response);
      details.append(raw); card.append(details);
    }
    list.replaceChildren(card);
  } catch (error) {
    list.replaceChildren(node("div", "feed-empty", error.message));
  }
}

function renderTimeMap(items) {
  const track = $("#time-map-track");
  track.replaceChildren();
  items.forEach(item => {
    const start = timeMinutes(item.start);
    const end = Math.max(start + 2, timeMinutes(item.end));
    const block = node("span", `time-block ${typeClass(item.activity_type)}`);
    block.style.left = `${start / 1440 * 100}%`;
    block.style.width = `${Math.max(.35, (end - start) / 1440 * 100)}%`;
    block.title = `${item.start}–${item.end} · ${labels[item.activity_type] || "其他"}`;
    track.append(block);
  });
  const now = new Date();
  const today = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}-${String(now.getDate()).padStart(2, "0")}`;
  if (state.date === today) {
    const marker = node("i", "time-now");
    marker.style.left = `${(now.getHours() * 60 + now.getMinutes()) / 1440 * 100}%`;
    track.append(marker);
  }
}

function timeMinutes(value) {
  const [hour, minute] = String(value || "0:0").split(":").map(Number);
  return (hour || 0) * 60 + (minute || 0);
}

function renderFilterCounts(stages) {
  const counts = {all: stages.length, programming: 0, writing: 0, research: 0, meeting: 0, design: 0, admin: 0, other: 0};
  stages.forEach(stage => { counts[filterGroup(stage.activity_type)] += 1; });
  $$(".filter-item").forEach(button => {
    const count = $("em", button);
    if (count) count.textContent = String(counts[button.dataset.filter] || 0);
  });
}

function visibleStages() {
  if (!state.day) return [];
  return state.day.stages.filter(stage => {
    if (state.activity !== "all" && filterGroup(stage.activity_type) !== state.activity) return false;
    if (state.keyOnly && !stage.is_key) return false;
    if (state.reviewOnly && !stage.needs_review) return false;
    return true;
  });
}

function renderStages() {
  const list = $("#stage-list");
  list.replaceChildren();
  const stages = visibleStages();
  $("#stage-empty").hidden = stages.length !== 0;
  if (!stages.length) renderEmptyHint();
  stages.forEach(stage => list.append(buildStage(stage)));
}

function renderEmptyHint() {
  const strong = $("#stage-empty strong");
  const para = $("#stage-empty p");
  const reset = $("#empty-reset");
  const hasFilters = state.activity !== "all" || state.keyOnly || state.reviewOnly;
  const status = (state.day && state.day.status) || {};
  const total = state.day && Array.isArray(state.day.stages) ? state.day.stages.length : 0;
  if (total === 0 && !hasFilters && status.state === "collecting") {
    const cadence = Number(status.visual && status.visual.interval_minutes) || 10;
    strong.textContent = "视觉采样进行中";
    para.textContent = `每 ${cadence} 分钟采集一帧，首个工作阶段将在采样积累后自动生成，无需手动操作。`;
    reset.hidden = true;
    return;
  }
  if (total === 0 && !hasFilters && status.state === "disabled") {
    strong.textContent = "视觉分析未开启";
    para.textContent = "当前仅展示窗口活动记录；开启截图与视觉分析后可生成融合工作阶段。";
    reset.hidden = true;
    return;
  }
  strong.textContent = "没有符合条件的工作阶段";
  para.textContent = "调整筛选条件，或查看原始记录。";
  reset.hidden = false;
}

async function checkForUpdates() {
  if (!state.day || state.refreshing) return;
  if (topLayer()) { state.pendingRefresh = true; return; }
  state.refreshing = true;
  try {
    const payload = await api(`/api/v2/day?date=${encodeURIComponent(state.date)}`);
    if (payload.content_version && payload.content_version !== state.day.content_version) {
      state.day = payload;
      renderDay(payload);
      showToast("数据已更新");
      if (!$("#raw-panel").hidden) loadRaw(true);
    }
  } catch (_error) {
    // 后台刷新静默失败，下一个周期自动重试
  } finally { state.refreshing = false; }
}

function buildStage(stage) {
  const row = node("article", `stage-row ${typeClass(stage.activity_type)}`);
  row.dataset.stageId = stage.id;
  const time = node("div", "stage-time", stage.start);
  time.append(node("small", "", "开始"), node("i"));
  const card = node("div", "stage-card");
  const top = node("div", "stage-top");
  const badges = node("div", "stage-labels");
  badges.append(node("span", "stage-badge", labels[stage.activity_type] || stage.category || "其他"));
  if (stage.confidence >= .8 && !stage.needs_review) { const badge = node("span", "confidence-badge", "高置信度"); badge.prepend(icon("check")); badges.append(badge); }
  if (stage.needs_review) { const badge = node("span", "review-badge", "待确认"); badge.prepend(icon("alert")); badges.append(badge); }
  if (stage.is_key) { const badge = node("span", "key-badge", "关键事件"); badge.prepend(icon("star")); badges.append(badge); }
  top.append(badges, node("time", "", `${stage.start}–${stage.end} · ${stageDurationLabel(stage)}`));
  card.append(
    top,
    node("h3", "", stage.task_label || "未命名工作阶段"),
    node("p", "", stage.summary || "暂无结构化摘要")
  );
  const observations = Array.isArray(stage.visual_observations) ? stage.visual_observations : [];
  if (observations.length) card.append(buildVisualAnalysis(observations));
  const meta = node("div", "stage-meta");
  const sources = stage.sources || {};
  meta.append(
    node("span", "", `${(stage.apps || []).slice(0, 3).join(" · ") || "未知应用"}`),
    node("span", "", `窗口 ${sources.window || 0}`),
    node("span", "", `视觉 ${sources.visual || 0}`),
    node("span", "", `证据 ${stage.evidence_count || 0}`)
  );
  const actions = node("div", "stage-actions");
  const evidence = node("button", "", "查看证据"); evidence.type = "button"; evidence.dataset.action = "detail";
  const correct = node("button", "", "纠正分类"); correct.type = "button"; correct.dataset.action = "correct";
  const key = node("button", "", stage.is_key ? "取消关键标记" : "标记关键"); key.type = "button"; key.dataset.action = "key";
  actions.append(evidence, correct, key);
  card.append(meta, actions);
  row.append(time, card);
  return row;
}

function buildVisualAnalysis(observations) {
  const section = node("section", "visual-analysis");
  const heading = node("div", "visual-analysis-heading");
  const headingTitle = node("strong"); headingTitle.append(icon("sparkle"), "Kimi 视觉分析");
  heading.append(headingTitle, node("span", "", `${observations.length} 次识别`));
  section.append(heading);
  observations.forEach((item, index) => {
    const row = node("div", "visual-observation");
    const marker = node("span", "visual-observation-marker", item.time || String(index + 1));
    const copy = node("div", "");
    copy.append(node("p", "", item.summary || item.activity || "模型未返回摘要"));
    const context = [item.task_label, item.project_hint].filter(Boolean).join(" · ");
    copy.append(node("small", "", [item.category || "其他", context, `置信度 ${Math.round((Number(item.confidence) || 0) * 100)}%`].filter(Boolean).join(" · ")));
    row.append(marker, copy);
    section.append(row);
  });
  return section;
}

function renderInsights(day) {
  const insights = day.insights || [];
  $("#insight-title").textContent = insights[0]?.title || "今日洞察待生成";
  $("#insight-body").textContent = insights[0]?.body || "当前洞察来自本地活动分析，完整摘要可按需生成。";
  const list = $("#insight-list"); list.replaceChildren();
  insights.slice(0, 3).forEach(item => list.append(node("li", "", item.suggestion || item.title)));
  if (!insights.length) list.append(node("li", "", `${day.counts.stages} 个阶段已完成融合`));
  const score = Math.max(0, Math.min(100, Number(day.overview.focus_score) || 0));
  $("#focus-score").textContent = String(score);
  $("#focus-ring").style.background = `conic-gradient(var(--brand) ${score}%, #e7eeeb ${score}%)`;
  $("#focus-ring span").textContent = score >= 80 ? "优秀" : score >= 60 ? "良好" : score >= 40 ? "一般" : "待提升";
  $("#focus-copy").textContent = score >= 80 ? "专注表现稳定" : score >= 60 ? "专注表现良好" : score >= 40 ? "专注有待加深" : "仍有优化空间";
  const effective = Number(day.overview.effective_seconds) || 0;
  const deep = Number(day.overview.deep_work_seconds) || 0;
  $("#focus-detail").textContent = `深度工作占有效时间 ${effective ? Math.round(deep / effective * 100) : 0}%`;
  const bars = $("#hour-bars"); bars.replaceChildren();
  const scoresByHour = new Map((day.hourly_scores || []).map(item => [Number(item.hour), Number(item.score) || 0]));
  for (let hour = 0; hour < 24; hour += 1) {
    const value = scoresByHour.get(hour);
    const bar = node("span", value === undefined ? "hour-bar empty" : "hour-bar");
    if (value === undefined) { bar.title = `${hour}:00 · 无数据`; } else { bar.style.setProperty("--score", String(value)); bar.title = `${hour}:00 · ${value}`; }
    bars.append(bar);
  }
  const inbox = day.action_center?.inbox?.open || 0;
  const messages = day.action_center?.messages?.unread || 0;
  $("#inbox-count").textContent = String(inbox); $("#message-count").textContent = String(messages); $("#action-count").textContent = String(inbox + messages);
  renderDistribution(day.activity_distribution || []);
}

function renderDistribution(items) {
  const bar = $("#distribution-bar"); const list = $("#distribution-list");
  bar.replaceChildren(); list.replaceChildren();
  let total = 0;
  items.forEach(item => {
    total += Number(item.hours) || 0;
    const segment = node("span", typeClass(item.activity_type)); segment.style.width = `${item.percent}%`; segment.title = `${item.label} ${item.percent}%`; bar.append(segment);
    const entry = node("li", typeClass(item.activity_type)); entry.append(node("i"), node("span", "", item.label), node("strong", "", `${item.percent}%`)); list.append(entry);
  });
  $("#distribution-total").textContent = `${total.toFixed(1)}h`;
}

async function openStage(stageId, thenCorrect = false) {
  try {
    const payload = await api(`/api/v2/stages/${encodeURIComponent(stageId)}?date=${encodeURIComponent(state.date)}`);
    state.selectedStage = payload.stage;
    renderDrawer(payload);
    openLayer($("#detail-drawer"), $("#close-drawer"));
    if (thenCorrect) openCorrection();
  } catch (error) { showToast(error.message, true); }
}

function renderDrawer(payload) {
  const stage = payload.stage;
  $("#drawer-category").textContent = labels[stage.activity_type] || stage.category || "其他";
  $("#drawer-category").className = `stage-badge ${typeClass(stage.activity_type)}`;
  $("#drawer-event-title").textContent = stage.task_label || "工作阶段";
  $("#drawer-description").textContent = stage.summary || "暂无摘要";
  $("#drawer-time").textContent = `${stage.start}–${stage.end} · ${stageDurationLabel(stage)}`;
  $("#mark-key").textContent = stage.is_key ? "取消关键事件" : "标记为关键事件";
  const visual = payload.evidence?.visual || [];
  const grid = $("#evidence-grid"); grid.replaceChildren();
  if (!visual.length) grid.append(evidenceCard("视觉识别", "当天没有可用视觉观察点。", "已使用窗口活动生成阶段"));
  visual.forEach((item, index) => grid.append(visualEvidenceCard(item, index)));
  const windows = $("#window-evidence"); windows.replaceChildren();
  (payload.evidence?.windows || []).forEach(item => {
    const row = node("div", "evidence-row"); const copy = node("span"); copy.append(node("strong", "", item.app), node("small", "", item.title)); row.append(node("time", "", item.time), copy, node("em", "", formatDuration(item.duration_sec))); windows.append(row);
  });
  if (!windows.children.length) windows.append(node("div", "feed-empty", "没有底层窗口记录"));
}

function evidenceCard(title, body, note) {
  const card = node("article", "evidence-card"); card.append(node("strong", "", title), node("p", "", body), node("small", "", note)); return card;
}

function visualEvidenceCard(item, index) {
  const card = node("article", "evidence-card visual-evidence-card");
  const heading = node("div", "evidence-card-heading");
  heading.append(
    node("strong", "", `Kimi 视觉分析 #${index + 1}`),
    node("span", "", `${item.time || "--:--"} · ${item.category || "其他"}`)
  );
  card.append(heading, node("p", "", item.summary || item.activity || "模型未返回摘要"));
  const context = [item.task_label, item.project_hint].filter(Boolean).join(" · ");
  if (context) card.append(node("small", "evidence-context", `任务/项目：${context}`));
  const tags = [...(item.visible_text || []), ...(item.ui_entities || [])];
  if (tags.length) {
    const tagList = node("div", "evidence-tags");
    tags.forEach(value => tagList.append(node("span", "", value)));
    card.append(tagList);
  }
  (item.concerns || []).forEach(value => card.append(node("p", "evidence-concern", `注意：${value}`)));
  const diagnostic = [
    item.app || "未知应用",
    `置信度 ${Math.round((Number(item.confidence) || 0) * 100)}%`,
    item.latency_ms ? `耗时 ${(Number(item.latency_ms) / 1000).toFixed(1)}s` : "",
    item.request_id ? `Request ID ${item.request_id}` : "",
    "原图未保存"
  ].filter(Boolean).join(" · ");
  card.append(node("small", "", diagnostic));
  if (item.raw_response) {
    const details = node("details", "raw-response");
    details.append(node("summary", "", "查看 Kimi 原始返回"));
    const raw = node("pre", "");
    raw.textContent = prettyRawResponse(item.raw_response);
    details.append(raw);
    card.append(details);
  } else {
    card.append(node("small", "raw-response-missing", "历史记录仅保留结构化摘要，无法还原原始返回。"));
  }
  return card;
}

function prettyRawResponse(raw) {
  try { return JSON.stringify(JSON.parse(String(raw)), null, 2); }
  catch (_error) { return String(raw); }
}

function openCorrection() {
  const stage = state.selectedStage;
  if (!stage) return;
  $("#current-category").textContent = labels[stage.activity_type] || stage.category || "其他";
  const current = $(`input[name="corrected_type"][value="${stage.activity_type}"]`);
  if (current) current.checked = true; else $("input[name=corrected_type]").checked = true;
  $("input[name=scope][value=event]").checked = true;
  openLayer($("#correction-modal"), $("input[name=corrected_type]:checked"));
}

async function saveCorrection() {
  const stage = state.selectedStage;
  if (!stage) return;
  const corrected = $("input[name=corrected_type]:checked")?.value;
  const scope = $("input[name=scope]:checked")?.value;
  const button = $("#save-correction"); button.disabled = true;
  try {
    const payload = await api(`/api/v2/stages/${encodeURIComponent(stage.id)}/corrections`, {method: "POST", body: {date: state.date, corrected_type: corrected, scope, version: stage.version}});
    state.undoAction = payload.action.id;
    closeLayer($("#correction-modal"), false);
    closeLayer($("#detail-drawer"), false);
    showToast(scope === "similar" ? "更正已保存，相似记录已加入待确认" : "分类更正已保存", false, true);
    await loadDay();
  } catch (error) {
    showToast(error.status === 409 ? "阶段已更新，请刷新后重试" : error.message, true);
    if (error.status === 409) await loadDay();
  } finally { button.disabled = false; }
}

async function toggleKey(stage) {
  try {
    await api(`/api/v2/stages/${encodeURIComponent(stage.id)}/key`, {method: "POST", body: {date: state.date, is_key: !stage.is_key, version: stage.version}});
    showToast(stage.is_key ? "已取消关键标记" : "已标记为关键事件");
    closeLayer($("#detail-drawer"), false);
    await loadDay();
  } catch (error) { showToast(error.message, true); }
}

async function undoCorrection() {
  if (!state.undoAction) return;
  try {
    await api(`/api/v2/corrections/${state.undoAction}/undo`, {method: "POST", body: {}});
    state.undoAction = null;
    showToast("更正已撤销");
    await loadDay();
  } catch (error) { showToast(error.message, true); }
}

async function loadRaw(reset = false) {
  if (state.rawLoading) return;
  if (reset) { state.rawCursor = ""; $("#raw-table").replaceChildren(); }
  state.rawLoading = true; $("#load-more").disabled = true;
  try {
    const query = new URLSearchParams({date: state.date, limit: "50", cursor: state.rawCursor || "", q: state.rawQuery});
    const payload = await api(`/api/v2/raw-events?${query}`);
    payload.items.forEach(item => $("#raw-table").append(buildRawRow(item)));
    state.rawCursor = payload.next_cursor;
    $("#load-more").hidden = !payload.next_cursor;
    if (!$("#raw-table").children.length) $("#raw-table").append(node("div", "feed-empty", "没有匹配的原始记录"));
  } catch (error) { showToast(error.message, true); }
  finally { state.rawLoading = false; $("#load-more").disabled = false; }
}

function buildRawRow(item) {
  const row = node("div", "raw-row"); row.setAttribute("role", "row");
  const copy = node("span"); copy.append(node("strong", "", item.app), node("small", "", item.title || "无标题"));
  row.append(node("time", "", item.start), copy, node("span", `raw-activity ${typeClass(item.activity_type)}`, item.activity_label), node("span", "", formatDuration(item.duration_sec)));
  if (item.stage_id) {
    const jump = node("button", "raw-jump", "定位阶段");
    jump.type = "button";
    jump.dataset.stageId = item.stage_id;
    jump.title = "在视觉回顾中查看所属工作阶段";
    row.append(jump);
  }
  return row;
}

function switchView(name) {
  const visual = name === "visual";
  $("#visual-panel").hidden = !visual; $("#raw-panel").hidden = visual;
  $("#visual-tab").classList.toggle("active", visual); $("#raw-tab").classList.toggle("active", !visual);
  $("#visual-tab").setAttribute("aria-selected", String(visual)); $("#raw-tab").setAttribute("aria-selected", String(!visual));
  if (!visual && !$("#raw-table").children.length) loadRaw(true);
}

async function openFeed(kind) {
  const isInbox = kind === "inbox";
  $("#feed-title").textContent = isInbox ? "待处理行动项" : "消息与日报";
  const list = $("#feed-list"); list.replaceChildren(node("div", "feed-empty", "加载中…"));
  openLayer($("#feed-modal"), $("[data-close-feed]"));
  try {
    const payload = await api(isInbox ? "/api/inbox" : "/api/messages");
    list.replaceChildren();
    (payload.items || []).forEach(item => list.append(buildFeedItem(item, kind)));
    if (!list.children.length) list.append(node("div", "feed-empty", isInbox ? "没有待处理行动项" : "没有新消息"));
  } catch (error) { list.replaceChildren(node("div", "feed-empty", error.message)); }
}

function buildFeedItem(item, kind) {
  const card = node("article", "feed-item");
  card.dataset.itemId = item.id;
  card.append(node("h3", "", kind === "inbox" ? item.signal_type : item.title), node("p", "", kind === "inbox" ? item.reason || item.evidence : item.body), node("small", "", item.local_timestamp || item.timestamp || ""));
  const actions = node("div", "feed-actions");
  if (kind === "inbox") {
    const accept = node("button", "", "标记已处理"); accept.dataset.feedAction = "accept"; accept.type = "button";
    const dismiss = node("button", "", "忽略"); dismiss.dataset.feedAction = "dismiss"; dismiss.type = "button";
    actions.append(accept, dismiss);
  } else if (item.status === "unread") {
    const read = node("button", "", "标记已读"); read.dataset.feedAction = "read"; read.type = "button"; actions.append(read);
  }
  if (actions.children.length) card.append(actions);
  return card;
}

async function handleFeedAction(button) {
  const card = button.closest(".feed-item"); const id = Number(card.dataset.itemId);
  try {
    if (button.dataset.feedAction === "read") await api("/api/messages/read", {method: "POST", body: {ids: [id]}});
    else await api("/api/inbox/respond", {method: "POST", body: {id, action: button.dataset.feedAction}});
    card.remove(); showToast("行动中心已更新"); await loadDay();
  } catch (error) { showToast(error.message, true); }
}

function openLayer(element, focusTarget) {
  state.lastFocus.set(element, document.activeElement);
  element.classList.add("open"); element.setAttribute("aria-hidden", "false");
  $("#overlay").hidden = false; document.body.classList.add("modal-open");
  window.setTimeout(() => focusTarget?.focus(), 20);
}

function closeLayer(element, restore = true) {
  element.classList.remove("open"); element.setAttribute("aria-hidden", "true");
  if (!$(".detail-drawer.open, .modal.open")) { $("#overlay").hidden = true; document.body.classList.remove("modal-open"); }
  if (restore) state.lastFocus.get(element)?.focus();
  if (!topLayer() && state.pendingRefresh) { state.pendingRefresh = false; checkForUpdates(); }
}

function topLayer() { return $("#correction-modal.open") || $("#feed-modal.open") || $("#detail-drawer.open") || $("#filter-rail.open"); }

function trapFocus(event) {
  const layer = topLayer(); if (!layer || event.key !== "Tab") return;
  const focusable = $$('button:not([disabled]), input:not([disabled]), a[href]', layer).filter(item => item.offsetParent !== null);
  if (!focusable.length) return;
  const first = focusable[0]; const last = focusable[focusable.length - 1];
  if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
  else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
}

function showToast(message, error = false, undo = false) {
  const toast = $("#toast"); $("#toast-message").textContent = message;
  toast.style.background = error ? "#6d2c27" : "#19382f";
  $("#toast-action").hidden = !undo; toast.classList.add("show");
  window.clearTimeout(state.toastTimer); state.toastTimer = window.setTimeout(() => toast.classList.remove("show"), undo ? 8000 : 3500);
}

function today() { return new Date().toLocaleDateString("en-CA"); }
function shiftDate(days) { const value = new Date(`${state.date}T12:00:00`); value.setDate(value.getDate() + days); state.date = value.toLocaleDateString("en-CA"); resetDay(); }
function resetDay() { state.rawCursor = null; $("#raw-table").replaceChildren(); loadDay(); }
function resetFilters() { state.activity = "all"; state.keyOnly = false; state.reviewOnly = false; $("#key-only").checked = false; $("#review-only").checked = false; $$(".filter-item").forEach(item => item.classList.toggle("active", item.dataset.filter === "all")); renderStages(); }

$("#stage-list").addEventListener("click", event => {
  const button = event.target.closest("button[data-action]"); if (!button) return;
  const id = button.closest(".stage-row").dataset.stageId;
  const stage = state.day?.stages.find(item => item.id === id);
  if (button.dataset.action === "key" && stage) toggleKey(stage); else openStage(id, button.dataset.action === "correct");
});
$$(".filter-item").forEach(button => button.addEventListener("click", () => { state.activity = button.dataset.filter; $$(".filter-item").forEach(item => item.classList.toggle("active", item === button)); renderStages(); }));
$("#key-only").addEventListener("change", event => { state.keyOnly = event.target.checked; renderStages(); });
$("#review-only").addEventListener("change", event => { state.reviewOnly = event.target.checked; renderStages(); });
$("#reset-filters").addEventListener("click", resetFilters); $("#empty-reset").addEventListener("click", resetFilters);
$("#visual-tab").addEventListener("click", () => switchView("visual")); $("#raw-tab").addEventListener("click", () => switchView("raw"));
$("#load-more").addEventListener("click", () => loadRaw(false));
$("#raw-table").addEventListener("click", event => {
  const button = event.target.closest("button[data-stage-id]");
  if (!button) return;
  switchView("visual");
  openStage(button.dataset.stageId, false);
  $(`.stage-row[data-stage-id="${CSS.escape(button.dataset.stageId)}"]`)?.scrollIntoView({behavior: "smooth", block: "center"});
});
window.setInterval(() => { if (!document.hidden) checkForUpdates(); }, 60000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) checkForUpdates(); });
let searchTimer; $("#raw-search").addEventListener("input", event => { window.clearTimeout(searchTimer); searchTimer = window.setTimeout(() => { state.rawQuery = event.target.value; loadRaw(true); }, 250); });
$("#previous-day").addEventListener("click", () => shiftDate(-1)); $("#next-day").addEventListener("click", () => shiftDate(1));
$("#date-button").addEventListener("click", () => { try { $("#date-picker").showPicker(); } catch (_error) { $("#date-picker").click(); } });
$("#date-picker").addEventListener("change", event => { if (event.target.value) { state.date = event.target.value; resetDay(); } });
$("#close-drawer").addEventListener("click", () => closeLayer($("#detail-drawer"))); $("#drawer-correct").addEventListener("click", openCorrection);
$("#mark-key").addEventListener("click", () => state.selectedStage && toggleKey(state.selectedStage));
$$("[data-close-modal]").forEach(button => button.addEventListener("click", () => closeLayer($("#correction-modal"))));
$$("[data-close-feed]").forEach(button => button.addEventListener("click", () => closeLayer($("#feed-modal"))));
$("#save-correction").addEventListener("click", saveCorrection); $("#toast-action").addEventListener("click", undoCorrection);
$("#privacy-status").addEventListener("click", () => reviewScreenshotPrivacy(false)); $("#privacy-details").addEventListener("click", () => reviewScreenshotPrivacy(false));
$("#show-inbox").addEventListener("click", () => openFeed("inbox")); $("#show-messages").addEventListener("click", () => openFeed("messages"));
$("#feed-list").addEventListener("click", event => { const button = event.target.closest("button[data-feed-action]"); if (button) handleFeedAction(button); });
$("#generate-summary").addEventListener("click", async event => { const button = event.currentTarget; button.disabled = true; try { const payload = await api(`/api/v2/day/${encodeURIComponent(state.date)}/summary`, {method: "POST", body: {}}); $("#insight-title").textContent = "完整日报摘要"; $("#insight-body").textContent = payload.summary; showToast("日报摘要已生成"); } catch (error) { showToast(error.message, true); } finally { button.disabled = false; } });
$("#mobile-menu").addEventListener("click", () => openLayer($("#filter-rail"), $(".filter-item", $("#filter-rail")))); $("#filter-button").addEventListener("click", () => openLayer($("#filter-rail"), $(".filter-item", $("#filter-rail"))));
$("#overlay").addEventListener("click", () => { const layer = topLayer(); if (layer) closeLayer(layer); });
$$("[data-mobile-target]").forEach(button => button.addEventListener("click", () => { document.getElementById(button.dataset.mobileTarget)?.scrollIntoView({behavior: "smooth"}); $$(".mobile-bottom-nav button").forEach(item => item.classList.toggle("active", item === button)); }));
$("#mobile-more").addEventListener("click", () => openFeed("inbox"));
document.addEventListener("keydown", event => { trapFocus(event); if (event.key === "Escape") { const layer = topLayer(); if (layer) closeLayer(layer); } });
$(".segmented").addEventListener("keydown", event => { if (!["ArrowLeft", "ArrowRight"].includes(event.key)) return; event.preventDefault(); const visual = document.activeElement === $("#raw-tab"); const next = event.key === "ArrowRight" ? !visual : visual; const target = next ? $("#raw-tab") : $("#visual-tab"); target.focus(); target.click(); });

loadDay();
reviewScreenshotPrivacy(true);
