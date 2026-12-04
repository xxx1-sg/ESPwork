#!/usr/bin/env node
/**
 * test_web_capstone.js —— 打桩 DOM 实测前端「验收与迁移」（第 16/17/18 周）
 *   C0 调试入口
 *   C1 刷新渲染：体验指标 / 迁移发布候选 / 验收结论与清单（均来自接口）
 *   C2 ★ 注入第二轮任务 → POST /ux/task（round=2, device_id）
 *   C3 ★ 新建迁移 → POST /migration/item + /verify + /regression
 *   C4 ★ 跑现场验收 → POST /acceptance/check(7) + /finalize；真实模型用 real 证据
 *   C5 记录复盘 → POST /acceptance/retro
 *   C6 源码级：接口族齐全、含「保留失败」「实物」、无「准确率」
 * 运行: node tools/test_web_capstone.js
 */
"use strict";
const fs = require("fs");
const path = require("path");
const APP_JS = path.join(__dirname, "..", "web", "app.js");
const INDEX_HTML = path.join(__dirname, "..", "web", "index.html");
const APP_SRC = fs.readFileSync(APP_JS, "utf8");
const HTML_SRC = fs.readFileSync(INDEX_HTML, "utf8");

const els = {};
function makeElement(id) {
  const classes = new Set(); const attrs = {};
  const el = { id, className: "", width: 0, height: 0, disabled: false, src: "", value: "", _text: "", _html: "",
    _listeners: {},
    classList: { add: (c) => classes.add(c), remove: (c) => classes.delete(c), contains: (c) => classes.has(c),
      toggle: (c, on) => (on === undefined ? (classes.has(c) ? classes.delete(c) : classes.add(c)) : (on ? classes.add(c) : classes.delete(c))) },
    addEventListener: (ev, fn) => { (el._listeners[ev] = el._listeners[ev] || []).push(fn); },
    setAttribute: (k, v) => { attrs[k] = String(v); }, getAttribute: (k) => (k in attrs ? attrs[k] : null),
    removeAttribute: (k) => { delete attrs[k]; }, getContext: () => ctx, _classes: classes,
    querySelector: () => makeElement(id + "-child"), querySelectorAll: () => [] };
  Object.defineProperty(el, "textContent", { get() { return this._text; }, set(v) { this._text = v; } });
  Object.defineProperty(el, "innerHTML", { get() { return this._html; }, set(v) { this._html = v; } });
  Object.defineProperty(el, "clientWidth", { get() { return 1200; } });
  return el;
}
const ctx = new Proxy({}, { get: (t, p) => (p in t ? t[p] : () => {}), set: (t, p, v) => { t[p] = v; return true; } });
global.document = { getElementById: (id) => els[id] || (els[id] = makeElement(id)),
  body: { classList: { add: () => {}, remove: () => {}, contains: () => false } },
  addEventListener: () => {}, activeElement: null, hidden: false };
global.window = { devicePixelRatio: 1, addEventListener: () => {} };
global.location = { search: "", origin: "http://127.0.0.1:8000" };
let wallClock = 1_700_000_000_000; global.Date.now = () => wallClock; global.performance = { now: () => 1000 };
global.requestAnimationFrame = () => 1; global.cancelAnimationFrame = () => {};
global.setTimeout = (fn, ms) => setImmediate(() => { wallClock += (ms || 0); fn(); });
const intervals = []; global.setInterval = (fn, ms) => { intervals.push({ fn, ms }); return intervals.length; };
global.clearInterval = (h) => { if (h) intervals[h - 1] = null; };
for (const m of HTML_SRC.matchAll(/id="([A-Za-z0-9_]+)"[^>]*>([^<]*)</g)) {
  const stub = els[m[1]] || (els[m[1]] = makeElement(m[1])); if (stub) stub.textContent = m[2].trim();
}
["cameraPanel", "statePanel", "reminderPanel", "runtimePanel", "reliabilityPanel", "capstonePanel"]
  .forEach((id) => { if (els[id]) els[id].classList.add("hidden"); });

const calls = [];
const DEV = "esp32s3eye-1C704C";
function jsonResponse(status, body) { return { status, text: async () => JSON.stringify(body) }; }
const uxSummary = { ok: true, round1: { n: 3, completion_rate: 0.67, failed_attempts: 1 },
  round2: { n: 3, completion_rate: 1.0, failed_attempts: 0 }, sample_total: 6,
  failure_attempts_preserved: 1,
  disclaimers: ["保留失败尝试与样本数", "满意度不能替代任务成功证据"] };
const uxCompare = { ok: true, comparable: true, delta: { completion_rate: 0.33 } };
const uxIssues = { ok: true, count: 1, table: [{ task_type: "offline_recover", failures: 1,
  evidence_task_ids: ["uxt_1"], suggested_action: "定位状态提示并回归" }] };
const migSummary = { ok: true, count: 1, by_status: { verified: 1 }, release_candidate_ready: true, release_candidate: [] };
const migItems = { ok: true, items: [{ module_name: "离线双重状态提示", status: "verified", before_after: "改前/改后" }] };
const accSummary = { ok: true, verdict: "pass", passed: 7, required_total: 7, redline: "只有视频或模拟不输出不认定",
  checklist: ["normal_task", "failure_recovery", "real_model", "entity_feedback", "run_location", "data_source", "version"]
    .map((c) => ({ category: c, label: c, status: "pass", evidence_kind: "real" })), unfinished: [] };
const accRetro = { ok: true, items: [{ topic: "长期上下文", next_action: "下学期深化" }] };

global.fetch = async (url, opts) => {
  const u = String(url); const method = (opts && opts.method) || "GET";
  calls.push({ url: u, method, body: opts && opts.body });
  if (u.includes("/api/v1/ux/task")) return jsonResponse(201, { ok: true, task: {} });
  if (u.includes("/api/v1/ux/summary")) return jsonResponse(200, uxSummary);
  if (u.includes("/api/v1/ux/compare")) return jsonResponse(200, uxCompare);
  if (u.includes("/api/v1/ux/issues")) return jsonResponse(200, uxIssues);
  if (u.includes("/api/v1/migration/item")) return jsonResponse(201, { ok: true, item: { item_id: "mig_1" } });
  if (u.includes("/api/v1/migration/verify")) return jsonResponse(200, { ok: true, passed: true });
  if (u.includes("/api/v1/migration/regression")) return jsonResponse(200, { ok: true, all_pass: true });
  if (u.includes("/api/v1/migration/summary")) return jsonResponse(200, migSummary);
  if (u.includes("/api/v1/migration/items")) return jsonResponse(200, migItems);
  if (u.includes("/api/v1/acceptance/check")) return jsonResponse(201, { ok: true, check: {} });
  if (u.includes("/api/v1/acceptance/finalize")) return jsonResponse(201, { ok: true, run: { verdict: "pass" } });
  if (u.includes("/api/v1/acceptance/retro")) return jsonResponse(201, { ok: true, retro: {} });
  if (u.includes("/api/v1/acceptance/summary")) return jsonResponse(200, accSummary);
  if (u.includes("/api/v1/devices")) return jsonResponse(200, { ok: true, devices: [{ device_id: DEV, n: 1, last_seen: "2026-12-04T00:00:00.000Z", last_status: "online" }] });
  if (u.includes("/api/v1/records")) return jsonResponse(200, { ok: true, count: 0, records: [] });
  if (u.includes("/api/v1/latest")) return jsonResponse(404, { ok: false, error: "无记录" });
  if (u.includes("/api/v1/stats")) return jsonResponse(200, { ok: true });
  if (u.includes("/api/v1/voice/health")) return jsonResponse(200, { ok: true });
  if (u.includes("/api/v1/cam/status")) return jsonResponse(200, { ok: true, devices_with_frames: [] });
  return jsonResponse(404, { ok: false, error: "not found" });
};
new Function(APP_SRC)();
const fails = []; const checks = [0];
function check(name, cond, detail) { checks[0]++; console.log((cond ? "  ✔ " : "  ✘ ") + name + (detail ? "  " + detail : "")); if (!cond) fails.push(name); }
const sleep = (ms) => new Promise((r) => setImmediate(r));
async function flush() { for (let i = 0; i < 80; i++) await sleep(0); }
function posts(sub) { return calls.filter((x) => x.method === "POST" && String(x.url).includes(sub)); }

(async function main() {
  console.log("=".repeat(80));
  console.log("前端「验收与迁移」自检（打桩 DOM，不需要浏览器）");
  console.log("=".repeat(80));
  for (let i = 0; i < 20; i++) await flush();
  const ds = els.deviceSelect; if (ds && ds._listeners && ds._listeners.change) ds._listeners.change.forEach((fn) => fn({ target: { value: DEV } }));
  await flush();
  check("C0 暴露验收/迁移调试入口", !!(global.window.__capstoneDebug && typeof global.window.__capstoneDebug.refresh === "function"));

  console.log("\n[C1] 刷新渲染（指标/迁移/验收均来自接口）");
  await global.window.__capstoneDebug.refresh();
  for (let i = 0; i < 40; i++) await flush();
  check("C1.1 体验汇总含完成率与样本", String(els.cp16Summary.textContent).includes("完成率") && String(els.cp16Summary.textContent).includes("n="), els.cp16Summary.textContent);
  check("C1.2 前后对照渲染", String(els.cp16Compare.textContent).includes("前后对照"), els.cp16Compare.textContent);
  check("C1.3 问题表渲染失败项", String(els.cp16Issues.innerHTML).includes("offline_recover"));
  check("C1.4 迁移发布候选就绪", String(els.cp17Summary.textContent).includes("发布候选就绪：是"), els.cp17Summary.textContent);
  check("C1.5 验收结论与清单", String(els.cp18Verdict.textContent).includes("pass") && String(els.cp18Checks.innerHTML).includes("real_model"));

  console.log("\n[C2] ★ 注入第二轮任务 → POST /ux/task");
  await global.window.__capstoneDebug.injectTasks();
  for (let i = 0; i < 20; i++) await flush();
  const ut = posts("/api/v1/ux/task");
  let ok2 = ut.length >= 1;
  try { const b = JSON.parse(ut[0].body); ok2 = ok2 && b.device_id === DEV && b.round === 2; } catch (e) { ok2 = false; }
  check("C2.1 至少一条任务且 round=2/device_id", ok2, ut.length);

  console.log("\n[C3] ★ 新建迁移 → item + verify + regression");
  await global.window.__capstoneDebug.addMigration();
  for (let i = 0; i < 20; i++) await flush();
  check("C3.1 POST /migration/item", posts("/api/v1/migration/item").length >= 1);
  check("C3.2 POST /migration/verify", posts("/api/v1/migration/verify").length >= 1);
  check("C3.3 POST /migration/regression", posts("/api/v1/migration/regression").length >= 1);

  console.log("\n[C4] ★ 跑现场验收 → check(7) + finalize");
  await global.window.__capstoneDebug.runAcceptance();
  for (let i = 0; i < 20; i++) await flush();
  const ck = posts("/api/v1/acceptance/check");
  check("C4.1 POST /acceptance/check ×7", ck.length === 7, ck.length);
  let hasReal = false;
  ck.forEach((c) => { try { const b = JSON.parse(c.body); if (b.category === "real_model" && b.evidence_kind === "real") hasReal = true; } catch (e) {} });
  check("C4.2 ★ 真实模型项用 real 证据", hasReal);
  check("C4.3 POST /acceptance/finalize", posts("/api/v1/acceptance/finalize").length >= 1);

  console.log("\n[C5] 记录复盘 → POST /acceptance/retro");
  await global.window.__capstoneDebug.retro();
  for (let i = 0; i < 20; i++) await flush();
  check("C5.1 POST /acceptance/retro", posts("/api/v1/acceptance/retro").length >= 1);

  console.log("\n[C6] 源码级红线");
  check("C6.1 接口族齐全", APP_SRC.includes("/api/v1/ux/summary") && APP_SRC.includes("/api/v1/migration/summary") && APP_SRC.includes("/api/v1/acceptance/summary"));
  check("C6.2 含「保留失败」「实物」", APP_SRC.includes("保留失败") && APP_SRC.includes("实物"));
  check("C6.3 不含「准确率」", !APP_SRC.includes("准确率"));

  console.log("\n" + "=".repeat(80));
  console.log((fails.length ? "失败 " + fails.length + " 项: " + fails.join(", ") : "全部通过") + "（" + checks[0] + " 项断言）");
  process.exit(fails.length ? 1 : 0);
})();
