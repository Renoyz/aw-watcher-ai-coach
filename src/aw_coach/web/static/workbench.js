"use strict";
const $ = (s) => document.querySelector(s);
const esc = (s) =>
  String(s ?? "").replace(
    /[&<>"']/g,
    (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        c
      ],
  );
const paths = {
  external:
    "M14 3h7v7M21 3 10 14M10 5H5a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-5",
  link: "M10 13a5 5 0 0 0 7 0l3-3a5 5 0 0 0-7-7l-2 2M14 11a5 5 0 0 0-7 0l-3 3a5 5 0 0 0 7 7l2-2",
  logo: "M2 7 12 2l10 5-10 5z M2 12l10 5 10-5 M2 17l10 5 10-5",
  grid: "M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z",
  folder: "M3 6a2 2 0 012-2h5l2 3h7a2 2 0 012 2v9a2 2 0 01-2 2H5a2 2 0 01-2-2z",
  clock: "M21.5 12a9.5 9.5 0 11-19 0 9.5 9.5 0 0119 0 M12 6v6l4 2",
  bug: "M6 10a6 6 0 0112 0v5a6 6 0 01-12 0z M7 9h10 M12 10v10 M9 5 6 2 M15 5l3-3 M6 11 2 8 M18 11l4-3 M6 15H2 M18 15h4 M7 18l-4 3 M17 18l4 3",
  box: "M3 6.5 12 2l9 4.5v11L12 22l-9-4.5z M3 6.5l9 5 9-5 M12 11.5V22 M7.5 4.25l9 4.75",
  nodes: "M9 3h6v5H9z M2 16h6v5H2z M16 16h6v5h-6z M12 8v4 M5 16v-4h14v4",
  code: "m7 6-5 6 5 6 M17 6l5 6-5 6 M14 3l-4 18",
  git: "M3 12h5m8 0h5M16 12a4 4 0 11-8 0 4 4 0 018 0",
  feather: "M3 4c8 1 12 7 13 13L3 11z M3 14l11 5-6 2z M16 11l5-7-1 11-2 2z",
  shield: "M12 2 3.5 5v6Q4 18 12 22q8-4 8.5-11V5z M8 12l3 3 5-6",
  left: "m15 6-6 6 6 6",
  right: "m9 6 6 6-6 6",
  down: "m6 9 6 6 6-6",
  calendar:
    "M5 5h14a2 2 0 012 2v12a2 2 0 01-2 2H5a2 2 0 01-2-2V7a2 2 0 012-2 M3 10h18 M8 3v4m8-4v4",
  search: "M17.5 10.5a7 7 0 11-14 0 7 7 0 0114 0 M16 16l5 5",
  reload: "M20 10a8 8 0 10-.6 6 M20 4v6h-6",
  menu: "M3 5h18M3 12h18M3 19h18",
  evidence:
    "M14 3H6a2 2 0 00-2 2v14a2 2 0 002 2h12a2 2 0 002-2V9zM14 3v6h6 M8 12h7 M8 16h5",
  expand: "M4 9V4h5 M15 4h5v5 M4 15v5h5 M20 15v5h-5",
  close: "m6 6 12 12 M6 18 18 6",
  download: "M12 3v12 M7 10l5 5 5-5 M4 15v4a2 2 0 002 2h12a2 2 0 002-2v-4",
  gauge:
    "M4 18a10 10 0 1116 0H4z M12 13l5-5 M6 12h1m5-6v1 M11 14a1 1 0 102 0 1 1 0 10-2 0",
  cpu: "M5 5h14v14H5z M9 9h6v6H9z M9 2v3m6-3v3M9 19v3m6-3v3M2 9h3m-3 6h3 M19 9h3m-3 6h3",
  spark: "M10 4q1 8 8 9-7 1-8 9-1-8-8-9 7-1 8-9z M19 2v6m-3-3h6",
  arrow: "M4 12h16m-6-6 6 6-6 6",
  branch:
    "M5 3v12 M8 18a3 3 0 11-6 0 3 3 0 016 0 M21 6a3 3 0 11-6 0 3 3 0 016 0 M18 9q0 9-10 9",
  terminal: "M3 5h18v14H3z M7 9l3 3-3 3m6 0h4",
  hash: "M10 3 6 21M18 3l-4 18M4 9h17M3 15h17",
  list: "M9 6h12M9 12h12M9 18h12M3 6h1m-1 6h1m-1 6h1",
  info: "M21 12a9 9 0 11-18 0 9 9 0 0118 0 M12 11v5m0-9v.3",
};
const icon = (k) =>
  `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="${paths[k] || paths.folder}"/></svg>`;
document
  .querySelectorAll("[data-icon]")
  .forEach((el) => (el.innerHTML = icon(el.dataset.icon)));
const pages = {
  home: ["grid", "工作台"],
  topics: ["logo", "研发专题"],
  time: ["clock", "工作时间线"],
  bugs: ["bug", "需求与 Bug"],
  delivery: ["box", "交付追踪"],
  links: ["nodes", "智能归属"],
};
const labels = {
  task: "本地任务",
  git: "Git 提交",
  topic: "研发专题",
  gnxq: "需求",
  issue: "Bug",
  version: "版本",
  segment: "工作片段",
  app: "应用活动",
  away: "离开",
  codex: "Codex",
  create: "创建通知",
  comment: "评论",
  transition: "通知流转",
  project_status: "项目流转",
  reference: "工作项引用",
  reply: "回复",
  notice: "通知",
  node: "节点变更",
  change: "信息变更",
  transfer: "转单",
  "git-candidate": "候选提交",
  junit: "验证记录",
  next: "下一步",
  decision: "人工决策",
  done: "已完成",
  confirmed: "已人工确认",
  created_mine: "创建时负责",
  participated: "参与",
  unconfirmed: "待确认",
  direct: "直接相关",
  indirect: "间接相关",
  unrelated: "无关",
  insufficient: "证据不足",
  unit: "单元测试",
  mock: "Mock 验证",
  build: "编译",
  device: "设备接口",
  motion: "实际运动",
  unknown: "未知",
  passed: "通过",
  failed: "未通过",
  stale: "旧版本",
  open: "进行中",
  blocked: "验证受阻",
  needs_validation: "待复验",
};
const word = (key) => esc(Object.hasOwn(labels, key) ? labels[key] : key);
const stamp = (s) =>
  s ? esc(s.slice(5, 16).replace("-", "/").replace("T", " ")) : "暂无记录";
const pill = (s, color = "") => `<span class="pill ${color}">${esc(s)}</span>`;
const statusColors = new Map([
  ["待验证", "green"],
  ["开放", "red"],
  ["已确认", "blue"],
  ["处理中", "orange"],
  ["软件发布确认", "orange"],
]);
const workItemStatus = (status) => pill(status || "状态未知", statusColors.get(status));
const isPublished = (item) => item.status?.trim() === "已发布";
const empty = (s = "当前条件下没有记录") => `<p class="empty">${esc(s)}</p>`;
const byTime = (a, b) => b.updated.localeCompare(a.updated);
const tone = (t) =>
  t === "issue"
    ? "red"
    : t === "gnxq"
      ? "purple"
      : t === "git"
        ? "orange"
        : "blue";
const tags = (t) =>
  ({
    segment: "spark",
    task: "terminal",
    topic: "logo",
    git: "git",
    issue: "bug",
    gnxq: "evidence",
    version: "box",
  })[t];
let data,
  all = [],
  lookup,
  page = "home",
  filter = "",
  priority = "",
  selected = "",
  tab = "events",
  limit = 40,
  generation = 0,
  previousFocus;
const narrow = matchMedia("(max-width:1080px)");
const main = $("#main"),
  detail = $("#detail"),
  search = $("#search");
const current = () => lookup?.get(selected);
const sameDay = (x) => x.created?.slice(0, 10) === data.day;
const fresh = () =>
  data.sources.length > 0 &&
  data.sources.every(
    (x) => !x.error && x.synced_through?.slice(0, 10) >= data.day,
  );
const pending = () => data.pending.map((k) => lookup.get(k)).filter(Boolean);
const findTopic = (x) => data.topics.filter((t) => t.members.includes(x.id));
const related = (x) => x.tasks?.length || findTopic(x).length;
function nav() {
  $("#page").textContent = search.value ? "搜索结果" : pages[page][1];
  $("#nav").innerHTML = Object.entries(pages)
    .map(
      ([key, [i, label]]) =>
        `<button data-page="${key}" class="${key === page && !search.value ? "active" : ""}">${icon(i)}${label}${key === "bugs" ? `<b>${data.pending.length}</b>` : ""}</button>`,
    )
    .join("");
  workSources();
}
function heading(title, count, dest, action = "查看全部") {
  return `<div class="heading"><h2>${title}</h2>${count == null ? "" : `<b>${count}</b>`}${dest ? `<button data-page="${dest}">${action}${icon("right")}</button>` : ""}</div>`;
}
function taskIcon(t) {
  const text = t.title + t.progress;
  if (/下载|导出/.test(text)) return ["download", "blue"];
  if (/GC |内存增长/.test(text)) return ["cpu", "green"];
  if (/性能|解析/.test(text)) return ["gauge", "purple"];
  return ["terminal", "blue"];
}
function sourceLink(t, compact = false) {
  if (!t.source_url?.startsWith("https://project.feishu.cn/")) return "";
  const label = `在飞书项目打开${labels[t.type]} #${t.number}（新标签页）`;
  return `<a href="${esc(t.source_url)}" target="_blank" rel="noopener noreferrer" class="source-link" title="${esc(label)}" aria-label="${esc(label)}">${compact ? "" : "打开飞书项目"}${icon("external")}</a>`;
}
function row(t, compact = false) {
  let [glyph, color] =
    t.type === "task" ? taskIcon(t) : [tags(t.type), tone(t.type)];
  const isTopic = t.type === "topic",
    isBug = t.type === "issue";
  let title = esc(t.title || labels[t.type]);
  let start = `<span class="tile ${color}">${icon(glyph)}</span>`;
  let meta = stamp(t.updated);
  let desc = esc(t.progress || "");
  if (isTopic) {
    color =
      t.kind === "排障" ? "orange" : t.kind === "需求开发" ? "blue" : "purple";
    start = `<span class="point ${color}"></span>`;
    meta = pill(t.kind, color);
    desc = esc(t.module) + "<em>·</em>" + t.members.length + " 条关联记录";
  } else if (isBug) {
    start = pill(t.priority || "—", t.priority === "P1" ? "red" : "orange");
    desc = `#${esc(t.number)}<em>·</em>${word(t.role)}<em>·</em>${workItemStatus(t.status)}`;
  } else if (t.type === "git") {
    desc =
      esc(t.sha.slice(0, 10)) +
      " · " +
      (t.role === "self" ? "本人提交" : "其他或未知");
  } else if (t.type === "task" && t.next) {
    desc = `<span class="step">下一步</span>${esc(t.next)}`;
  } else if (t.number) desc = `${word(t.type)} · #${esc(t.number)}<em>·</em>${workItemStatus(t.status)}`;
  const button = `<button class="row ${compact ? "compact" : ""} ${selected === t.id ? "picked" : ""}" data-id="${esc(t.id)}">${start}<span class="copy"><strong title="${title}">${title}</strong>${desc ? `<small>${desc}</small>` : ""}</span><time>${meta}</time>${icon("right")}</button>`;
  const link = sourceLink(t, true);
  return link ? `<div class="source-row">${button}${link}</div>` : button;
}
const panel = (arr, compact = false) =>
  `<div class="panel">${arr.map((x) => row(x, compact)).join("") || empty()}</div>`;
function workRow(t) {
  const hint = t.next || t.progress || t.reason;
  const detail = t.status === "history" ? t.stage : t.reason;
  return `<button data-id="${esc(t.id)}" class="row recoveryRow ${t.id === selected ? "picked" : ""}">
 <span class="copy"><span class="worktags">${pill(t.direction, "green")}${pill(detail, t.status === "interrupted" || t.status === "blocked" ? "orange" : "")}<time>${stamp(t.updated)}</time></span>
 <strong>${esc(t.title)}</strong><small>${t.next ? "下一步　" : ""}${esc(hint)}</small></span>
 ${t.periods.length > 1 ? `<small>${t.periods.length} 个时段</small>` : ""}${icon("right")}</button>`;
}
function recoveryHome() {
  const r = data.recovery,
    d = r.daily;
  const section = (key, title, link = "") => {
    const rows = r[key].map((k) => lookup.get(k)).filter(Boolean);
    if (!rows.length && !link) return "";
    return `<section>${heading(title, rows.length, link, "全部任务")}<div class="panel">${rows.map(workRow).join("") || empty("近七天暂无可继续的工作")}</div></section>`;
  };
  return (
    `<section class="dailySummary"><div class="heading"><h2>${data.day === data.today ? "今日" : "当日"}工作摘要</h2><button data-work-view>任务归组${icon("right")}</button></div>
 <p><strong>${d.periods}</strong> 个工作时段　<span>·</span>　<strong>${d.tasks}</strong> 项工作　<span>·</span>　<strong>${Object.keys(d.directions).length}</strong> 个方向</p>
 <div class="dailyHighlights">${esc((d.highlights || []).join("　·　"))}</div>
 <div class="worktags">${Object.entries(d.directions)
   .slice(0, 4)
   .map(([k, n]) => pill(k + " · " + n))
   .join("")}</div></section>` +
    section("resume", "继续上次工作", "tasks") +
    section("blocked", "受阻") +
    section("needs_validation", "待验证")
  );
}
function dayGroups(rows) {
  const ids = new Set(rows.map((s) => s.work_id));
  const groups = new Map();
  for (const g of data.timeline.ai.groups || []) {
    if (!ids.has(g.id)) continue;
    if (!groups.has(g.direction)) groups.set(g.direction, []);
    groups.get(g.direction).push(g);
  }
  return (
    [...groups]
      .map(
        ([label, items]) =>
          `<section class="direction">${heading(esc(label), items.length)}<div class="panel">${items.map(workRow).join("")}</div></section>`,
      )
      .join("") || empty("当前条件下没有任务归组")
  );
}
function summaryFields(t) {
  return [
    ["工作目标", t.title],
    ["最近进展", t.progress || "暂无摘要"],
    ["证据类型", t.stage],
    ["恢复依据", t.reason],
    ["已有决策", t.decisions.join("；") || "暂无人工决策"],
    ["正式版本", t.versions.join("、") || "暂无关联版本"],
    [
      "验证结果",
      t.checks
        .map((x) => x.scope + " · " + (labels[x.result] || x.result))
        .join("、") || "暂无正式结果",
    ],
    ["验证缺口", t.gaps.join("；") || "暂无关联验证"],
    ["下一步", t.next || "暂无明确下一步"],
  ];
}
async function copySummary(button) {
  const t = current();
  const text = [
    data.project +
      " · " +
      t.direction +
      " · " +
      t.updated.slice(0, 16).replace("T", " "),
    ...summaryFields(t).map(([key, v]) => key + "　" + v),
    "证据时段",
    ...t.periods.map(
      (p) => p.start.slice(0, 16).replace("T", " ") + "　" + p.title,
    ),
  ].join("\n");
  try {
    await navigator.clipboard.writeText(text);
    button.textContent = "摘要已复制";
    setTimeout(() => (button.textContent = "复制恢复摘要"), 1800);
  } catch {
    const field = document.createElement("textarea");
    field.setAttribute("aria-label", "手动复制恢复摘要");
    field.value = text;
    field.readOnly = true;
    field.rows = 6;
    button.replaceWith(field);
    field.select();
  }
}
function workDetail(t) {
  const links = t.periods
    .map((x) => {
      const hash = new URLSearchParams({
        project: data.project,
        date: x.updated.slice(0, 10),
        id: x.id,
        ref: x.ref,
        mode: "ai",
        tab: "events",
      });
      return `<a class="aiRelated" href="#${esc(hash.toString())}"><time>${esc(x.updated.slice(0, 10))}　${timeCaption(x.start, x.updated)}</time><strong>${esc(x.title)}</strong><span>${esc(x.stage)} · ${esc(
        Object.keys(x.counts)
          .map((k) => sourcesCN[k])
          .join(" / "),
      )}</span></a>`;
    })
    .join("");
  return `<div class="detail-body"><div class="intro"><h2>${esc(t.title)}</h2>
 <div class="badges">${pill(t.direction, "green")}${pill(t.stage)}${stamp(t.updated)}</div>
 <p>${esc(t.progress)}</p><div class="record-links">${threadControls(t)}<button id="copy-summary">复制恢复摘要</button><button id="copy-link">${icon("link")}复制详情链接</button></div><p id="launch-note" role="status"></p></div>
 <div class="suggest"><h3>${icon("arrow")}${esc(t.reason)}</h3><p>${esc(t.next || "暂无明确下一步")}</p></div>
 ${summaryFields(t)
   .slice(4, 8)
   .map(([k, v]) => line(k, v))
   .join("")}
 <h3 class="traceTitle">近 7 天 · ${t.periods.length} 个时段</h3>${links}
 <small class="caption">归组仅供回顾，正式版本和验证沿用本地任务记录。</small></div>`;
}

function continuityPanel() {
  const names = {
    started: "新增", continued: "继续", blocked: "受阻", unblocked: "解除阻塞",
    needs_validation: "待验证", done: "完成", resumed: "继续处理",
    version_changed: "版本变化", verification: "验证变化", status: "状态更新",
    retest: "复测", fix_version: "修复版本", links: "关联变化",
  };
  const rows = (data.changes || []).filter(c => lookup.has(c.id));
  const items = rows.map(c => {
    const desc = v => Array.isArray(v) ? v.length + " 项" : v || "未知";
    const result = (c.scope ? c.scope + " · " : "") + desc(c.before) + " → " + desc(c.after);
    return '<button class="row" data-id="' + esc(c.id) + '"><strong>' + esc(names[c.kind] || c.kind) +
      '</strong><span class="copy">' + esc(c.title || c.id) + '<small>' + esc(result) + '</small></span></button>';
  });
  return '<section class="continuity">' + heading("较前一日变化", rows.length) +
    (data.changes_partial ? '<p class="warn">部分工作项证据不可用</p>' : "") +
    '<div class="panel">' + (items.slice(0, 4).join("") || empty("没有可核实的变化")) +
    (items.length > 4 ? "<details><summary>其余 " + (items.length - 4) + " 条</summary>" +
      items.slice(4).join("") + "</details>" : "") +
    '<div class="trendControls"><strong>验证与重开</strong><button data-period-days="7">近 7 天</button>' +
    '<button data-period-days="30">近 30 天</button></div><div id="period-summary" aria-live="polite"></div></div></section>';
}

let trendSequence = 0;
async function showPeriods(days) {
  const output = $("#period-summary"), seq = ++trendSequence, day = data.day;
  output.textContent = "正在读取本地证据…";
  try {
    const params = new URLSearchParams({ date: day, days });
    const response = await fetch("/api/trends?" + params, { cache: "no-store" });
    if (!response.ok) throw new Error();
    const info = await response.json();
    if (seq !== trendSequence || data.day !== day || !output.isConnected) return;
    output.replaceChildren();
    const line = text => {
      const p = document.createElement("p");
      p.textContent = text;
      output.append(p);
    };
    if (info.work_items_partial) line("工作项同步不完整，仅统计可见记录。");
    for (const period of [info.current, info.previous]) {
      line(period.start + " 至 " + period.end + " · 有样本 " + period.sample_days + "/" + days + " 天");
      const blocked = period.blocked_seconds == null ? "未知" :
        (period.blocked_seconds / 3600).toFixed(1) + " 小时";
      line("验证回退 " + (period.regressions ?? "未知") + " · 明确重开 " + (period.reopens ?? "未知") +
        " · 各任务累计受阻 " + blocked);
      for (const row of period.daily) {
        if (!row.events.length) continue;
        const button = document.createElement("button");
        button.textContent = row.date + " · " + row.events.map(e =>
          e.kind === "reopen" ? "重开" : e.scope + " 回退").join("、");
        button.dataset.jumpDay = row.date;
        output.append(button);
      }
    }
  } catch (error) {
    if (seq === trendSequence) output.textContent = "趋势暂不可用，请检查日期与本机授权。";
  }
}

function home() {
  const resume = data.resume.map((k) => lookup.get(k)).filter(Boolean),
    bugs = pending();
  const today = bugs.filter(sameDay).length;
  return (
    (data.recovery?.daily
      ? recoveryHome()
      : `<section>${heading("继续上次工作", null, "tasks", "全部任务")}${panel(resume)}</section>`) +
    continuityPanel() +
    `
 <section>${heading("研发专题", data.topics.length, "topics")}${panel(data.topics.slice(0, 3), true)}</section>
 <section>${heading("待确认 Bug", bugs.length, "bugs")}<div class="bugsub">近 7 天<span>·</span>${fresh() ? `当日新增 ${today} 项` : "当日通知同步不全"}<span>·</span>此前待确认 ${bugs.length - today} 项</div>${panel(bugs.slice(0, 5), true)}</section>`
  );
}
function tabs(options) {
  return `<div class="filters">${options.map(([k, l]) => `<button data-filter="${k}" class="${filter === k ? "active" : ""}">${esc(l)}</button>`).join("")}</div>`;
}
function list(arr, fmt = row) {
  return `<div class="panel">${
    arr
      .slice(0, limit)
      .map((x) => fmt(x))
      .join("") || empty()
  }</div>${arr.length > limit ? `<button class="more" id="more">加载更多 · 剩余 ${arr.length - limit}</button>` : ""}`;
}
function pairRow(p) {
  const a = lookup.get(p.anchor),
    b = lookup.get(p.target);
  return `<article class="pair">${pill(labels[p.relation], p.relation === "direct" ? "green" : "")} ${p.human ? "人工标注" : p.rejected ? "人工排除" : "AI 判断"}<p>${esc(p.reason)} ${esc(p.conflict)}</p>${[
    a,
    b,
  ]
    .filter(Boolean)
    .map((r) => row(r, true))
    .join("")}</article>`;
}
pages.tasks = ["terminal", "本地任务"];
let taskMode = false,
  rawMode = false,
  aiMode = true,
  category = "",
  period = -1;
const sourcesCN = {
  codex: "Codex",
  git: "Git",
  lark: "飞书",
  manual: "决策与验证",
  app: "应用活动",
  away: "离开",
};
const sourceTone = {
  codex: "blue",
  git: "purple",
  lark: "orange",
  manual: "green",
};
function duration(v) {
  const seconds = Math.floor(v || 0),
    minutes = Math.floor(seconds / 60);
  return minutes >= 60
    ? Math.floor(minutes / 60) + " 时 " + (minutes % 60) + " 分"
    : minutes
      ? minutes + " 分 " + (seconds % 60) + " 秒"
      : seconds + " 秒";
}
const hm = (n) =>
  String(Math.floor(n / 4)).padStart(2, "0") +
  ":" +
  String((n % 4) * 15).padStart(2, "0");
function timeCaption(a, b) {
  const s = a.slice(11, 16),
    e = a.slice(0, 10) === b.slice(0, 10) ? b.slice(11, 16) : "24:00";
  return s === e ? e : s + " – " + e;
}
function attachTimeline() {
  const tl = data.timeline;
  for (const g of tl.ai?.groups || []) {
    g.type = "work";
    lookup.set(g.id, g);
  }
  const byRef = new Map(tl.events.map((e) => [e.ref, e]));
  for (const s of tl.ai?.segments || []) {
    s.type = "segment";
    s.events = s.refs.map((k) => byRef.get(k));
    lookup.set(s.id, s);
    if (s.ai || s.local_reason === "constraint") all.push(s);
  }
  for (const s of tl.segments) {
    s.type = "segment";
    s.events = s.refs.map((k) => byRef.get(k));
    lookup.set(s.id, s);
    for (const ev of s.events) {
      const rec = lookup.get(ev.target);
      const single = {
        ...s,
        id: "ev-" + ev.ref,
        type: "segment",
        title: ev.prompt || rec?.title || ev.category || s.title,
        start: ev.start_at,
        updated: ev.at,
        counts: { [ev.source]: 1 },
        events: [ev],
        progress: ev.text,
        seconds: ev.seconds,
        refs: [ev.ref],
        members: [ev.topic, ev.task, ev.target].filter(Boolean),
        tasks: ev.task ? [ev.task] : [],
        next: lookup.get(ev.task)?.next || "",
      };
      lookup.set(single.id, single);
    }
  }
}
function dayRows(selectedCategory = category) {
  const tl = data.timeline;
  const rows = rawMode
    ? tl.events.map((e) => lookup.get("ev-" + e.ref))
    : aiMode && tl.ai?.segments.length
      ? [
          ...tl.ai.segments,
          ...tl.segments.filter((s) => s.counts.away || s.counts.app),
        ].sort(byTime)
      : tl.segments;
  return rows.filter(
    (s) =>
      (!aiMode ||
        !tl.ai?.segments.length ||
        !selectedCategory ||
        s.category === selectedCategory) &&
      s.events.some((e) => {
        if (filter ? filter !== e.source : e.source === "app") return false;
        if (period < 0) return true;
        const low = data.day + "T" + hm(period) + ":00",
          high = data.day + "T" + hm(period + 1) + ":00";
        return (
          e.start_at < high && (e.start_at === e.at ? e.at >= low : e.at > low)
        );
      }),
  );
}
function plot() {
  const {
    summary: s,
    tracks: t,
    categories,
    applications,
    coverage,
  } = data.timeline;
  const snapshot = data.items
    .map((x) => x.page?.observed)
    .filter(Boolean)
    .sort()
    .pop();
  const metrics = [
    ["整机有效活跃", s.available ? duration(s.total) : "未同步"],
    ["AI 对话", (s.counts.codex || 0) + " 轮"],
    ["Git 提交", (s.counts.git || 0) + " 条"],
    ["工作项动态", (s.counts.lark || 0) + " 条"],
  ];
  const catNames = [
    "终端",
    "沟通协作",
    "资料查阅",
    "编程",
    "AI 辅助",
    "文档",
    "管理",
    "设计",
    "其他",
  ];
  const tracks = [
    ["active", "整机活动"],
    ["applications", "应用类别"],
    ["codex", "Codex"],
    ["git", "Git"],
    ["lark", "飞书"],
    ["manual", "决策验证"],
  ];
  const grid = tracks
    .map(
      ([k, label]) =>
        '<div class="track"><span>' +
        label +
        '</span><div class="bins ' +
        k +
        '">' +
        t[k]
          .map((v, i) => {
            const cat = categories[i],
              point = ["git", "lark", "manual"].includes(k);
            let hint = label + " " + (point ? v + " 条" : duration(v)),
              shade = v
                ? point
                  ? Math.min(4, 1 + Math.floor(Math.log2(v)))
                  : Math.min(4, Math.ceil(v / 225))
                : 0;
            if (k === "codex" && data.timeline.parallel[i])
              hint +=
                " · 最多 " + data.timeline.parallel[i] + " 个会话同时运行";
            if (k === "active") {
              hint +=
                " · 未归属 " +
                duration(t.unassigned[i]) +
                " · 离开 " +
                duration(t.away[i]) +
                " · 未知 " +
                duration(t.unknown[i]);
              if (!v && t.away[i]) shade = "off";
              if (!v && t.unknown[i]) shade = "missing";
            }
            if (k === "applications" && cat)
              hint = cat + " 为主 · 共 " + duration(v);
            if (
              !coverage[k === "applications" || k === "active" ? "activity" : k]
                ?.success &&
              !v &&
              k !== "manual"
            )
              hint = "缺少同步记录";
            const info = hm(i) + "–" + hm(i + 1) + " · " + hint;
            return (
              '<button data-bin="' +
              i +
              '" class="heat h' +
              shade +
              (period === i ? " chosen" : "") +
              (cat && k === "applications"
                ? " cat" + catNames.indexOf(cat)
                : "") +
              '" title="' +
              esc(info) +
              '" aria-label="' +
              esc(info) +
              '" tabindex="' +
              (i === Math.max(0, period) ? 0 : -1) +
              '"></button>'
            );
          })
          .join("") +
        "</div></div>",
    )
    .join("");
  const missing = Object.entries({
    activity: "整机活动",
    codex: "Codex",
    git: "Git",
    lark: "飞书通知",
  })
    .filter(
      ([k]) =>
        !coverage[k]?.success ||
        coverage[k].error ||
        (k === "lark" && coverage[k].success.slice(0, 10) < data.day),
    )
    .map(
      ([k, name]) =>
        name +
        (coverage[k]?.error === "legacy"
          ? "待重算"
          : coverage[k]?.error
            ? "同步未完成"
            : "未覆盖当日"),
    );
  return (
    '<div class="panel horizon"><div class="measure">' +
    metrics
      .map(([k, v]) => "<div>" + k + "<strong>" + esc(v) + "</strong></div>")
      .join("") +
    '</div><div class="dayaxis">' +
    Array.from(
      { length: 9 },
      (_, i) => "<span>" + hm(12 * i).slice(0, 2) + "</span>",
    ).join("") +
    "</div>" +
    grid +
    '<div id="hoverInfo">每格 15 分钟 · 点击筛选　灰色为离开，斜线为未知</div>' +
    '<div class="appNames">' +
    applications
      .slice(0, 4)
      .map(
        (x) =>
          "<span>" + esc(x.name) + " <b>" + duration(x.seconds) + "</b></span>",
      )
      .join("") +
    "</div>" +
    "<small>" +
    (s.available && s.total > s.unassigned
      ? "已归属 " + duration(s.total - s.unassigned) + "　·　"
      : "") +
    (s.available ? "整机未归属 " + duration(s.unassigned) + "　·　" : "") +
    s.sessions +
    " 个 AI 会话，运行时间不计入个人工时</small>" +
    (missing.length
      ? '<p class="gapNote">' +
        missing.join(" · ") +
        (snapshot ? "　·　最近项目快照 " + esc(stamp(snapshot)) : "") +
        "</p>"
      : "") +
    "</div>"
  );
}
function aiToolbar() {
  const ai = data.timeline.ai;
  if (!aiMode || filter === "app") return "";
  if (!ai?.segments.length)
    return (
      '<p class="aiState">当前显示本地工作片段 · ' +
      (ai?.status === "unavailable"
        ? "整理缓存暂时不可用"
        : "暂无 AI 整理结果") +
      "</p>"
    );
  const cats = ["产品研发", "研发工具", "协作沟通", "其他", "未分类"];
  const filtered = dayRows("").filter((s) => !s.counts.away);
  const count = (k) => {
    const matches = filtered.filter((s) => !k || s.category === k);
    return taskMode
      ? new Set(matches.map((s) => s.work_id)).size
      : matches.length;
  };
  const status = ai.as_of
    ? "DeepSeek · " + stamp(ai.as_of) + " 整理"
    : "本地工作片段";
  return (
    '<div class="aiBar"><div class="aiChips">' +
    ["", ...cats]
      .filter((k) => count(k) || k === category)
      .map(
        (k) =>
          '<button data-category="' +
          k +
          '" aria-pressed="' +
          (k === category) +
          '">' +
          (k || "全部") +
          " <b>" +
          count(k) +
          "</b></button>",
      )
      .join("") +
    '</div><span class="aiState">' +
    icon("spark") +
    esc(status) +
    (ai.local ? " · 本地处理 " + ai.local + " 条" : "") +
    (ai.total > ai.covered + (ai.local || 0)
      ? " · 待整理 " + (ai.total - ai.covered - (ai.local || 0)) + " 条"
      : "") +
    "</span></div>"
  );
}
function tlHasGroups() {
  return Boolean(data.timeline.ai?.groups);
}
function workTimeline() {
  const rows = dayRows();
  const grouped = taskMode && filter !== "app" && tlHasGroups();
  const switches = [
    ["", "研发记录"],
    ["codex", "Codex"],
    ["git", "Git"],
    ["lark", "飞书"],
    ["manual", "决策与验证"],
    ["app", "应用活动"],
  ];
  return (
    plot() +
    '<div class="heading tlHeading"><h2>' +
    (grouped
      ? "任务归组"
      : rawMode
        ? "逐条记录"
        : filter === "app"
          ? "应用活动"
          : aiMode
            ? "工作进展"
            : "工作片段") +
    "</h2><b>" +
    (grouped
      ? new Set(rows.map((r) => r.work_id).filter(Boolean)).size
      : aiMode
        ? rows.filter((s) => !s.counts.away).length
        : rows.length) +
    '</b><div class="modes"><button data-mode="ai" class="' +
    (aiMode && !grouped ? "on" : "") +
    '">' +
    icon("spark") +
    "AI 整理</button>" +
    (tlHasGroups()
      ? `<button data-mode="tasks" class="${grouped ? "on" : ""}">任务归组</button>`
      : "") +
    '<button data-mode="group" class="' +
    (!rawMode && !aiMode ? "on" : "") +
    '">工作片段</button><button data-mode="raw" class="' +
    (rawMode ? "on" : "") +
    '">逐条记录</button></div></div>' +
    '<div class="tlFilter">' +
    tabs(switches) +
    (period < 0
      ? ""
      : '<button data-bin="-1">' +
        hm(period) +
        " – " +
        hm(period + 1) +
        " ×</button>") +
    "</div>" +
    aiToolbar() +
    (grouped
      ? dayGroups(rows)
      : list(rows, (s) => {
          const src = Object.keys(s.counts)[0],
            n = s.events.length;
          const tags = Object.entries(s.counts)
            .map(([k, num]) =>
              pill(sourcesCN[k] + (num > 1 ? " · " + num : ""), sourceTone[k]),
            )
            .join(" ");
          const t = lookup.get(s.topic);
          const result = s.tasks
            .map((id) => lookup.get(id))
            .find(
              (x) => x?.state === "blocked" || x?.state === "needs_validation",
            );
          const titles = [
            ...new Set(
              s.tasks
                .map((k) => lookup.get(k)?.title)
                .filter((v) => v && v !== s.title),
            ),
          ];
          const hint = s.ai
            ? ""
            : s.ambiguous
              ? "关联待确认"
              : s.next
                ? "下一步　" + s.next
                : titles.length
                  ? "还包括　" + titles.slice(0, 2).join("、")
                  : "";
          return (
            '<button data-id="' +
            esc(s.id) +
            '" class="row workrow ' +
            src +
            (s.ai ? " polished" : "") +
            (selected === s.id ? " picked" : "") +
            '"><time>' +
            timeCaption(s.start, s.updated) +
            '</time><span class="copy"><strong>' +
            esc(s.title) +
            (s.seconds ? "　" + duration(s.seconds) : "") +
            "</strong>" +
            (s.progress && s.progress !== s.title
              ? "<small>" + esc(s.progress) + "</small>"
              : "") +
            '<span class="worktags">' +
            (s.category
              ? pill(
                  s.category,
                  s.category === "研发工具"
                    ? "purple"
                    : s.category === "产品研发"
                      ? "green"
                      : "",
                )
              : "") +
            (s.stage ? pill(s.stage) : "") +
            tags +
            (s.related?.length
              ? pill("相关工作 · " + s.related.length, "green")
              : "") +
            (s.confidence === "low" &&
            !["git", "constraint"].includes(s.local_reason)
              ? pill("待核对", "orange")
              : "") +
            (t ? pill("专题 · " + t.kind, "green") : "") +
            (result ? pill(labels[result.state], "red") : "") +
            (n > 1 ? "<small>" + n + " 条证据</small>" : "") +
            "</span>" +
            (hint ? '<small class="tlHint">' + esc(hint) + "</small>" : "") +
            "</span>" +
            icon("right") +
            "</button>"
          );
        }))
  );
}
function workSources() {
  const cov = data.timeline.coverage;
  $("#sources").innerHTML =
    "<small>数据来源</small>" +
    Object.entries({
      activity: ["clock", "设备"],
      codex: ["terminal", "Codex"],
      git: ["branch", "Git"],
      lark: ["feather", "飞书通知"],
    })
      .map(([k, [symbol, name]]) => {
        const c = cov[k],
          d = c?.success;
        const late =
          c?.error ||
          (d &&
            (d.slice(0, 10) < data.day ||
              (data.day === data.today &&
                k !== "lark" &&
                Date.now() - Date.parse(d) > 1800000)));
        return (
          '<div title="' +
          esc(
            name +
              " · " +
              (late ? "需要更新" : "上次同步") +
              " " +
              (d || "无同步记录"),
          ) +
          '">' +
          icon(symbol) +
          name +
          "<small>" +
          (!d
            ? "未同步"
            : d.slice(0, 10) === data.today
              ? d.slice(11, 16)
              : d.slice(5, 10)) +
          '</small><i class="' +
          (!d ? "out" : late ? "late" : "") +
          '"></i></div>'
        );
      })
      .join("");
}

function content() {
  const q = search.value
    .trim()
    .toLowerCase()
    .replace(/^#(?=\d+$)/, "");
  if (q) {
    const hits = all
      .filter((x) =>
        [
          x.id,
          x.title,
          x.progress,
          x.number,
          x.status,
          x.page?.plan,
          x.page?.resolution,
          x.sha,
          x.module,
          x.next,
          x.goal,
          ...(x.events || []).map((e) => e.text),
        ].some((v) =>
          String(v ?? "")
            .toLowerCase()
            .includes(q),
        ),
      )
      .sort(byTime);
    return heading("匹配结果", hits.length) + list(hits);
  }
  if (page === "home") return home();
  if (page === "tasks")
    return heading("本地任务", data.tasks.length) + list(data.tasks);
  if (page === "topics")
    return heading("研发专题", data.topics.length) + list(data.topics);
  if (page === "links") {
    const pairs = data.pairs.filter((p) => !filter || filter === p.relation);
    return (
      heading("关联判断", pairs.length) +
      tabs([
        ["", "全部"],
        ...["direct", "indirect", "unrelated", "insufficient"].map((k) => [
          k,
          labels[k],
        ]),
      ]) +
      list(pairs, pairRow)
    );
  }
  if (page === "time") return workTimeline();
  if (page === "delivery") {
    const arr =
      filter === "all"
        ? data.commits
        : filter === "official"
          ? data.tasks.filter((t) => t.version)
          : filter === "missing"
            ? data.tasks.filter((t) => !t.version)
            : data.commits.filter((t) => findTopic(t).length);
    return (
      heading("交付追踪", arr.length) +
      tabs([
        ["", "专题候选"],
        ["official", "已关联版本"],
        ["missing", "缺少版本"],
        ["all", "全部提交"],
      ]) +
      list(arr)
    );
  }
  const choices = [
    ["pending", "待确认"],
    ["day", "当日新增"],
    ["verify", "待验证"],
    ["issue", "Bug 列表"],
    ["related", "已关联"],
    ["gnxq", "需求"],
    ["version", "版本"],
  ];
  const items = (
    filter === "pending"
      ? pending()
      : data.items.filter((x) =>
          filter === "day"
            ? x.type === "issue" && sameDay(x)
            : filter === "verify"
              ? x.type === "issue" && x.status === "待验证"
              : filter === "related"
                ? related(x)
                : x.type === filter,
        )
  ).filter((x) => !priority || priority === x.priority);
  const observed = items.filter((x) => x.status_source === "project").length;
  const unknown = items.filter((x) => x.type === "issue" && !x.status).length;
  const statusNote = ["gnxq", "version"].includes(filter)
    ? ""
    : `<div class="bugsub status-note">${[
        observed ? `项目状态 ${observed} 张` : "",
        unknown ? `状态未知 ${unknown} 张` : "",
        data.hidden_closed ? `已隐藏关闭单 ${data.hidden_closed} 张` : "",
        data.hidden_deleted ? `已隐藏删除单 ${data.hidden_deleted} 张` : "",
      ]
        .filter(Boolean)
        .join(" · ")}</div>`;
  let selector = `<select id="priority" aria-label="优先级"><option value="">全部优先级</option>${[
    ...new Set(data.items.map((x) => x.priority).filter(Boolean)),
  ]
    .sort()
    .map(
      (p) => `<option ${priority === p ? "selected" : ""}>${esc(p)}</option>`,
    )
    .join("")}</select>`;
  return (
    heading("需求与 Bug", items.length) +
    `<div class="toolbar">${tabs(choices)}${selector}</div>` +
    (!fresh()
      ? '<p class="warn">当日通知尚未同步完整，项目状态以各单最近采集时间为准。</p>'
      : "") +
    statusNote +
    list(items)
  );
}

function line(k, v) {
  return `<div class="field"><span>${esc(k)}</span><strong>${esc(v || "未知")}</strong></div>`;
}
function timeline(t) {
  const events = t.events || [];
  if (!events.length) return empty("没有可见事件");
  let day = "";
  return (
    `<div class="timeline">` +
    events
      .map((e) => {
        const git = e.kind.startsWith("git"),
          codex = e.kind === "codex",
          date = e.at.slice(0, 10);
        const prefix =
          day !== date ? `<h4>${esc(date.replace(/-/g, "."))}</h4>` : "";
        day = date;
        const source = git
          ? e.kind === "git-candidate"
            ? "Git 候选"
            : "Git"
          : codex
            ? "Codex"
            : labels[e.kind] || "飞书";
        const gitDetail = t.git_details?.find((x) => x.ref === e.ref);
        const title =
          e.label ||
          e.prompt ||
          e.text ||
          lookup.get(e.target)?.title ||
          t.title;
        return (
          prefix +
          `<details class="event ${git ? "git" : ""}"><summary>
   <span class="mark">${icon(git ? "branch" : codex ? "terminal" : "evidence")}</span>
   <div class="meta"><time>${esc(e.at.slice(11, e.kind === "project_status" ? 19 : 16))}</time><b>${esc(source)}</b>${git ? `<code>${esc(e.id.split(":").pop().slice(0, 8))}</code>` : ""}${icon("down")}</div>
   <strong>${gitDetail ? esc([gitDetail.kind, gitDetail.module, gitDetail.origin, gitDetail.duplicate ? "疑似重复" : ""].filter(Boolean).join(" · ")) + "<br>" : ""}${esc(title)}</strong></summary>
   <p>${esc(e.label || e.prompt ? e.text : git && e.role ? (e.role === "self" ? "本人署名" : "其他或未知") + (e.earlier ? " · 作者日期早于当天" : "") : lookup.get(e.target)?.title || labels[e.kind] || e.kind)}<br>${esc(e.id.split(":").pop())}</p></details>`
        );
      })
      .join("") +
    "</div>"
  );
}
function checks(t) {
  const tasks =
    t.type === "task"
      ? [t]
      : t.type === "topic"
        ? t.members.map((k) => lookup.get(k)).filter((x) => x?.type === "task")
        : t.type === "git"
          ? data.tasks.filter((x) => x.version === t.sha)
          : (t.tasks || []).map((k) => lookup.get(k)).filter(Boolean);
  let html = "";
  if (t.type === "segment") {
    const relatedTopic = lookup.get(t.topic);
    const candidates = new Set(
      (relatedTopic?.events || [])
        .filter((e) => e.kind === "git-candidate")
        .map((e) => e.id),
    );
    const count = t.events.filter(
      (e) => e.kind === "git" && candidates.has(e.id),
    ).length;
    if (count) html += line("候选提交", count + " 笔");
  }
  if (t.type === "topic")
    html += line(
      "候选提交",
      t.events.filter((x) => x.kind === "git-candidate").length + " 笔",
    );
  if (t.number)
    html +=
      line("修复版本", t.fix_version) +
      line("提测时间", t.submitted) +
      line("复测结果", t.retest) +
      line(
        t.status_source === "project" ? "项目关闭" : "通知关闭",
        t.closed == null ? "未知" : t.closed ? "是" : "否",
      );
  return (
    html +
    (tasks
      .map(
        (x) =>
          `<h4>${esc(x.title)}</h4>` +
          (data.timeline.summary.tasks?.[x.id]
            ? line("当日已归属", duration(data.timeline.summary.tasks[x.id]))
            : "") +
          line("正式版本", x.version?.slice(0, 12) || "尚未关联") +
          Object.entries({
            build: "unknown",
            unit: "unknown",
            mock: "unknown",
            device: "unknown",
            motion: "unknown",
            ...x.checks,
          })
            .map(([k, v]) => line(labels[k] || k, labels[v] || v))
            .join(""),
      )
      .join("") || empty("未找到正式关联的本地任务"))
  );
}
function relations(t) {
  let ids = new Set([
    ...(t.members || []),
    ...(t.tasks || []),
    ...findTopic(t).map((x) => x.id),
  ]);
  if (t.type === "task")
    data.items
      .filter((x) => x.tasks.includes(t.id))
      .forEach((x) => ids.add(x.id));
  const pairs = data.pairs.filter((p) =>
    [p.anchor, p.topic, p.target].includes(t.id),
  );
  return (
    [...ids]
      .map((k) => lookup.get(k))
      .filter(Boolean)
      .map((x) => row(x, true))
      .join("") +
      pairs
        .map(
          (p) =>
            `<div class="relation">${pill(labels[p.relation])} ${p.human ? "人工标注" : "AI 判断"}<p>${esc(p.reason)} ${esc(p.conflict)}</p></div>`,
        )
        .join("") || empty("未找到相关记录")
  );
}
function projectFacts(t) {
  if (!t.page) return "";
  const page = t.page;
  const history = {
    partial: "仅显示已加载的操作记录",
    unavailable: "操作记录未加载，仅采集到页头",
  }[page.history];
  return `<section class="project-facts">
    <div class="heading"><h3>飞书项目</h3><small>${stamp(page.observed)} 采集</small></div>
    ${page.authorized_role ? line("授权角色", page.authorized_role) : ""}
    ${page.plan ? line("计划版本", page.plan) : ""}
    ${page.resolution ? `<p><b>根因与解决方案</b><br>${esc(page.resolution)}</p>` : ""}
    ${history ? `<small>${esc(history)}</small>` : ""}
    </section>`;
}
function threadControls(t) {
  const records = [t];
  if (t.tasks && t.type !== "segment" && t.type !== "work")
    records.push(...t.tasks.map((id) => lookup.get(id)).filter(Boolean));
  if (t.type === "git")
    records.push(...data.tasks.filter((x) => x.version === t.sha));
  const threads = new Map();
  for (const record of records) {
    for (const event of record.events || []) {
      if (!event.thread || event.kind !== "codex") continue;
      const previous = threads.get(event.thread);
      if (!previous || event.at > previous.at) threads.set(event.thread, event);
    }
  }
  const entries = [...threads.values()].sort((a, b) =>
    b.at.localeCompare(a.at),
  );
  if (!entries.length) return "";
  const label = icon("terminal") + "打开 ChatGPT 会话";
  if (entries.length === 1)
    return `<button class="source-link" data-open-thread="${esc(entries[0].id)}" title="在本机 ChatGPT 中打开原始 Codex 会话">${label}</button>`;
  return `<button class="source-link" id="choose-thread" aria-controls="thread-choices" aria-expanded="false">${label}（${entries.length}）${icon("down")}</button>
    <div id="thread-choices" hidden>${entries.map((e) => `<button data-open-thread="${esc(e.id)}"><time>${stamp(e.at)}</time><span>${esc(e.label || e.text || "Codex 会话")}</span></button>`).join("")}</div>`;
}

async function openThread(button) {
  const note = $("#launch-note");
  if (!note || button.disabled) return;
  button.disabled = true;
  note.textContent = "正在调用本机 ChatGPT…";
  const params = new URLSearchParams({
    date: data.day,
    event: button.dataset.openThread,
  });
  const controller = new AbortController();
  const fallback = setTimeout(() => controller.abort(), 9000);
  try {
    const response = await fetch("/api/open-thread?" + params, {
      method: "POST",
      signal: controller.signal,
      redirect: "error",
    });
    note.textContent =
      {
        204: "已请求 ChatGPT 打开原始会话。",
        401: "工作台会话已失效，请重新打开工作台。",
        403: "请从本机工作台打开会话。",
        404: "该日期的会话记录已不可用，请刷新工作台。",
        410: "本机找不到对应的会话文件，可能已归档或移走。",
        503: "无法调用本机 ChatGPT，请检查客户端安装和桌面会话。",
      }[response.status] || "未能打开会话，请刷新后重试。";
  } catch {
    note.textContent = "未收到启动结果，请先检查 ChatGPT 窗口。";
  } finally {
    clearTimeout(fallback);
    button.disabled = false;
  }
}

function aiDetail(t) {
  if (tab === "events") return timeline(t);
  if (tab === "related") {
    return (
      '<p class="aiState">近 7 天 · AI 关联，仅供回顾</p>' +
      (t.related
        .map((x) => {
          const hash = new URLSearchParams({
            project: data.project,
            date: x.updated.slice(0, 10),
            id: x.id,
            ref: x.ref,
            tab: "checks",
            mode: "ai",
          });
          return (
            '<a class="aiRelated" href="#' +
            esc(hash.toString()) +
            '"><time>' +
            esc(x.updated.slice(0, 10)) +
            "　" +
            timeCaption(x.start, x.updated) +
            "</time><strong>" +
            esc(x.title) +
            "</strong><span>" +
            esc((x.relation ? x.relation + " · " : "") + x.reason) +
            "</span></a>"
          );
        })
        .join("") || empty("暂无足够证据关联其他时段"))
    );
  }
  const facts = t.facts
    .map((x) => '<p class="aiFact">' + esc(x) + "</p>")
    .join("");
  const evidence = Object.entries(t.counts)
    .map(([key, n]) => sourcesCN[key] + " " + n + " 条")
    .join(" · ");
  const verified = t.tasks
    .map((id) => lookup.get(id))
    .filter((x) => x && (x.version || Object.keys(x.checks || {}).length));
  const validation = verified.length
    ? checks({ ...t, tasks: verified.map((x) => x.id) })
    : t.tasks.length
      ? line("正式验证", "暂无关联结果")
      : "";
  return (
    line("证据来源", evidence) +
    (t.stage ? line("进展依据", t.stage) : "") +
    facts +
    validation +
    '<details class="aiMembers"><summary>查看关联记录</summary>' +
    relations(t) +
    "</details>"
  );
}
function inspect() {
  const t = current();
  detail.innerHTML = `<div class="ins-head">${icon("evidence")}<h2>证据详情</h2>
 <button class="square" id="zoom" aria-label="切换宽度">${icon("expand")}</button>
 <button class="square" id="close" aria-label="关闭详情">${icon("close")}</button></div>`;
  if (!t) {
    detail.innerHTML += empty("选择一条记录查看证据");
    return;
  }
  if (t.type === "work") {
    detail.innerHTML += workDetail(t);
    return;
  }
  const segment = t.type === "segment",
    topic = t.type === "topic",
    git = t.type === "git";
  const badge = t.ai
    ? pill(t.category, "green") + pill("AI 整理", "blue")
    : t.number
      ? pill(labels[t.type], tone(t.type)) + pill("#" + t.number)
      : topic
        ? pill(t.kind, "blue") + pill(t.module)
        : pill(labels[t.type], "blue");
  const fromProject = t.status_source === "project";
  const statusAt =
    !fromProject && t.type === "issue" && t.status
      ? [...t.events]
          .reverse()
          .find(
            (e) =>
              ["transition", "create", "notice", "change"].includes(e.kind) &&
              e.text,
          )?.at
      : null;
  const meta = t.number
    ? `<p>${word(t.role)}${t.owner_count ? ` · 创建时 ${t.owner_count} 人` : ""} · ${fromProject ? "" : "通知状态 "}${workItemStatus(t.status)}${statusAt ? `（${stamp(statusAt)}）` : ""}</p>`
    : git
      ? `<p>${esc(t.sha)}</p><p>${esc(t.updated.replace("T", " "))} · ${t.role === "self" ? "本人提交" : "其他或未知"}</p>`
      : `<p>${esc(t.goal || t.progress || t.gap)}</p>`;
  const suggestion = t.next
    ? `<div class="suggest"><h3>${icon(topic ? "spark" : "arrow")}${topic ? "AI 建议" : "下一步"}</h3><p>${esc(t.next)}</p></div>`
    : "";
  const tabs =
    t.ai || t.local_reason
      ? [
          ["checks", "工作进展"],
          [
            "related",
            "相关工作" + (t.related.length ? " · " + t.related.length : ""),
          ],
          ["events", "原始证据"],
        ]
      : [
          ...(!git ? [["events", segment ? "工作过程" : "时间线"]] : []),
          ["checks", "交付验证"],
          ["related", "关联记录"],
        ];
  if (git && tab === "events") tab = "related";
  if (location.hash && !["#time", "#tasks"].includes(location.hash))
    history.replaceState(null, "", recordLink());
  const description = segment
    ? "片段按证据时间归组，起止跨度不代表实际工时"
    : t.number
      ? fromProject
        ? "状态来自项目页快照，计划版本和授权角色来自操作记录。"
        : "飞书可见通知，不代表当前项目全量状态"
      : topic
        ? `专题分析截至 ${esc(t.as_of)}${t.needs_refresh ? " · 证据有更新" : ""}`
        : git
          ? "提交记录不等于正式交付"
          : "会话陈述与正式验证分开记录";
  const context = lookup.get(t.topic);
  const moreLinks = segment
    ? t.members
        .map((k) => lookup.get(k))
        .filter((x) => x?.number)
        .map((x) => sourceLink(x))
        .join("")
    : "";
  const note =
    segment && context
      ? `<p>专题分析截至 ${esc(context.as_of)}${context.needs_refresh ? " · 证据有更新" : ""}<br>${esc(context.progress)}</p>`
      : "";
  detail.innerHTML += `<div class="detail-body">
 <div class="intro"><h2>${esc(t.title)}</h2><div class="badges">${badge}${segment ? esc(timeCaption(t.start, t.updated)) : ""}${t.state ? pill(labels[t.state] || t.state, t.state === "blocked" ? "red" : "green") : ""}</div>${meta}${note}
 <div class="record-links">${moreLinks}${threadControls(t)}${sourceLink(t)}<button id="copy-link" title="复制当前日期和详情页的本机链接" aria-live="polite">${icon("link")}复制详情链接</button></div><p id="launch-note" role="status"></p></div>
 <div class="detail-tabs">${tabs.map(([k, title]) => `<button class="${tab === k ? "chosen" : ""}" data-tab="${k}">${title}</button>`).join("")}</div>
 ${t.ai || t.local_reason ? aiDetail(t) : tab === "events" ? projectFacts(t) + timeline(t) : tab === "checks" ? checks(t) : relations(t)}
 ${(!t.ai && !t.local_reason) || tab === "checks" ? suggestion : ""}<small class="caption">${description}</small></div>`;
}
function pop(mode = "") {
  document.body.dataset.pop = mode;
  $("#shade").hidden = !mode;
  if (mode) {
    previousFocus = document.activeElement;
    $(mode === "menu" ? "#nav button" : "#detail").focus();
  } else if (previousFocus?.isConnected) previousFocus.focus();
}
function paint() {
  nav();
  main.innerHTML =
    (data.unavailable
      ? '<p class="warn">部分证据不可用，相关专题已隐藏。</p>'
      : "") + content();
  const match = main.querySelector("[data-id]");
  if (!main.querySelector(".picked")) {
    selected = match?.dataset.id || "";
    match?.classList.add("picked");
    tab = current()?.ai || current()?.local_reason ? "checks" : "events";
    detail.scrollTop = 0;
  }
  inspect();
}
function go(to) {
  if (to === "home") selected = recommendedId();
  page = to;
  category = "";
  history.replaceState(
    null,
    "",
    to === "time" ? (taskMode ? "#tasks" : "#time") : "/",
  );
  period = -1;
  filter = to === "bugs" ? "pending" : "";
  priority = "";
  limit = 40;
  search.value = "";
  pop();
  paint();
  $("main").scrollTop = 0;
}
function select(id) {
  if (!lookup.has(id)) return;
  selected = id;
  tab = current()?.ai || current()?.local_reason ? "checks" : "events";
  main
    .querySelectorAll("[data-id]")
    .forEach((el) => el.classList.toggle("picked", el.dataset.id === id));
  inspect();
  detail.scrollTop = 0;
  if (narrow.matches) pop("detail");
}
function recommendedId() {
  const visible = data.topics.slice(0, 3);
  return (
    data.recovery?.resume?.[0] ||
    data.recovery?.blocked?.[0] ||
    data.recovery?.needs_validation?.[0] ||
    visible.find((t) => t.events.some((e) => e.kind === "git-candidate"))?.id ||
    data.resume[0] ||
    visible[0]?.id ||
    data.pending[0] ||
    ""
  );
}
function recordLink() {
  const params = new URLSearchParams({
    project: data.project,
    date: data.day,
    id: selected,
    tab,
  });
  if (current()?.type === "work") {
    params.set("mode", page === "home" ? "home" : "tasks");
    params.set("ref", current().periods[0].ref);
  }
  if (current()?.type === "segment") {
    params.set("ref", current().refs[0]);
    params.set(
      "mode",
      current().ai || aiMode ? "ai" : rawMode ? "raw" : "group",
    );
  }
  return location.origin + "/#" + params;
}
async function copyRecordLink(button) {
  const url = recordLink();
  try {
    await navigator.clipboard.writeText(url);
    button.textContent = "链接已复制";
    setTimeout(() => {
      button.innerHTML = icon("link") + "复制详情链接";
    }, 1800);
  } catch {
    const input = document.createElement("input");
    input.readOnly = true;
    input.value = url;
    input.setAttribute("aria-label", "手动复制本机详情链接");
    button.replaceWith(input);
    input.select();
  }
}
function restoreRecord(params) {
  search.value = "";
  category = "";
  let t = lookup.get(params.get("id"));
  if (!t && ["home", "tasks"].includes(params.get("mode")))
    t = data.timeline.ai?.groups?.find((g) =>
      g.periods.some((p) => p.ref === params.get("ref")),
    );
  if (!t && params.get("mode") === "ai")
    t = data.timeline.ai?.segments.find((s) =>
      s.refs.includes(params.get("ref")),
    );
  if (!t && params.has("ref"))
    t = data.timeline.segments.find((s) => s.refs.includes(params.get("ref")));
  if (t?.type === "work" && params.get("project") === data.project) {
    page = params.get("mode") === "home" ? "home" : "time";
    period = -1;
    filter = "";
    rawMode = false;
    taskMode = page === "time";
    aiMode = true;
    selected = t.id;
    paint();
    select(t.id);
    main.querySelector(".picked")?.scrollIntoView({ block: "nearest" });
    return;
  }
  if (t?.type === "segment" && params.get("project") === data.project) {
    taskMode = false;
    page = "time";
    period = -1;
    filter = t.counts.app ? "app" : "";
    rawMode = t.id.startsWith("ev-");
    aiMode = Boolean(
      !rawMode &&
      (t.ai ||
        (params.get("mode") === "ai" &&
          (t.id.startsWith("local-") ||
            !data.timeline.ai?.segments.length ||
            t.counts.away ||
            t.counts.app))),
    );
    selected = t.id;
    tab = ["checks", "related"].includes(params.get("tab"))
      ? params.get("tab")
      : "events";
    limit = Math.max(40, dayRows().indexOf(t) + 1);
    paint();
    main.querySelector(".picked")?.scrollIntoView({ block: "nearest" });
    if (narrow.matches) pop("detail");
    return;
  }
  search.value = "";
  if (!t || params.get("project") !== data.project) {
    selected = "";
    page = "home";
    nav();
    main.innerHTML = empty(
      "当前项目在该日期没有可见的对应记录。请从左侧导航重新选择。",
    );
    inspect();
    return;
  }
  page = { task: "tasks", topic: "topics", git: "delivery" }[t.type] || "bugs";
  filter = t.number ? t.type : t.type === "git" ? "all" : "";
  const rows = t.number
    ? data.items
    : t.type === "git"
      ? data.commits
      : data[page];
  limit = Math.max(limit, rows.indexOf(t) + 1);
  selected = t.id;
  tab = ["checks", "related"].includes(params.get("tab"))
    ? params.get("tab")
    : "events";
  paint();
  main.querySelector(".picked")?.scrollIntoView({ block: "nearest" });
  if (narrow.matches) pop("detail");
}
function openLocation() {
  const params = new URLSearchParams(location.hash.slice(1));
  if (location.hash === "#time" || location.hash === "#tasks") {
    taskMode = location.hash === "#tasks";
    rawMode = false;
    aiMode = true;
    category = "";
    page = "time";
    filter = "";
    period = -1;
    search.value = "";
  }
  if (!location.hash) page = "home";
  if (params.has("id")) return load(params.get("date"), params);
  return load();
}
let previousPayload = "";
async function load(day = "", params = null, quiet = false) {
  if (!quiet && day !== data?.day) period = -1;
  const seq = ++generation;
  if (!quiet) {
    document.body.classList.add("loading");
    pop();
    main.innerHTML = empty("正在读取本地记录…");
    detail.replaceChildren();
  }
  try {
    const response = await fetch(
      "/api/day" + (day ? "?date=" + encodeURIComponent(day) : ""),
      {
        cache: "no-store",
      },
    );
    if (!response.ok)
      throw new Error(
        response.status === 401
          ? "会话失效，请用本机终端重新打开工作台。"
          : "读取失败，请检查日期与试点库。",
      );
    const body = await response.text();
    if (seq !== generation || (quiet && body === previousPayload)) return;
    const payload = JSON.parse(body);
    previousPayload = body;
    const oldPos = $("main").scrollTop,
      oldDetail = detail.scrollTop,
      oldRef = current()?.refs?.[0];
    const opened = [...detail.querySelectorAll("details")].map((e) => e.open);
    data = payload;
    const publishedIds = new Set(data.items.filter(isPublished).map((item) => item.id));
    data.items = data.items.filter((item) => !publishedIds.has(item.id));
    data.pending = data.pending.filter((id) => !publishedIds.has(id));
    all = [
      ...data.tasks.map((x) => ({ ...x, type: "task" })),
      ...data.topics.map((x) => ({ ...x, type: "topic" })),
      ...data.items,
      ...data.commits.map((x) => ({ ...x, type: "git" })),
    ];
    lookup = new Map(all.map((t) => [t.id, t]));
    attachTimeline();
    data.tasks = data.tasks.map((t) => lookup.get(t.id));
    data.topics = data.topics.map((t) => lookup.get(t.id));
    data.commits = data.commits.map((t) => lookup.get(t.id));
    $("#project").textContent = data.project;
    $("#date").max = data.today;
    $("#date").value = data.day;
    $("#dateText").textContent =
      data.day.replace("-", " 年 ").replace("-", " 月 ") + " 日";
    $("#next").disabled = data.day === data.today;
    $("#today").disabled = data.day === data.today;
    if (quiet) {
      if (!lookup.has(selected) && oldRef)
        selected =
          (aiMode &&
            data.timeline.ai?.segments.find((s) => s.refs.includes(oldRef))
              ?.id) ||
          data.timeline.segments.find((s) => s.refs.includes(oldRef))?.id ||
          "";
      if (page === "time" && lookup.get(selected)?.type === "segment")
        limit = Math.max(limit, dayRows().indexOf(lookup.get(selected)) + 1);
      paint();
      $("main").scrollTop = oldPos;
      detail
        .querySelectorAll("details")
        .forEach((e, i) => (e.open = !!opened[i]));
      detail.scrollTop = oldDetail;
      return;
    }
    selected = lookup.has(selected) ? selected : recommendedId();
    tab = current()?.ai || current()?.local_reason ? "checks" : "events";
    limit = 40;
    priority = "";
    $("main").scrollTop = 0;
    if (params) restoreRecord(params);
    else paint();
  } catch (e) {
    if (seq !== generation) return;
    if (quiet && !e.message.includes("会话失效")) return;
    detail.replaceChildren();
    data = null;
    all = [];
    lookup = new Map();
    $("#sources").replaceChildren();
    $("#nav").replaceChildren();
    main.innerHTML =
      empty(e.message) + '<button class="more" id="retry">重试</button>';
  } finally {
    if (seq === generation) document.body.classList.remove("loading");
  }
}
document.addEventListener("click", (event) => {
  const target = event.target.closest("button,#shade");
  if (!target) return;
  const a = target.dataset;
  if (target.id === "retry") return load();
  if (a.periodDays) return showPeriods(a.periodDays);
  if (a.jumpDay) return load(a.jumpDay);
  if (!data) return;
  if (target.hasAttribute("data-work-view")) {
    taskMode = aiMode = true;
    rawMode = false;
    go("time");
    history.replaceState(null, "", "#tasks");
    return;
  }
  if (target.id === "copy-summary") return copySummary(target);
  if (a.openThread) return openThread(target);
  if (target.id === "choose-thread") {
    const choices = $("#thread-choices");
    choices.hidden = !choices.hidden;
    target.setAttribute("aria-expanded", String(!choices.hidden));
    return;
  }
  if (a.category !== undefined) {
    category = a.category;
    if (filter === "app") filter = "";
    limit = 40;
    paint();
    return;
  }
  if (a.mode || a.bin !== undefined) {
    if (a.mode) {
      rawMode = a.mode === "raw";
      taskMode = a.mode === "tasks";
      aiMode = a.mode === "ai" || taskMode;
      if (taskMode && filter === "app") filter = "";
      history.replaceState(null, "", taskMode ? "#tasks" : "#time");
      category = "";
    } else {
      period = +a.bin === period ? -1 : +a.bin;
      if (period >= 0 && target.closest(".applications")) {
        filter = "app";
        category = "";
      }
    }
    limit = 40;
    paint();
    return;
  }
  if (a.page) return go(a.page);
  if (a.id) return select(a.id);
  if (a.tab) {
    tab = a.tab;
    inspect();
    return;
  }
  if (a.filter !== undefined) {
    filter = a.filter;
    if (filter === "app") category = "";
    limit = 40;
    paint();
    return;
  }
  switch (target.id) {
    case "copy-link":
      return copyRecordLink(target);
    case "menu":
      pop("menu");
      break;
    case "shade":
    case "close":
      pop();
      document.body.classList.remove("wide");
      break;
    case "zoom":
      document.body.classList.toggle("wide");
      break;
    case "more":
      limit += 40;
      paint();
      break;
    case "reload":
      load(data.day);
      break;
    case "today":
      load();
      break;
    case "prev":
    case "next": {
      const d = new Date(data.day + "T12:00:00Z");
      d.setUTCDate(d.getUTCDate() + (target.id === "prev" ? -1 : 1));
      load(d.toISOString().slice(0, 10));
      break;
    }
  }
});
$("#date").onchange = (e) => load(e.target.value);
document.addEventListener("change", (e) => {
  if (e.target.id === "priority") {
    priority = e.target.value;
    paint();
  }
});
search.oninput = () => {
  if (data) {
    limit = 40;
    paint();
    $("main").scrollTop = 0;
  }
};
document.onkeydown = (e) => {
  if (e.key === "Escape") {
    pop();
    document.body.classList.remove("wide");
  }
  if (e.key === "/" && e.target.tagName !== "INPUT") {
    e.preventDefault();
    search.focus();
  }
};
narrow.onchange = () => {
  pop();
  document.body.classList.remove("wide");
};
main.addEventListener("mouseover", (ev) => {
  if (ev.target.classList.contains("heat"))
    $("#hoverInfo").textContent = ev.target.title;
});
main.addEventListener("keydown", (ev) => {
  if (
    ev.target.classList.contains("heat") &&
    ["ArrowLeft", "ArrowRight"].includes(ev.key)
  ) {
    ev.preventDefault();
    (ev.key === "ArrowLeft"
      ? ev.target.previousElementSibling
      : ev.target.nextElementSibling
    )?.focus();
  }
});
setInterval(() => {
  if (
    !document.hidden &&
    data?.day === data?.today &&
    data &&
    !document.body.classList.contains("loading")
  )
    load("", null, true);
}, 60000);
window.addEventListener("hashchange", openLocation);
openLocation();
