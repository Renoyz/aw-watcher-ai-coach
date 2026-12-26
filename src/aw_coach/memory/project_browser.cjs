"use strict";
const { chromium } = require("playwright-core");
const fs = require("node:fs");
const { profile, targets, login } = JSON.parse(fs.readFileSync(0, "utf8"));

async function inspect(context, target) {
  const { number, url } = target;
  const expected = new URL(url);
  if (
    expected.origin !== "https://project.feishu.cn" ||
    !/^\/[\w-]+\/issue\/detail\/\d+$/.test(decodeURI(expected.pathname)) ||
    !expected.pathname.endsWith("/" + number)
  )
    throw Error("invalid target");
  const page = await context.newPage();
  try {
    const started = Date.now();
    await page.goto(url + "?tabKey=log#log", { waitUntil: "domcontentloaded", timeout: 30000 });
    let last, readyAt;
    while (Date.now() - started < (login ? 300000 : 38000)) {
      await page.waitForTimeout(500);
      const current = new URL(page.url());
      if (current.hostname === "accounts.feishu.cn") {
        if (!login) return { number, error: "login_required" };
        continue;
      }
      if (current.origin !== expected.origin || current.pathname !== expected.pathname) {
        if (login) continue;
        return { number, error: "wrong_page" };
      }
      const result = await page
        .evaluate((issue) => {
          const root = document.querySelector(".work-item-detail-anchor");
          const text = (el) => el?.innerText?.trim() || "";
          const header = root?.querySelector('[class*="__detailHeaderContainer--"]');
          const status = text(header?.querySelector('[class*="__statusTag--"] .semi-tag-content'));
          const priority = text(header?.querySelector('[class*="__priorityTag--"] .semi-tag-content'));
          if (!status) {
            const lines = document.body.innerText.split("\n").map((s) => s.trim());
            if (
              lines.includes("无此缺陷管理") &&
              lines.some((line) => line.startsWith("#" + issue + "「") && line.endsWith("」已被删除"))
            )
              return { deleted: true };
            if (
              /没有访问权限|无权限访问|暂无权限|无权查看|申请访问权限|工作项已删除/.test(
                document.body.innerText,
              )
            )
              return { error: "denied" };
            return null;
          }
          const rows = [];
          let created = false;
          for (const cell of root.querySelectorAll("td.records-desc")) {
            const desc = text(cell);
            if (desc.startsWith("新建了工作项")) created = true;
            if (
              !/^修改了(?:字段["“](?:缺陷状态|当前状态授权角色|根因分析与解决方案|计划版本)["”]|工作项.*的工作项状态)/.test(
                desc,
              )
            )
              continue;
            if (desc.length <= 2500) rows.push([text(cell.closest("tr")?.lastElementChild), desc]);
          }
          return { status, priority, rows, created, count: root.querySelectorAll("td.records-desc").length };
        }, number)
        .catch(() => null);
      if (!result) {
        last = null;
        readyAt = null;
        continue;
      }
      if (result.deleted) return { number, deleted: true, observed: Math.floor(Date.now() / 1000) };
      if (result.error) return { number, error: result.error };
      if (!readyAt || last?.status !== result.status) readyAt = Date.now();
      last = result;
      if ((result.count && Date.now() - readyAt > 1000) || Date.now() - readyAt > 14000) break;
    }
    if (!last) return { number, error: "missing_header" };
    return { number, ...last, observed: Math.floor(Date.now() / 1000) };
  } catch (e) {
    return { number, error: e.name === "TimeoutError" ? "timeout" : "browser_error" };
  } finally {
    await page.close().catch(() => {});
  }
}
(async () => {
  const context = await chromium.launchPersistentContext(profile, {
    executablePath: process.env.AW_COACH_CHROME || "/usr/bin/google-chrome",
    headless: !login,
    chromiumSandbox: true,
    acceptDownloads: false,
    viewport: { width: 1550, height: 990 },
    timeout: 30000,
  });
  try {
    let halt;
    async function next() {
      while (targets.length && !halt) {
        const target = targets.shift();
        const result = await inspect(context, target);
        console.log(JSON.stringify(result));
        if (result.error === "login_required") halt = result.error;
      }
    }
    await Promise.all(Array.from({ length: login ? 1 : 2 }, next));
    for (const { number } of targets) console.log(JSON.stringify({ number, error: halt }));
  } finally {
    await context.close();
  }
})().catch(() => {
  process.exitCode = 1;
});
