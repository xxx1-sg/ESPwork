#!/usr/bin/env node
/**
 * test_web_reminder.js —— 用打桩 DOM 实测前端「提醒偏好与用户纠错」（第 12 周，不需要浏览器）
 *
 * 直接加载真实的 web/app.js，用假 DOM + 假 fetch 驱动，断言页面**实际写进**
 * #rmPending / #rmKinds / #rmSummary / #rmRound / #rmCompareOut / #rmFeedback 的内容。
 *
 *   RW1 类型/待处理/汇总来自接口，不是前端编的
 *   RW2 待处理提醒提供 5 个动作按钮（确认/纠正/忽略/稍后/恢复默认）
 *   RW3 ★ 点动作 → POST /reminder/reminder/<id>/respond 带 action
 *   RW4 ★ 忽略后生效模式变「关闭」（来自后端 effective），前端不自己判断
 *   RW5 ★ 触发/重放同一事件：第一次 fired，重放 duplicate_event_replay（不重复提醒）
 *   RW6 前后对照渲染「修改前/修改后/交互增量」
 *   RW7 清除本轮偏好 → POST /reminder/round/clear
 *   RW8 配置版本渲染 + 回退 → POST /reminder/config/rollback
 *   RW9 多源扫描 → POST /reminder/context_scan
 *   RW10 源码级红线核对（显式五动作、不等于在线训练、无「准确率」）
 *
 * 运行: node tools/test_web_reminder.js
 */
"use strict";

const fs = require("fs");
const path = require("path");

const APP_JS = path.join(__dirname, "..", "web", "app.js");
const INDEX_HTML = path.join(__dirname, "..", "web", "index.html");
const APP_SRC = fs.readFileSync(APP_JS, "utf8");
const HTML_SRC = fs.readFileSync(INDEX_HTML, "utf8");

// ---------------------------------------------------------------------------
// 打桩：DOM
// ---------------------------------------------------------------------------
const els = {};
function makeElement(id) {
  const classes = new Set();
  const attrs = {};
  const el = {
    id, className: "", width: 0, height: 0, disabled: false, src: "", value: "", _text: "", _html: "",
    _listeners: {},
    classList: {
      add: (c) => classes.add(c),
      remove: (c) => classes.delete(c),
      contains: (c) => classes.has(c),
      toggle: (c, on) => (on === undefined ? (classes.has(c) ? classes.delete(c) : classes.add(c))
                                           : (on ? classes.add(c) : classes.delete(c))),
    },
    addEventListener: (ev, fn) => { (el._listeners[ev] = el._listeners[ev] || []).push(fn); },
    setAttribute: (k, v) => { attrs[k] = String(v); },
    getAttribute: (k) => (k in attrs ? attrs[k] : null),
    removeAttribute: (k) => { delete attrs[k]; },
    getContext: () => ctx,
    _classes: classes,
    querySelector: () => makeElement(id + "-child"),
    querySelectorAll: () => [],
  };
  Object.defineProperty(el, "textContent", { get() { return this._text; }, set(v) { this._text = v; } });
  Object.defineProperty(el, "innerHTML", { get() { return this._html; }, set(v) { this._html = v; } });
  Object.defineProperty(el, "clientWidth", { get() { return 1200; } });
  return el;
}
const ctx = new Proxy({}, { get: (t, p) => (p in t ? t[p] : () => {}), set: (t, p, v) => { t[p] = v; return true; } });

global.document = {
  getElementById: (id) => els[id] || (els[id] = makeElement(id)),
  body: { classList: { add: () => {}, remove: () => {}, contains: () => false } },
  addEventListener: () => {}, activeElement: null, hidden: false,
};
global.window = { devicePixelRatio: 1, addEventListener: () => {} };
global.location = { search: "", origin: "http://127.0.0.1:8000" };
let wallClock = 1_700_000_000_000;
global.Date.now = () => wallClock;
global.performance = { now: () => 1000 };
global.requestAnimationFrame = () => 1;
global.cancelAnimationFrame = () => {};
global.setTimeout = (fn, ms) => setImmediate(() => { wallClock += (ms || 0); fn(); });
const intervals = [];
global.setInterval = (fn, ms) => { intervals.push({ fn, ms }); return intervals.length; };
global.clearInterval = (h) => { if (h) intervals[h - 1] = null; };

for (const m of HTML_SRC.matchAll(/id="([A-Za-z0-9_]+)"[^>]*>([^<]*)</g)) {
  const stub = els[m[1]] || (els[m[1]] = makeElement(m[1]));
  if (stub) stub.textContent = m[2].trim();
}
["cameraPanel", "statePanel", "reminderPanel", "stateFollow", "rmRound", "rmCompareOut"]
  .forEach((id) => { if (els[id]) els[id].classList.add("hidden"); });

// ---------------------------------------------------------------------------
// 假后端
// ---------------------------------------------------------------------------
const calls = [];
const DEV = "esp32s3eye-1C704C";
const T0 = "2026-11-27T01:00:00.000Z";

function jsonResponse(status, body) {
  return { status, text: async () => JSON.stringify(body) };
}

const KINDS = [
  { kind: "location_stale", label: "位置过期 / 未取得有效位置", source: "gnss" },
  { kind: "motion_stale", label: "运动数据过期", source: "motion" },
  { kind: "network_location_conflict", label: "网络在线但位置未更新", source: "gnss+network" },
  { kind: "vision_unusable", label: "画面不可用（疑似遮挡·模型推断）", source: "vision" },
];

let kindsResp = { ok: true, kinds: KINDS, actions: [
  { action: "confirm", label: "确认" }, { action: "correct", label: "纠正" },
  { action: "ignore", label: "忽略" }, { action: "later", label: "稍后" },
  { action: "restore_default", label: "恢复默认" }],
  disclaimer: "保存用户反馈只是显式规则的调整，不等于在线训练，也不代表自动学习成功。" };

function eff(mode, scope) { return { mode: mode, scope: scope || "default", base_mode: "on" }; }
let roundResp = { ok: true, device_id: DEV, round_prefs: {}, config_version: 0,
  items: KINDS.map((k) => ({ kind: k.kind, label: k.label, round: null, effective: eff("on") })) };
let configResp = { ok: true, device_id: DEV, config_version: 0,
  config: { location_stale: "on", motion_stale: "on", network_location_conflict: "on", vision_unusable: "on" } };
let remindersResp = { ok: true, count: 1, reminders: [
  { reminder_id: "rmd_1", kind: "location_stale", title: "位置过期 / 未取得有效位置",
    question: "最近没有可用的当前位置。要不要现在重新定位一次？", status: "pending", source_kind: "simulated" }] };
let summaryResp = { ok: true, device_id: DEV, total_reminders: 1, by_status: { pending: 1 }, by_kind: { location_stale: 1 },
  pending: remindersResp.reminders, interaction_delta: 2, feedback_count: 1, events_total: 3,
  disclaimer: "保存用户反馈只是显式规则的调整，不等于在线训练，也不代表自动学习成功。" };
let feedbackResp = { ok: true, count: 1, feedback: [
  { action: "ignore", scope: "round", kind: "location_stale", text: "", created_at_utc: T0 }] };
let eventResp = { ok: true, fired: true, device_id: DEV, kind: "location_stale", event_key: "e1",
  decision: { fired: true, reason: "triggered" }, reminder: remindersResp.reminders[0] };
let eventRespDup = { ok: true, fired: false, device_id: DEV, kind: "location_stale", event_key: "e1",
  decision: { fired: false, reason: "duplicate_event_replay" }, reminder: null };
let respondResp = { ok: true, reminder: Object.assign({}, remindersResp.reminders[0], { status: "ignored" }),
  pref_effect: { changed: true, kind: "location_stale", mode: "off", scope: "round" },
  effective: eff("off", "round"), config_version: 0, note: "已忽略：本轮不再提醒该类型，冷却 300 秒。 保存反馈不等于在线训练。" };
let clearResp = { ok: true, device_id: DEV, removed: 1, cooldown_cleared: 1,
  round_after: {}, note: "已清除本轮偏好（1 项）并解除冷却（1 条），回到默认配置。" };
let versionsResp = { ok: true, device_id: DEV, count: 2, versions: [
  { version: 2, action: "set", reason: "显式设置默认偏好", created_at_utc: T0, config: {} },
  { version: 1, action: "set", reason: "显式设置默认偏好", created_at_utc: T0, config: {} }] };
let rollbackResp = { ok: true, device_id: DEV, rolled_back_to: 1, new_version: 3, config: {}, note: "回退成功。" };
let compareResp = { ok: true, device_id: DEV, kind: "location_stale", mode: "on",
  plan: { distinct_events: 3, replays_each: 3, occurrences: 9 },
  before: { fired: 9, duplicate_reminders: 6, task_result: "每发生一次就提醒一次：共 9 次，其中重复 6 次。" },
  after: { fired: 3, duplicate_reminders: 0, suppressed: 6, task_result: "去重+偏好生效。" },
  duplicate_reminder_reduction: 6, interaction_delta: 6 };
let scanResp = { ok: true, device_id: DEV, events_generated: 4, fired: 4, suppressed: 0,
  results: [{ kind: "network_location_conflict", fired: true, reason: "triggered" }],
  multi_source_increment: { sources: ["gnss", "vision", "network"] } };

global.fetch = async (url, opts) => {
  const u = String(url);
  const method = (opts && opts.method) || "GET";
  calls.push({ url: u, method, body: opts && opts.body });

  if (u.includes("/api/v1/reminder/reminder/") && u.includes("/respond")) return jsonResponse(200, respondResp);
  if (u.includes("/api/v1/reminder/round/clear")) return jsonResponse(200, clearResp);
  if (u.includes("/api/v1/reminder/config/versions")) return jsonResponse(200, versionsResp);
  if (u.includes("/api/v1/reminder/config/rollback")) return jsonResponse(200, rollbackResp);
  if (u.includes("/api/v1/reminder/config")) return jsonResponse(200, configResp);
  if (u.includes("/api/v1/reminder/compare")) return jsonResponse(200, compareResp);
  if (u.includes("/api/v1/reminder/context_scan")) return jsonResponse(200, scanResp);
  if (u.includes("/api/v1/reminder/event")) return jsonResponse(200, eventResp);
  if (u.includes("/api/v1/reminder/round")) return jsonResponse(200, roundResp);
  if (u.includes("/api/v1/reminder/summary")) return jsonResponse(200, summaryResp);
  if (u.includes("/api/v1/reminder/reminders")) return jsonResponse(200, remindersResp);
  if (u.includes("/api/v1/reminder/feedback")) return jsonResponse(200, feedbackResp);
  if (u.includes("/api/v1/reminder/kinds")) return jsonResponse(200, kindsResp);

  // 既有端点（启动时）
  if (u.includes("/api/v1/devices")) return jsonResponse(200, { ok: true, devices: [
    { device_id: DEV, n: 10, last_seen: T0, model: "QMA6100P", last_status: "online" }] });
  if (u.includes("/api/v1/records")) return jsonResponse(200, { ok: true, count: 0, records: [] });
  if (u.includes("/api/v1/latest")) return jsonResponse(404, { ok: false, error: "无记录" });
  if (u.includes("/api/v1/stats")) return jsonResponse(200, { ok: true });
  if (u.includes("/api/v1/voice/health")) return jsonResponse(200, { ok: true });
  if (u.includes("/api/v1/cam/status")) return jsonResponse(200, { ok: true, devices_with_frames: [] });
  return jsonResponse(404, { ok: false, error: "not found" });
};

// ---------------------------------------------------------------------------
// 执行 app.js
// ---------------------------------------------------------------------------
new Function(APP_SRC)();

const fails = [];
const checks = [0];
function check(name, cond, detail) {
  checks[0]++;
  console.log((cond ? "  ✔ " : "  ✘ ") + name + (detail ? "  " + detail : ""));
  if (!cond) fails.push(name);
}
const sleep = (ms) => new Promise((r) => setImmediate(r));
async function flush() { for (let i = 0; i < 80; i++) await sleep(0); }
function postedBody(sub) {
  const c = calls.filter((x) => x.method === "POST" && String(x.url).includes(sub)).pop();
  if (!c) return null;
  try { return JSON.parse(c.body); } catch (e) { return null; }
}

(async function main() {
  console.log("=".repeat(80));
  console.log("前端「提醒偏好与用户纠错」自检（打桩 DOM，不需要浏览器）");
  console.log("=".repeat(80));

  for (let i = 0; i < 20; i++) await flush();
  const devSel = els.deviceSelect;
  if (devSel && devSel._listeners && devSel._listeners.change) {
    devSel._listeners.change.forEach((fn) => fn({ target: { value: DEV } }));
  }
  await flush();
  check("RW0 暴露提醒调试入口", !!(global.window.__reminderDebug
    && typeof global.window.__reminderDebug.refresh === "function"));

  // =========================================================================
  console.log("\n[RW1] 类型/待处理/汇总来自接口");
  // =========================================================================
  await global.window.__reminderDebug.refresh();
  for (let i = 0; i < 40; i++) await flush();
  check("RW1.1 渲染 4 类提醒类型", (String(els.rmKinds.innerHTML).match(/rm-kind/g) || []).length === 4,
    String(els.rmKinds.innerHTML).slice(0, 120));
  check("RW1.2 类型卡片含生效模式（on/开启）", String(els.rmKinds.innerHTML).includes("开启"),
    String(els.rmKinds.innerHTML).slice(0, 160));
  check("RW1.3 待处理提醒渲染出问题文案", String(els.rmPending.innerHTML).includes("重新定位"),
    String(els.rmPending.innerHTML).slice(0, 160));
  check("RW1.4 汇总显示交互增量（已抑制打扰）", String(els.rmSummary.textContent).includes("已抑制打扰"),
    els.rmSummary.textContent);

  // =========================================================================
  console.log("\n[RW2] 待处理提醒提供 5 个动作按钮");
  // =========================================================================
  const pendingHtml = String(els.rmPending.innerHTML);
  ["confirm", "correct", "ignore", "later", "restore_default"].forEach((a) => {
    check("RW2." + a + " 按钮存在", pendingHtml.includes('data-act="' + a + '"'));
  });

  // =========================================================================
  console.log("\n[RW3] ★ 点动作 → POST /respond 带 action");
  // =========================================================================
  const pendEl = els.rmPending;
  const fakeBtn = { getAttribute: (k) => (k === "data-rid" ? "rmd_1" : (k === "data-act" ? "ignore" : null)) };
  (pendEl._listeners.click || []).forEach((fn) => fn({ target: fakeBtn }));
  for (let i = 0; i < 40; i++) await flush();
  const rb = postedBody("/api/v1/reminder/reminder/rmd_1/respond");
  check("RW3.1 真的 POST 到该提醒的 /respond", !!rb);
  check("RW3.2 ★ 携带 action=ignore", rb && rb.action === "ignore", rb && rb.action);

  // =========================================================================
  console.log("\n[RW4] ★ 忽略后生效模式变「关闭」（来自后端 effective）");
  // =========================================================================
  roundResp = { ok: true, device_id: DEV,
    round_prefs: { location_stale: { mode: "off", set_by: "user" } }, config_version: 0,
    items: KINDS.map((k) => ({ kind: k.kind, label: k.label, round: null,
      effective: k.kind === "location_stale" ? eff("off", "round") : eff("on") })) };
  remindersResp = { ok: true, count: 0, reminders: [] };
  summaryResp.pending = []; summaryResp.by_status = {}; summaryResp.total_reminders = 0; summaryResp.interaction_delta = 3;
  await global.window.__reminderDebug.refresh();
  for (let i = 0; i < 40; i++) await flush();
  check("RW4.1 关闭类型显示「关闭」徽标", String(els.rmKinds.innerHTML).includes("关闭"),
    String(els.rmKinds.innerHTML).slice(0, 160));
  check("RW4.2 关闭来源标注「本轮设置」", String(els.rmKinds.innerHTML).includes("本轮设置"),
    String(els.rmKinds.innerHTML).slice(0, 200));
  check("RW4.3 无待处理时给出空态提示", String(els.rmPending.innerHTML).includes("没有待处理提醒"),
    String(els.rmPending.innerHTML).slice(0, 120));

  // =========================================================================
  console.log("\n[RW5] ★ 触发/重放同一事件：第一次 fired，重放 duplicate_event_replay");
  // =========================================================================
  els.rmKindSelect.value = "location_stale";
  els.rmEventKey.value = "e1";
  eventResp = { ok: true, fired: true, kind: "location_stale", event_key: "e1",
    decision: { fired: true, reason: "triggered" } };
  const first = await global.window.__reminderDebug.ingest(false);
  for (let i = 0; i < 20; i++) await flush();
  check("RW5.1 首次触发 fired=true", !!(first && first.fired));
  const evBody = postedBody("/api/v1/reminder/event");
  check("RW5.2 ★ POST /reminder/event 带 device/kind/event_key/simulated",
    evBody && evBody.device_id === DEV && evBody.kind === "location_stale"
      && evBody.event_key === "e1" && evBody.simulated === true, evBody);
  eventResp = eventRespDup;
  const second = await global.window.__reminderDebug.ingest(true);
  for (let i = 0; i < 20; i++) await flush();
  check("RW5.3 ★ 重放同一事件 → 不重复提醒", !!(second && second.fired === false
    && second.decision && second.decision.reason === "duplicate_event_replay"),
    second && second.decision);
  check("RW5.4 界面提示不重复提醒", String(els.toolHint.textContent).includes("未重复提醒"),
    els.toolHint.textContent);

  // =========================================================================
  console.log("\n[RW6] 前后对照渲染「修改前/修改后/交互增量」");
  // =========================================================================
  els.rmCmpCount.value = "3";
  await global.window.__reminderDebug.compare();
  for (let i = 0; i < 30; i++) await flush();
  const cmp = String(els.rmCompareOut.innerHTML);
  check("RW6.1 渲染「修改前」提醒 9 次", cmp.includes("修改前") && cmp.includes("9"), cmp.slice(0, 200));
  check("RW6.2 渲染「修改后」提醒 3 次、抑制 6 次", cmp.includes("修改后") && cmp.includes("抑制 6"), cmp.slice(0, 240));
  check("RW6.3 渲染「交互增量」", cmp.includes("交互增量"), cmp.slice(0, 240));

  // =========================================================================
  console.log("\n[RW7] 清除本轮偏好 → POST /reminder/round/clear");
  // =========================================================================
  await global.window.__reminderDebug.clearRound();
  for (let i = 0; i < 30; i++) await flush();
  const cb = postedBody("/api/v1/reminder/round/clear");
  check("RW7.1 ★ POST /round/clear 带 device_id", cb && cb.device_id === DEV, cb);
  check("RW7.2 页面提示已清除本轮偏好", String(els.rmRound.textContent).includes("清除本轮偏好"),
    els.rmRound.textContent);

  // =========================================================================
  console.log("\n[RW8] 配置版本 + 回退");
  // =========================================================================
  await global.window.__reminderDebug.versions();
  for (let i = 0; i < 30; i++) await flush();
  check("RW8.1 渲染配置版本（含回退按钮 data-rb）",
    String(els.rmRound.innerHTML).includes("配置版本") && String(els.rmRound.innerHTML).includes("data-rb"),
    String(els.rmRound.innerHTML).slice(0, 200));
  const rbBtn = { getAttribute: (k) => (k === "data-rb" ? "1" : null) };
  (els.rmRound._listeners.click || []).forEach((fn) => fn({ target: rbBtn }));
  for (let i = 0; i < 30; i++) await flush();
  const rollBody = postedBody("/api/v1/reminder/config/rollback");
  check("RW8.2 ★ 点回退 → POST /config/rollback 带 version=1", rollBody && rollBody.version === 1, rollBody);

  // =========================================================================
  console.log("\n[RW9] 多源扫描 → POST /reminder/context_scan");
  // =========================================================================
  const scan = await global.window.__reminderDebug.scanContext();
  for (let i = 0; i < 30; i++) await flush();
  const sb = postedBody("/api/v1/reminder/context_scan");
  check("RW9.1 ★ POST /context_scan 带 device_id", sb && sb.device_id === DEV, sb);
  check("RW9.2 扫描结果含多源交互增量", !!(scan && scan.multi_source_increment), scan && scan.multi_source_increment);

  // =========================================================================
  console.log("\n[RW10] 源码级红线核对");
  // =========================================================================
  check("RW10.1 页面含提醒偏好面板与区域",
    HTML_SRC.includes("reminderPanel") && HTML_SRC.includes("btnReminder")
      && HTML_SRC.includes("rmPending") && HTML_SRC.includes("rmKinds")
      && HTML_SRC.includes("rmCompareOut"));
  check("RW10.2 ★ 五类有限反馈动作齐全（源码）",
    ["confirm", "correct", "ignore", "later", "restore_default"].every((a) => APP_SRC.includes('"' + a + '"')));
  check("RW10.3 ★ 页面明说「不等于在线训练」", HTML_SRC.includes("不是在线训练")
    || HTML_SRC.includes("不等于在线训练") || APP_SRC.includes("不等于在线训练"));
  check("RW10.4 ★ 状态来自后端字段（decision.reason / effective），前端不自己判断",
    /decision\.reason/.test(APP_SRC) && /effective/.test(APP_SRC));
  check("RW10.5 前端调用提醒接口族", /api\/v1\/reminder\//.test(APP_SRC));
  check("RW10.6 页面不含「准确率」", !/准确率/.test(APP_SRC));
  check("RW10.7 展示后端 disclaimer（不在前端编造训练结论）", /disclaimer/.test(APP_SRC));

  console.log("\n" + "=".repeat(80));
  console.log("=== " + (fails.length ? "失败 " + fails.length + " 项: " + fails.join(" | ")
                                   : "全部通过") + "（" + checks[0] + " 项断言）===");
  if (fails.length) process.exit(1);
})();
