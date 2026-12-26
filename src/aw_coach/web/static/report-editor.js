"use strict";

const $ = selector => document.querySelector(selector);
const query = new URLSearchParams(location.search);
const state = {
  kind: query.get("kind") === "weekly" ? "weekly" : "daily",
  start: query.get("start") || new Date().toISOString().slice(0, 10),
  document: null,
  dirty: false,
};

async function api(path, options = {}) {
  const init = {headers: {Accept: "application/json"}, ...options};
  if (options.body !== undefined) {
    init.headers = {...init.headers, "Content-Type": "application/json"};
    init.body = JSON.stringify(options.body);
  }
  const response = await fetch(path, init);
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(payload.error || `请求失败 (${response.status})`);
    error.status = response.status;
    error.payload = payload;
    throw error;
  }
  return payload;
}

function message(text, isError = false) {
  $("#message").textContent = text;
  $("#message").classList.toggle("error", isError);
}

function setDirty(value) {
  state.dirty = value;
  $("#save").disabled = !value;
  $("#dirty-state").textContent = value ? "有未保存修改" : "所有修改已保存";
}

function renderPreview(markdown) {
  const marker = "\n## 审计详情";
  const index = markdown.indexOf(marker);
  const main = index < 0 ? markdown : markdown.slice(0, index);
  const audit = index < 0 ? "" : markdown.slice(index + marker.length).replace(/^\n+/, "");
  $("#preview-main").textContent = main;
  $("#preview-audit-content").textContent = audit;
  $("#preview-audit").hidden = !audit.trim();
}

function renderDocument(document) {
  state.document = document;
  clearConflict();
  $("#title").textContent = `${document.kind === "weekly" ? "周报" : "日报"} · ${document.period_start}`;
  $("#origin").textContent = `当前来源：${originLabel(document.current_origin)}`;
  $("#candidate").hidden = !document.update_available;
  $("#download").href = `/api/reports/${document.id}/download`;
  $("#editor").value = document.content_md;
  renderPreview(document.content_md);
  $("#metadata").replaceChildren(
    meta("状态", document.status),
    meta("当前修订", `r${document.current_revision}`),
    meta("文档版本", String(document.version)),
    meta("更新时间", document.updated_at),
  );
  const factRoot = $("#facts");
  factRoot.replaceChildren();
  for (const fact of document.facts || []) {
    const node = documentNode("p", "fact");
    const code = documentNode("code");
    code.textContent = fact.fact_id || "fact";
    node.append(code, ` ${fact.statement || ""}`);
    factRoot.append(node);
  }
  if (!factRoot.children.length) factRoot.textContent = "旧版报告没有结构化事实。";
  setDirty(false);
}

function meta(label, value) {
  const row = documentNode("div");
  const strong = documentNode("strong");
  strong.textContent = `${label}：`;
  row.append(strong, value || "—");
  return row;
}

function documentNode(tag, className = "") {
  const node = document.createElement(tag);
  if (className) node.className = className;
  return node;
}

async function loadRevisions() {
  const payload = await api(`/api/reports/${state.document.id}/revisions`);
  const root = $("#revisions");
  root.replaceChildren();
  for (const revision of payload.items) {
    const node = documentNode("div", "revision");
    const title = documentNode("strong");
    const isCurrent = revision.revision === state.document.current_revision;
    const isCandidate = revision.revision === state.document.candidate_revision;
    title.textContent = `r${revision.revision} · ${originLabel(revision.origin)}${isCurrent ? "（当前）" : ""}${isCandidate ? "（生成更新）" : ""}`;
    const time = documentNode("small");
    time.textContent = revision.created_at;
    node.append(title, time);
    if (isCandidate) {
      const details = documentNode("details");
      const summary = documentNode("summary");
      summary.textContent = "预览候选正文";
      const content = documentNode("pre");
      content.textContent = revision.content_md;
      details.append(summary, content);
      node.append(details);
    }
    if (!isCurrent) {
      const restore = documentNode("button");
      restore.type = "button";
      restore.textContent = isCandidate ? "采用此生成版本" : "恢复为此版本";
      restore.addEventListener("click", () => restoreRevision(revision.revision));
      node.append(restore);
    }
    root.append(node);
  }
}

async function restoreRevision(revision) {
  if (state.dirty && !confirm("未保存修改会丢失，继续吗？")) return;
  if (!confirm(`确认恢复修订 r${revision}？系统会自动创建一条新的恢复修订。`)) return;
  try {
    const payload = await api(`/api/reports/${state.document.id}/restore`, {
      method: "POST",
      body: {
        revision, version: state.document.version,
        accept_candidate: revision === state.document.candidate_revision,
      },
    });
    renderDocument(payload.document);
    await loadRevisions();
    message("已恢复，并保留完整历史。", false);
  } catch (error) {
    await handleConflict(error);
  }
}

async function save() {
  if (!state.document || !state.dirty) return;
  $("#save").disabled = true;
  try {
    const payload = await api(`/api/reports/${state.document.id}`, {
      method: "POST",
      body: {content_md: $("#editor").value, version: state.document.version},
    });
    renderDocument(payload.document);
    await loadRevisions();
    message("修改已保存为新的用户修订。", false);
  } catch (error) {
    await handleConflict(error);
  } finally {
    $("#save").disabled = !state.dirty;
  }
}

async function handleConflict(error) {
  if (error.status === 409 && error.payload.document) {
    showConflict(error.payload.document);
    return;
  }
  message(error.message, true);
}

function showConflict(latest) {
  clearConflict();
  message("报告在别处发生了变化，保存已暂停。请选择如何处理你的未保存修改。", true);
  const bar = documentNode("div");
  bar.id = "conflict-bar";
  bar.style.cssText = "margin:0 20px 14px;padding:12px 14px;border:1px solid #eed9a4;border-radius:8px;background:#fff3d6;color:#8a5700;display:grid;gap:10px;font-size:13px";
  const info = documentNode("p");
  info.style.margin = "0";
  info.textContent = `检测到更新版本：修订 r${latest.current_revision}（来源：${originLabel(latest.current_origin)}，更新于 ${latest.updated_at}）。你的修改仍保留在编辑器中。`;
  const actions = documentNode("div");
  actions.style.cssText = "display:flex;gap:10px;flex-wrap:wrap";
  const loadButton = documentNode("button");
  loadButton.type = "button";
  loadButton.textContent = "放弃本地修改，加载最新版";
  loadButton.addEventListener("click", () => acceptLatest(latest));
  const forceButton = documentNode("button", "primary");
  forceButton.type = "button";
  forceButton.textContent = "保留我的修改，以最新版为基准保存";
  forceButton.addEventListener("click", () => forceSave(latest));
  const dismissButton = documentNode("button");
  dismissButton.type = "button";
  dismissButton.textContent = "暂不处理，继续编辑";
  dismissButton.addEventListener("click", () => {
    clearConflict();
    message("冲突仍未解决：修改只保留在本页面，可继续编辑后重新保存。", true);
  });
  actions.append(loadButton, forceButton, dismissButton);
  bar.append(info, actions);
  $("#message").before(bar);
}

function clearConflict() {
  const bar = $("#conflict-bar");
  if (bar) bar.remove();
}

function originLabel(origin) {
  const labels = {generated: "后台生成", analysis: "每日分析", user: "用户编辑", restored: "恢复修订", imported: "文件导入"};
  return labels[origin] || origin || "未知";
}

async function acceptLatest(latest) {
  clearConflict();
  renderDocument(latest);
  await loadRevisions();
  message("已加载最新版本，本地未保存的修改已放弃。", false);
}

async function forceSave(latest) {
  const target = `修订 r${latest.current_revision}（来源：${originLabel(latest.current_origin)}，更新于 ${latest.updated_at}）`;
  if (!confirm(`将以最新版本为基准保存你的修改，并覆盖${target}的内容。历史修订都会保留，确认继续吗？`)) return;
  try {
    const payload = await api(`/api/reports/${state.document.id}`, {
      method: "POST",
      body: {content_md: $("#editor").value, version: latest.version},
    });
    clearConflict();
    renderDocument(payload.document);
    await loadRevisions();
    message("已以最新版本为基准保存你的修改。", false);
  } catch (error) {
    await handleConflict(error);
  }
}

async function load() {
  try {
    const payload = await api(`/api/reports?kind=${encodeURIComponent(state.kind)}&start=${encodeURIComponent(state.start)}`);
    renderDocument(payload.document);
    await loadRevisions();
  } catch (error) {
    message(error.status === 404 ? "这一天还没有生成报告。请先运行 aw-coach report。" : error.message, true);
    $("#editor").disabled = true;
  }
}

$("#editor").addEventListener("input", () => {
  renderPreview($("#editor").value);
  setDirty($("#editor").value !== state.document?.content_md);
});
$("#save").addEventListener("click", save);
$("#edit-tab").addEventListener("click", () => { $("#editor").hidden = false; $("#preview").hidden = true; });
$("#preview-tab").addEventListener("click", () => { renderPreview($("#editor").value); $("#editor").hidden = true; $("#preview").hidden = false; });
addEventListener("beforeunload", event => { if (state.dirty) { event.preventDefault(); event.returnValue = ""; } });

load();
