#!/usr/bin/env node
/**
 * test_web_reliability.js —— 打桩 DOM 实测前端「离线与异常治理」（第 14/15 周）
 *   R0 调试入口
 *   R1 ★ 双重状态渲染：本地已保存·远端待接收（来自接口，不前端编）
 *   R2 ★ 模拟断网 → POST /delivery/link {online:false}
 *   R3 受控重试 → POST /delivery/retry
 *   R4 异常规则/汇总/事件：归因到具体环节
 *   R5 记录异常序列联调 → POST /anomaly/sequence
 *   R6 注入四状态样例 → POST /delivery/units（4 条）
 *   R7 源码级：调用 delivery/anomaly 接口；正文含「本地已保存」；无「准确率」
 *
 * 运行: node tools/test_web_reliability.js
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
    classList: { add: (c) => classes.add(c), remove: (c) => classes.delete(c),
      contains: (c) => classes.has(c),
      toggle: (c, on) => (on === undefined ? (classes.has(c) ? classes.delete(c) : classes.add(c)) : (on ? classes.add(c) : classes.delete(c))) },
    addEventListener: (ev, fn) => { (el._listeners[ev] = el._listeners[ev] || []).push(fn); },
    setAttribute: (k, v) => { attrs[k] = String(v); },
    getAttribute: (k) => (k in attrs ? attrs[k] : null),
    removeAttribute: (k) => { delete attrs[k]; },
    getContext: () => ctx, _classes: classes,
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
let wallClock = 1_700_000_000_000;
global.Date.now = () => wallClock; global.performance = { now: () => 1000 };
global.requestAnimationFrame = () => 1; global.cancelAnimationFrame = () => {};
global.setTimeout = (fn, ms) => setImmediate(() => { wallClock += (ms || 0); fn(); });
const intervals = []; global.setInterval = (fn, ms) => { intervals.push({ fn, ms }); return intervals.length; };
global.clearInterval = (h) => { if (h) intervals[h - 1] = null; };

for (const m of HTML_SRC.matchAll(/id="([A-Za-z0-9_]+)"[^>]*>([^<]*)</g)) {
  const stub = els[m[1]] || (els[m[1]] = makeElement(m[1]));
  if (stub) stub.textContent = m[2].trim();
}
["cameraPanel", "statePanel", "reminderPanel", "runtimePanel", "reliabilityPanel"]
  .forEach((id) => { if (els[id]) els[id].classList.add("hidden"); });

const calls = [];
const DEV = "esp32s3eye-1C704C";
const T0 = "2026-12-04T00:00:00.000Z";
function jsonResponse(status, body) { return { status, text: async () => JSON.stringify(body) }; }

const dlState = { ok: true, state: {
  device_id: DEV,
  link: { device_id: DEV, online: true, injected: true, queue_depth: 3, queue_capacity: 12, dropped_total: 2, queue_full: false },
  counts: { local_saved: 1, pending_send: 1, received: 1, failed: 1 },
  received_confirmed: 1, not_received: 3,
  dual_state_text: "本地已保存/待发送 2 条 · 远端已接收 1 条 · 失败 1 条（本地缓存不显示为远端已收）",
  queue: { depth: 3, capacity: 12, full: false, dropped_total: 2 },
  freshness: { realtime_received: 1, backfilled_received: 1, suspect_received: 0, oldest_pending_age_ms: 1234, backfill_threshold_ms: 5000 },
  anomalies: [{ kind: "dropped", at_utc: T0, detail: { note: "缓存队列满，最早的报文被丢弃" } }],
  anomaly_count: 1, recent_events: [] } };
const dlUnits = { ok: true, units: [
  { unit_key: "u1", status: "received", freshness: "backfilled", observed_at_utc: T0, received_at_utc: T0, backfilled: true },
  { unit_key: "u2", status: "failed", freshness: "failed", observed_at_utc: T0 } ] };
const anSummary = { ok: true, total: 3, unresolved: 1, by_attribution: { interaction: 1, server_state: 2 }, last_run: null };
const anRules = { ok: true, kinds: [
  { kind: "duplicate", attribution: "interaction", link_label: "交互/去重层", rule: "同一事件重复到达应去重" },
  { kind: "expired", attribution: "server_state", link_label: "服务端状态机（任务有效期）", rule: "过期任务不得继续执行" } ] };
const anEvents = { ok: true, events: [
  { kind: "expired", attribution: "server_state", link_label: "服务端状态机（任务有效期）", at_utc: T0 } ] };
const anGuide = { ok: true, in_class_verification: [
  { id: "V1", name: "同一事件重复到达不重复提醒" },
  { id: "V2", name: "取消/过期任务不复活" },
  { id: "V3", name: "任一故障能定位到具体环节" } ] };

global.fetch = async (url, opts) => {
  const u = String(url); const method = (opts && opts.method) || "GET";
  calls.push({ url: u, method, body: opts && opts.body });
  if (u.includes("/api/v1/delivery/link")) return jsonResponse(200, { ok: true, state: dlState.state });
  if (u.includes("/api/v1/delivery/units")) {
    if (method === "POST") return jsonResponse(201, { ok: true, accepted: 4, rejected: [] });
    return jsonResponse(200, dlUnits);
  }
  if (u.includes("/api/v1/delivery/retry")) return jsonResponse(200, { ok: true, retried: 2, state: {} });
  if (u.includes("/api/v1/delivery/state")) return jsonResponse(200, dlState);
  if (u.includes("/api/v1/anomaly/rules")) return jsonResponse(200, anRules);
  if (u.includes("/api/v1/anomaly/summary")) return jsonResponse(200, anSummary);
  if (u.includes("/api/v1/anomaly/events")) return jsonResponse(200, anEvents);
  if (u.includes("/api/v1/anomaly/sequence")) return jsonResponse(201, { ok: true, run: { verdict: "全部通过", failed: 0 } });
  if (u.includes("/api/v1/anomaly/guide")) return jsonResponse(200, anGuide);
  // startup
  if (u.includes("/api/v1/devices")) return jsonResponse(200, { ok: true, devices: [{ device_id: DEV, n: 1, last_seen: T0, last_status: "online" }] });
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
function postedBody(sub) { const c = calls.filter((x) => x.method === "POST" && String(x.url).includes(sub)).pop(); if (!c) return null; try { return JSON.parse(c.body); } catch (e) { return null; } }

(async function main() {
  console.log("=".repeat(80));
  console.log("前端「离线与异常治理」自检（打桩 DOM，不需要浏览器）");
  console.log("=".repeat(80));
  for (let i = 0; i < 20; i++) await flush();
  const ds = els.deviceSelect;
  if (ds && ds._listeners && ds._listeners.change) ds._listeners.change.forEach((fn) => fn({ target: { value: DEV } }));
  await flush();
  check("R0 暴露可靠性调试入口", !!(global.window.__reliabilityDebug && typeof global.window.__reliabilityDebug.refresh === "function"));

  console.log("\n[R1] ★ 双重状态渲染（本地已保存·远端待接收）");
  await global.window.__reliabilityDebug.refresh();
  for (let i = 0; i < 40; i++) await flush();
  check("R1.1 汇总含「本地已保存」与「远端已接收」",
    String(els.rlSummary.textContent).includes("本地已保存") && String(els.rlSummary.textContent).includes("远端已接收"),
    els.rlSummary.textContent);
  check("R1.2 离线/在线徽标来自接口", String(els.rlLinkChip.textContent).includes("在线"), els.rlLinkChip.textContent);
  check("R1.3 队列含丢弃累计", String(els.rlQueue.textContent).includes("丢弃"), els.rlQueue.textContent);
  check("R1.4 新鲜度含补传计数", String(els.rlFresh.textContent).includes("补传"), els.rlFresh.textContent);
  check("R1.5 异常区渲染出 dropped", String(els.rlAnomalies.innerHTML).includes("dropped"));
  check("R1.6 投递单元渲染补传/失败", String(els.rlUnits.innerHTML).includes("u1") && String(els.rlUnits.innerHTML).includes("补传"));

  console.log("\n[R2] ★ 模拟断网 → POST /delivery/link {online:false}");
  await global.window.__reliabilityDebug.setLink(false);
  for (let i = 0; i < 20; i++) await flush();
  const lb = postedBody("/api/v1/delivery/link");
  check("R2.1 ★ 携带 online=false", lb && lb.online === false, lb);

  console.log("\n[R3] 受控重试 → POST /delivery/retry");
  await global.window.__reliabilityDebug.retry();
  for (let i = 0; i < 20; i++) await flush();
  check("R3.1 POST /delivery/retry 带 device_id", !!(postedBody("/api/v1/delivery/retry") || {}).device_id);

  console.log("\n[R4] 异常规则/汇总/事件：归因到具体环节");
  check("R4.1 规则渲染出 duplicate", String(els.rlRules.innerHTML).includes("duplicate"));
  check("R4.2 汇总显示异常条数与归因", String(els.rlAnSummary.textContent).includes("异常") && String(els.rlAnSummary.textContent).includes("归因"));
  check("R4.3 事件显示归因环节（server_state/服务端）", String(els.rlAnEvents.innerHTML).includes("服务端"));

  console.log("\n[R5] 记录异常序列联调 → POST /anomaly/sequence");
  await global.window.__reliabilityDebug.runSequence();
  for (let i = 0; i < 20; i++) await flush();
  check("R5.1 POST /anomaly/sequence 带 cases", ((postedBody("/api/v1/anomaly/sequence") || {}).cases || []).length === 4, postedBody("/api/v1/anomaly/sequence"));
  check("R5.2 结果回显全部通过", String(els.rlSeqOut.textContent).includes("全部通过"), els.rlSeqOut.textContent);

  console.log("\n[R6] 注入四状态样例 → POST /delivery/units（4 条）");
  await global.window.__reliabilityDebug.injectUnits();
  for (let i = 0; i < 20; i++) await flush();
  const ub = postedBody("/api/v1/delivery/units");
  check("R6.1 携带 4 个单元", ub && (ub.units || []).length === 4, ub && (ub.units || []).length);

  console.log("\n[R7] 源码级红线");
  check("R7.1 调用 delivery/anomaly 接口族", APP_SRC.includes("/api/v1/delivery/state") && APP_SRC.includes("/api/v1/anomaly/sequence"));
  check("R7.2 正文含「本地已保存」", APP_SRC.includes("本地已保存"));
  check("R7.3 不含「准确率」", !APP_SRC.includes("准确率"));

  console.log("\n" + "=".repeat(80));
  console.log((fails.length ? "失败 " + fails.length + " 项: " + fails.join(", ") : "全部通过") + "（" + checks[0] + " 项断言）");
  process.exit(fails.length ? 1 : 0);
})();
