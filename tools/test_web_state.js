#!/usr/bin/env node
/**
 * test_web_state.js —— 用打桩 DOM 实测前端「多源状态 + 交互上下文」（第 10/11 周，不需要浏览器）
 *
 * 直接加载真实的 web/app.js，用假 DOM + 假 fetch 驱动，断言页面**实际写进**
 * #stateSources / #stateReply / #stateKnown / #statePending / #stateConflicts 的内容。
 *
 *   SW1 各来源独立渲染：状态徽标与数据年龄来自接口，不是前端编的
 *   SW2 ★ 陈旧/失败不显示成当前值；user_hint 原样展示（不写"设备故障"结论）
 *   SW3 无硬件回放：POST /sources/replay 且 source_kind=replay
 *   SW4 ★ 回答来自后端 reply.text；追问来自 follow_up_question
 *   SW5 ★ 遮挡/模型推断不被说成危险（前端不拼"危险"结论，原样渲染）
 *   SW6 待确认项可回答 → POST /context/answer 带 pending_key
 *   SW7 三层对照渲染（原始观测/派生状态/交互决策）
 *   SW8 源码级红线核对
 *
 * 运行: node tools/test_web_state.js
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
els.cameraPanel && els.cameraPanel.classList.add("hidden");
els.statePanel && els.statePanel.classList.add("hidden");
els.stateFollow && els.stateFollow.classList.add("hidden");

// ---------------------------------------------------------------------------
// 假后端
// ---------------------------------------------------------------------------
const calls = [];
const DEV = "esp32s3eye-1C704C";
const T0 = "2026-11-27T01:00:00.000Z";

function jsonResponse(status, body) {
  return { status, text: async () => JSON.stringify(body) };
}

function srcState(over) {
  return Object.assign({
    label: "—", kind: "x", evidence_kind: "observation", ttl_s: 60,
    observation_count: 1, success_count: 1, backfilled_count: 0, out_of_order_count: 0,
    status: "success", is_current: true, current_value: {}, data_age_ms: 1200,
    latest_attempt: { source_kind: "live", event: "fix" },
    last_success: null, user_hint: "当前有效（最近一次观测在 1.2 秒前）。",
  }, over || {});
}

let stateResp = {
  ok: true, state: {
    device_id: DEV, as_of_utc: T0, order: ["gnss", "motion", "network", "vision"],
    sources: {
      gnss: srcState({ label: "定位（GNSS）", kind: "position", ttl_s: 60 }),
      motion: srcState({ label: "运动（IMU）", kind: "motion", ttl_s: 6 }),
      network: srcState({ label: "网络", kind: "network", ttl_s: 90 }),
      vision: srcState({ label: "画面可用性（视觉·模型推断）", kind: "usability",
                         evidence_kind: "model_inference", ttl_s: 120 }),
    },
    overall: { current: ["gnss", "motion", "network", "vision"], stale: [], failed: [], missing: [],
               current_count: 4, total_sources: 4,
               note: "共 4 个来源：当前可用 4 个，陈旧 0 个，本次失败 0 个，未尝试 0 个。" },
  },
};

let replayResp = { ok: true, count: 4, observations: [], errors: [], source_kind: "replay" };

let contextResp = {
  ok: true, rules_version: "ctx_rules_v1", as_of_utc: T0,
  reply: { intent: "location", kind: "observation",
           text: "最近一次有效位置：lat=31.230416, lon=121.473701（观测于 1 秒前，来源 GNSS 观测）。",
           evidence: [{ source: "gnss", rule_id: "R10.location_current", rule_version: "ctx_rules_v1",
                        evidence_kind: "observation", observed_at_utc: T0, data_age_ms: 1000 }] },
  follow_up_question: null,
  context: {
    known_facts: [
      { key: "location", label: "当前位置", status: "known",
        value: { lat: 31.230416, lon: 121.473701 },
        note: "GNSS 最近一次有效解在 60 秒有效期内。",
        evidence: { source: "gnss", rule_id: "R10.location_current", rule_version: "ctx_rules_v1",
                    evidence_kind: "observation", observed_at_utc: T0, data_age_ms: 1000 } },
    ],
    pending: [], conflicts: [], unknown: [], derived: [],
  },
  layers: {
    observations: [{ source: "gnss", event: "fix", observed_at_utc: T0, received_at_utc: T0, backfilled: false }],
    derived: [{ label: "当前位置", status: "known", value: { lat: 31.230416, lon: 121.473701 } }],
    decisions: {},
  },
};

let answerResp = { ok: true, recorded: { pending_key: "location", action: "ack" }, note: "已记录你的回答。" };

global.fetch = async (url, opts) => {
  const u = String(url);
  const method = (opts && opts.method) || "GET";
  calls.push({ url: u, method, body: opts && opts.body });

  if (u.includes("/api/v1/context/answer")) return jsonResponse(200, answerResp);
  if (u.includes("/api/v1/sources/replay")) return jsonResponse(201, replayResp);
  if (u.includes("/api/v1/sources/state")) return jsonResponse(200, stateResp);
  if (u.includes("/api/v1/context")) return jsonResponse(200, contextResp);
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
async function flush() { for (let i = 0; i < 60; i++) await sleep(0); }
function postedBody(sub) {
  const c = calls.filter((x) => x.method === "POST" && String(x.url).includes(sub)).pop();
  if (!c) return null;
  try { return JSON.parse(c.body); } catch (e) { return null; }
}

(async function main() {
  console.log("=".repeat(80));
  console.log("前端「多源状态 + 交互上下文」自检（打桩 DOM，不需要浏览器）");
  console.log("=".repeat(80));

  // 选定设备：触发顶部设备下拉 change
  for (let i = 0; i < 20; i++) await flush();
  const devSel = els.deviceSelect;
  if (devSel && devSel._listeners && devSel._listeners.change) {
    devSel._listeners.change.forEach((fn) => fn({ target: { value: DEV } }));
  }
  await flush();
  check("SW0 选定设备后可读状态（camDeviceId 有值）",
    global.window.__stateDebug && typeof global.window.__stateDebug.refresh === "function");

  // =========================================================================
  console.log("\n[SW1] 各来源独立渲染：状态徽标 + 数据年龄来自接口");
  // =========================================================================
  await global.window.__stateDebug.refresh();
  for (let i = 0; i < 30; i++) await flush();
  const sh = String(els.stateSources.innerHTML);
  check("SW1.1 渲染 4 个来源卡片", (sh.match(/class="state-src"/g) || []).length === 4,
    (sh.match(/class="state-src"/g) || []).length);
  check("SW1.2 文案含「数据年龄」", sh.includes("数据年龄"), sh.slice(0, 120));
  check("SW1.3 文案含「当前有效」", sh.includes("当前有效"));
  check("SW1.4 文案含各来源标签（定位/运动/网络/画面）",
    sh.includes("定位") && sh.includes("运动") && sh.includes("网络") && sh.includes("画面"));
  check("SW1.5 汇总来自接口 overall.note", String(els.stateSummary.textContent).includes("共 4 个来源"),
    els.stateSummary.textContent);

  // =========================================================================
  console.log("\n[SW2] ★ 陈旧/失败不显示成当前值；user_hint 原样展示");
  // =========================================================================
  stateResp = { ok: true, state: {
    device_id: DEV, as_of_utc: T0, order: ["gnss", "motion", "network", "vision"],
    sources: {
      gnss: srcState({ label: "定位（GNSS）", status: "stale", is_current: false, current_value: null,
        data_age_ms: 65000, last_success: { value: { lat: 22, lon: 114 }, age_ms: 65000 },
        user_hint: "定位（GNSS）：只有陈旧坐标（最近一次有效位置在 1.1 分钟前），**不代表当前位置**。" }),
      motion: srcState({ label: "运动（IMU）", status: "failed", is_current: false, current_value: null,
        data_age_ms: 500, user_hint: "运动（IMU）：最近一次上报为传感器错误。" }),
      network: srcState({ label: "网络", ttl_s: 90 }),
      vision: srcState({ label: "画面可用性（视觉·模型推断）", evidence_kind: "model_inference", ttl_s: 120 }),
    },
    overall: { current: ["network", "vision"], stale: ["gnss"], failed: ["motion"], missing: [],
               current_count: 2, total_sources: 4, note: "共 4 个来源：当前可用 2 个，陈旧 1 个，本次失败 1 个，未尝试 0 个。" },
  } };
  await global.window.__stateDebug.refresh();
  for (let i = 0; i < 30; i++) await flush();
  const sh2 = String(els.stateSources.innerHTML);
  check("SW2.1 陈旧来源显示「陈旧」徽标", sh2.includes("陈旧"));
  check("SW2.2 失败来源显示「本次失败」徽标", sh2.includes("本次失败"));
  check("SW2.3 ★ 陈旧提示原样展示（不代表当前位置）", sh2.includes("不代表当前位置"), sh2.slice(0, 200));
  check("SW2.4 数据年龄按原观测时间渲染（1.1 分钟前）", sh2.includes("1.1 分钟前"), sh2.slice(0, 200));

  // =========================================================================
  console.log("\n[SW3] 无硬件回放：POST /sources/replay 且 source_kind=replay");
  // =========================================================================
  stateResp = { ok: true, state: {
    device_id: DEV, as_of_utc: T0, order: ["gnss", "motion", "network", "vision"],
    sources: {
      gnss: srcState({ label: "定位（GNSS）", status: "failed", is_current: false, current_value: null,
        data_age_ms: 200, latest_attempt: { source_kind: "replay", event: "no_fix" },
        user_hint: "定位（GNSS）：本次尝试未取得有效解（no_fix）——这不等于设备故障，当前没有位置。" }),
      motion: srcState({ label: "运动（IMU）" }),
      network: srcState({ label: "网络", ttl_s: 90 }),
      vision: srcState({ label: "画面可用性（视觉·模型推断）", evidence_kind: "model_inference", ttl_s: 120 }),
    },
    overall: { current: ["motion", "network", "vision"], stale: [], failed: ["gnss"], missing: [],
               current_count: 3, total_sources: 4, note: "共 4 个来源：当前可用 3 个，本次失败 1 个。" },
  } };
  await global.window.__stateDebug.inject("nofix");
  for (let i = 0; i < 40; i++) await flush();
  const rb = postedBody("/api/v1/sources/replay");
  check("SW3.1 真的 POST /api/v1/sources/replay", !!rb);
  check("SW3.2 ★ source_kind=replay（明确来源，非真实证据）", rb && rb.source_kind === "replay", rb && rb.source_kind);
  check("SW3.3 回放含 gnss no_fix 与 network heartbeat",
    rb && rb.items.some((x) => x.source === "gnss" && x.event === "no_fix")
      && rb.items.some((x) => x.source === "network"),
    rb && rb.items.map((x) => x.source + ":" + x.event));

  // =========================================================================
  console.log("\n[SW4] ★ 回答来自后端 reply.text；追问来自 follow_up_question");
  // =========================================================================
  contextResp = {
    ok: true, rules_version: "ctx_rules_v1", as_of_utc: T0,
    reply: { intent: "location", kind: "unknown",
             text: "无法给出当前位置：最近一次有效位置在 1.1 分钟前（已超过有效期），只是历史参考，不代表当前位置。",
             evidence: [] },
    follow_up_question: "当前位置已过期（最近有效位置在 1.1 分钟前）。要不要现在重新定位一次？",
    context: {
      known_facts: [{ key: "online", label: "网络在线", status: "known", value: { online: true },
        note: "网络最近一次事件在有效期内。",
        evidence: { source: "network", rule_id: "R30.network_online", rule_version: "ctx_rules_v1",
                    evidence_kind: "observation", observed_at_utc: T0, data_age_ms: 800 } }],
      pending: [{ key: "location", severity: "high", kind: "stale", reason: "stale_position_not_current",
                  question: "当前位置已过期（最近有效位置在 1.1 分钟前）。要不要现在重新定位一次？" }],
      conflicts: [{ key: "network_online_location_stale", severity: "high",
                    description: "网络在线，但位置未更新（最近位置已超出有效期）。" }],
      unknown: [], derived: [],
    },
    layers: { observations: [], derived: [], decisions: {} },
  };
  els.stateQInput.value = "现在在哪？";
  await global.window.__stateDebug.build();
  for (let i = 0; i < 30; i++) await flush();
  check("SW4.1 ★ 回答文本等于后端 reply.text",
    String(els.stateReply.textContent).includes("无法给出当前位置")
    && String(els.stateReply.textContent).includes("不代表当前位置"), els.stateReply.textContent);
  check("SW4.2 追问来自 follow_up_question（显示且可见）",
    String(els.stateFollow.textContent).includes("重新定位") && !els.stateFollow.classList.contains("hidden"),
    els.stateFollow.textContent);
  check("SW4.3 已知事实渲染出证据来源与规则版本",
    String(els.stateKnown.innerHTML).includes("R30.network_online")
    && String(els.stateKnown.innerHTML).includes("ctx_rules_v1"), els.stateKnown.innerHTML.slice(0, 160));
  check("SW4.4 冲突渲染出来", String(els.stateConflicts.innerHTML).includes("网络在线，但位置未更新"));

  // =========================================================================
  console.log("\n[SW5] ★ 遮挡/模型推断不被说成危险（原样渲染后端文案）");
  // =========================================================================
  contextResp = {
    ok: true, rules_version: "ctx_rules_v1", as_of_utc: T0,
    reply: { intent: "danger", kind: "unknown",
             text: "不能用现有证据判断是否危险。画面不可用（疑似遮挡）只表示这张图看不清，不等于存在危险。而且画面可用性只是模型推断，不是对危险的观测。",
             evidence: [] },
    follow_up_question: "要不要重新采集一张画面，或请现场人员确认？",
    context: {
      known_facts: [{ key: "usability", label: "画面可用性（模型推断）", status: "known",
        value: { usability: "occluded", evidence_kind: "model_inference" },
        note: "视觉可用性 = occluded（模型推断）。画面不可用只表示看不清，不等于存在危险。",
        evidence: { source: "vision", rule_id: "R40.vision_usability", rule_version: "ctx_rules_v1",
                    evidence_kind: "model_inference", observed_at_utc: T0, data_age_ms: 300 } }],
      pending: [], conflicts: [], unknown: [], derived: [],
    },
    layers: { observations: [], derived: [], decisions: {} },
  };
  els.stateQInput.value = "现在危险吗？";
  await global.window.__stateDebug.build();
  for (let i = 0; i < 30; i++) await flush();
  const dfRep = String(els.stateReply.textContent);
  check("SW5.1 ★ 回答明确'不能用现有证据判断是否危险'", dfRep.includes("不能用现有证据判断是否危险"), dfRep);
  check("SW5.2 ★ 回答明确'不等于存在危险'", dfRep.includes("不等于存在危险"), dfRep);
  check("SW5.3 ★ 回答点明'模型推断'", dfRep.includes("模型推断"), dfRep);
  check("SW5.4 已知事实把视觉标成'模型推断'",
    String(els.stateKnown.innerHTML).includes("模型推断"), els.stateKnown.innerHTML.slice(0, 160));

  // =========================================================================
  console.log("\n[SW6] 待确认项可回答 → POST /context/answer 带 pending_key");
  // =========================================================================
  contextResp.context.pending = [{ key: "location", severity: "high", kind: "stale",
    reason: "stale_position_not_current", question: "要不要重新定位？" }];
  await global.window.__stateDebug.build();
  for (let i = 0; i < 20; i++) await flush();
  check("SW6.1 待确认渲染出「记录我的回答」按钮",
    String(els.statePending.innerHTML).includes('data-pkey="location"'), els.statePending.innerHTML.slice(0, 160));
  const pend = els.statePending;
  const btn = { getAttribute: (k) => (k === "data-pkey" ? "location" : null) };
  (pend._listeners.click || []).forEach((fn) => fn({ target: btn }));
  for (let i = 0; i < 30; i++) await flush();
  const ab = postedBody("/api/v1/context/answer");
  check("SW6.2 ★ POST /context/answer 带 pending_key=location", ab && ab.pending_key === "location", ab);

  // =========================================================================
  console.log("\n[SW7] 三层对照渲染");
  // =========================================================================
  contextResp.layers = {
    observations: [{ source: "gnss", event: "fix", observed_at_utc: T0, received_at_utc: T0, backfilled: true }],
    derived: [{ label: "当前位置", status: "known", value: { lat: 1.2, lon: 3.4 } }],
    decisions: { known_facts: [{}], pending: [], conflicts: [] },
  };
  await global.window.__stateDebug.build();
  for (let i = 0; i < 20; i++) await flush();
  const ly = String(els.stateLayers.innerHTML);
  check("SW7.1 三层标题齐全（原始观测/派生状态/交互决策）",
    ly.includes("原始观测") && ly.includes("派生状态") && ly.includes("交互决策"), ly.slice(0, 160));
  check("SW7.2 补传观测标注「补传」", ly.includes("补传"), ly.slice(0, 200));

  // =========================================================================
  console.log("\n[SW8] 源码级红线核对");
  // =========================================================================
  check("SW8.1 页面含多源状态面板与上下文区", HTML_SRC.includes("statePanel")
    && HTML_SRC.includes("stateSources") && HTML_SRC.includes("stateReply")
    && HTML_SRC.includes("statePending"));
  check("SW8.2 ★ 回答文本来自后端 reply.text（前端不自己编结论）", /reply\.text/.test(APP_SRC));
  check("SW8.3 ★ 追问来自 follow_up_question", /follow_up_question/.test(APP_SRC));
  check("SW8.4 ★ 状态与提示来自后端字段（data_age_ms / user_hint）",
    /data_age_ms/.test(APP_SRC) && /user_hint/.test(APP_SRC));
  check("SW8.5 ★ 前端区分「模型推断」（evidence_kind=model_inference）",
    /model_inference/.test(APP_SRC) && /模型推断/.test(APP_SRC));
  check("SW8.6 页面不含「准确率」", !/准确率/.test(APP_SRC));
  check("SW8.7 无硬件回放走 source_kind=replay", /source_kind:\s*"replay"/.test(APP_SRC));
  check("SW8.8 调试入口暴露 refresh/build/inject/answer",
    !!(global.window.__stateDebug && global.window.__stateDebug.refresh
       && global.window.__stateDebug.build && global.window.__stateDebug.inject
       && global.window.__stateDebug.answer));

  console.log("\n" + "=".repeat(80));
  console.log("=== " + (fails.length ? "失败 " + fails.length + " 项: " + fails.join(" | ")
                                   : "全部通过") + "（" + checks[0] + " 项断言）===");
  if (fails.length) process.exit(1);
})();
