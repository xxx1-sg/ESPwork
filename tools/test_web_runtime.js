#!/usr/bin/env node
/**
 * test_web_runtime.js —— 用打桩 DOM 实测前端「运行位置 / 目标端推理 / 本地vs联网」（第 13 周）
 *
 * 直接加载真实的 web/app.js，用假 DOM + 假 fetch 驱动，断言页面**实际写进**
 * #rtSummary / #rtInventory / #rtCapTable / #rtIntegrations / #rtInferOut / #rtReplyOut 的内容。
 *
 *   RT0 暴露运行位置调试入口
 *   RT1 运行位置清单：五个运行位置、能力卡片来自接口
 *   RT2 本地/联网能力表：含本地基础与联网增强，联网行有本地替代
 *   RT3 ★ 接入一次目标端推理 → POST /runtime/target_infer（use_latest_frame）
 *   RT4 ★ 断开外网（模拟）→ POST /runtime/connectivity {mode:offline_simulated}
 *   RT5 本地基础反馈 → POST /runtime/local_reply，渲染本地回答
 *   RT6 ★ 联网增强不可用 → 明确提示 + 本地基础反馈（不是假装成功）
 *   RT7 接入记录：目标端(edge_host) 与 本机进程内(server_inprocess) 分开标注
 *   RT8 源码级红线：运行位置不混、无「准确率」、目标设备验收待补
 *
 * 运行: node tools/test_web_runtime.js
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
["cameraPanel", "statePanel", "reminderPanel", "runtimePanel", "stateFollow", "rmRound", "rmCompareOut"]
  .forEach((id) => { if (els[id]) els[id].classList.add("hidden"); });

// ---------------------------------------------------------------------------
// 假后端
// ---------------------------------------------------------------------------
const calls = [];
const DEV = "esp32s3eye-1C704C";
const T0 = "2026-12-04T01:00:00.000Z";
function jsonResponse(status, body) { return { status, text: async () => JSON.stringify(body) }; }

const inventoryResp = {
  ok: true, generated_at_utc: T0,
  connectivity: { mode: "online", simulated_offline: false, external_network_available: true },
  edge_service: { available: true, url: "http://127.0.0.1:8014", runtime_location: "near_end_edge_host" },
  locations: [
    { location: "device", location_label: "设备端（ESP32-S3-EYE）", capabilities: [
      { capability_id: "device.help_local_feedback", name: "按键求助 → 蜂鸣 / LED 本地反馈",
        status: "available_local", category_label: "本地基础", requires_external_network: false,
        offline_label: "仍可用", detail: "板端蜂鸣与 LED，不调用任何网络函数",
        evidence: "firmware/src/feedback.c", evidence_present: true }] },
    { location: "near_end_edge_host", location_label: "近端边缘主机（本机 PC）", capabilities: [
      { capability_id: "edge.vision_inference", name: "目标端视觉推理（教师基线）",
        status: "available_local", category_label: "本地基础", requires_external_network: false,
        offline_label: "仍可用", detail: "经 /infer 运行真实模型，回环调用",
        evidence: "backend/vision_model.py", evidence_present: true }] },
    { location: "server", location_label: "本机后端（服务器角色，127.0.0.1）", capabilities: [
      { capability_id: "server.storage", name: "SQLite 落库与页面服务",
        status: "available_local", category_label: "本地基础", requires_external_network: false,
        offline_label: "仍可用", detail: "127.0.0.1 本地", evidence: "backend/server.py", evidence_present: true }] },
    { location: "browser", location_label: "浏览器", capabilities: [
      { capability_id: "browser.render", name: "页面渲染与交互", status: "available_local",
        category_label: "本地基础", requires_external_network: false, offline_label: "仍可用",
        detail: "本地静态资源", evidence: "web/index.html", evidence_present: true }] },
    { location: "cloud", location_label: "云端（外部网络）", capabilities: [
      { capability_id: "cloud.llm_enhance", name: "联网大语言增强（更丰富的自然语言回答）",
        status: "unconfigured", category_label: "联网增强", requires_external_network: true,
        offline_label: "不可用", detail: "未配置外部大语言服务",
        local_alternative: "本地基础反馈：规则解析 + 固定模板回答",
        unavailable_hint: "联网语言增强未配置；已改用本地基础反馈",
        evidence: "backend/nl_assistant.py", evidence_present: true }] },
  ],
  models: [{ id: "teacher_baseline_v1", version: "2026.11.08-baseline", runtime_location: "本机后端进程" }],
  summary: { capability_count: 5, local_basic_count: 4, network_enhanced_count: 1,
             local_available_count: 4, network_unavailable_count: 1, edge_service_available: true },
};
const capTableResp = {
  ok: true, connectivity: { mode: "online" },
  columns: [], disclaimer: "本地基础能力断外网仍可用；分数为未校准自评分，不是正确率。",
  rows: [
    { capability_id: "device.help_local_feedback", name: "按键求助 → 蜂鸣 / LED 本地反馈",
      location_label: "设备端（ESP32-S3-EYE）", category: "local_basic", category_label: "本地基础",
      requires_external_network: false, offline_behavior: "works", offline_label: "仍可用",
      local_alternative: null, must_be_local: true },
    { capability_id: "cloud.llm_enhance", name: "联网大语言增强（更丰富的自然语言回答）",
      location_label: "云端（外部网络）", category: "network_enhanced", category_label: "联网增强",
      requires_external_network: true, offline_behavior: "unavailable", offline_label: "不可用",
      local_alternative: "本地基础反馈：规则解析 + 固定模板回答",
      unavailable_hint: "联网语言增强未配置；已改用本地基础反馈", must_be_local: false },
  ],
  must_be_local: [{ capability_id: "device.help_local_feedback", name: "按键求助 → 蜂鸣 / LED 本地反馈",
                    location_label: "设备端（ESP32-S3-EYE）", why: "断网也必须发生" }],
};
const summaryResp = {
  ok: true, connectivity: { mode: "online" },
  counts: { capability_count: 5, local_basic_count: 4, network_enhanced_count: 1,
            local_available_count: 4, network_unavailable_count: 1 },
  target_inference: { edge_host_records: 1, server_inprocess_records: 1,
                      at_least_one_real_target_record: true },
  offline_verification: { verified: true, offline_infer_events: 1, offline_local_reply_events: 1 },
  target_device: { status: "pending", verified: false, note: "目标设备验收待补" },
  must_be_local_declared: [{ capability_id: "device.help_local_feedback",
                             name: "按键求助 → 蜂鸣 / LED 本地反馈", location_label: "设备端（ESP32-S3-EYE）" }],
};
let integrationsResp = { ok: true, count: 2, integrations: [
  { integration_id: "rti_1", route: "edge_host", runtime_location: "near_end_edge_host",
    runtime_location_label: "近端边缘主机（本机 PC）", verification_scope: "near_end_edge",
    target_device_status: "pending", model_id: "teacher_baseline_v1", label_text: "画面可用",
    score: 0.98, transport: "http", latency_ms: 19, created_at_utc: T0 },
  { integration_id: "rti_2", route: "server_inprocess", runtime_location: "server",
    runtime_location_label: "本机后端（服务器角色，127.0.0.1）", verification_scope: "server_inprocess_local",
    target_device_status: "pending", model_id: "teacher_baseline_v1", label_text: "画面可用",
    score: 0.97, transport: "inproc", latency_ms: 8, created_at_utc: T0 }] };
const targetInferResp = { ok: true,
  integration: { integration_id: "rti_3", route: "edge_host", runtime_location: "near_end_edge_host",
    runtime_location_label: "近端边缘主机（本机 PC）", label_text: "画面可用",
    verification_scope: "near_end_edge", target_device_status: "pending" },
  verification: { scope: "near_end_edge", scope_label: "近端边缘验证", target_device_status: "pending" },
  note: "已接入一次目标端推理" };
const localResp = { ok: true, enhanced: false, runtime_location: "server",
  runtime_location_label: "本机后端（本地基础反馈）", answer: "最新一条：X=0.01g（只读）",
  intent: "query_latest", claim: "old_record", parser: "rule" };
const enhancedResp = { ok: true, enhanced: false, available: false, reason: "not_configured",
  hint: "联网语言增强未配置；已改用本地基础反馈，功能不中断。",
  local_fallback: { answer: "最新一条：X=0.01g（只读）", intent: "query_latest", claim: "old_record" } };
const connResp = { ok: true, connectivity: { mode: "offline_simulated", simulated_offline: true } };

global.fetch = async (url, opts) => {
  const u = String(url);
  const method = (opts && opts.method) || "GET";
  calls.push({ url: u, method, body: opts && opts.body });

  if (u.includes("/api/v1/runtime/target_infer")) return jsonResponse(201, targetInferResp);
  if (u.includes("/api/v1/runtime/connectivity")) return jsonResponse(200, connResp);
  if (u.includes("/api/v1/runtime/local_reply")) return jsonResponse(200, localResp);
  if (u.includes("/api/v1/runtime/enhanced_reply")) return jsonResponse(200, enhancedResp);
  if (u.includes("/api/v1/runtime/inventory")) return jsonResponse(200, inventoryResp);
  if (u.includes("/api/v1/runtime/capability_table")) return jsonResponse(200, capTableResp);
  if (u.includes("/api/v1/runtime/summary")) return jsonResponse(200, summaryResp);
  if (u.includes("/api/v1/runtime/integrations")) return jsonResponse(200, integrationsResp);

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
  console.log("前端「运行位置 / 目标端推理 / 本地vs联网」自检（打桩 DOM，不需要浏览器）");
  console.log("=".repeat(80));

  for (let i = 0; i < 20; i++) await flush();
  const devSel = els.deviceSelect;
  if (devSel && devSel._listeners && devSel._listeners.change) {
    devSel._listeners.change.forEach((fn) => fn({ target: { value: DEV } }));
  }
  await flush();
  check("RT0 暴露运行位置调试入口", !!(global.window.__runtimeDebug
    && typeof global.window.__runtimeDebug.refresh === "function"));

  // =========================================================================
  console.log("\n[RT1] 运行位置清单来自接口（五位置 + 能力卡片）");
  // =========================================================================
  await global.window.__runtimeDebug.refresh();
  for (let i = 0; i < 30; i++) await flush();
  const invHtml = String(els.rtInventory.innerHTML);
  ["设备端", "近端边缘主机", "本机后端", "浏览器", "云端"].forEach((t) => {
    check("RT1 含运行位置「" + t + "」", invHtml.includes(t));
  });
  check("RT1.5 能力卡片含断网行为与证据",
    invHtml.includes("断网：") && invHtml.includes("证据："));

  // =========================================================================
  console.log("\n[RT2] 本地/联网能力表：本地基础 vs 联网增强");
  // =========================================================================
  const capHtml = String(els.rtCapTable.innerHTML);
  check("RT2.1 能力表渲染出表格", capHtml.includes("rt-table") && capHtml.includes("<table"));
  check("RT2.2 含本地基础行", capHtml.includes("本地基础"));
  check("RT2.3 含联网增强行", capHtml.includes("联网增强"));
  check("RT2.4 ★ 联网增强行有本地替代（不空谈）", capHtml.includes("本地基础反馈"));
  check("RT2.5 必须本地项在汇总里点明", String(els.rtMustLocal.textContent).includes("按键求助"));

  // =========================================================================
  console.log("\n[RT3] ★ 接入一次目标端推理 → POST /runtime/target_infer");
  // =========================================================================
  await global.window.__runtimeDebug.infer();
  for (let i = 0; i < 30; i++) await flush();
  const tiBody = postedBody("/api/v1/runtime/target_infer");
  check("RT3.1 真的 POST 到 /target_infer", !!tiBody);
  check("RT3.2 ★ 带 device_id 且 use_latest_frame=true",
    tiBody && tiBody.device_id === DEV && tiBody.use_latest_frame === true, tiBody);
  check("RT3.3 接入结果标明近端边缘验证 + 目标设备待补",
    String(els.rtInferOut.textContent).includes("近端边缘") &&
    String(els.rtInferOut.textContent).includes("pending"),
    els.rtInferOut.textContent);

  // =========================================================================
  console.log("\n[RT4] ★ 断开外网（模拟）→ POST /runtime/connectivity");
  // =========================================================================
  await global.window.__runtimeDebug.setConnectivity("offline_simulated");
  for (let i = 0; i < 30; i++) await flush();
  const cBody = postedBody("/api/v1/runtime/connectivity");
  check("RT4.1 ★ POST /connectivity 带 mode=offline_simulated",
    cBody && cBody.mode === "offline_simulated", cBody);

  // =========================================================================
  console.log("\n[RT5] 本地基础反馈 → POST /runtime/local_reply");
  // =========================================================================
  els.rtQInput.value = "查看上次数据";
  await global.window.__runtimeDebug.localReply();
  for (let i = 0; i < 30; i++) await flush();
  const lBody = postedBody("/api/v1/runtime/local_reply");
  check("RT5.1 POST /local_reply 带 question", lBody && lBody.question === "查看上次数据", lBody);
  check("RT5.2 渲染本地基础反馈与本机位置",
    String(els.rtReplyOut.textContent).includes("本地基础反馈") &&
    String(els.rtReplyOut.textContent).includes("最新一条"), els.rtReplyOut.textContent);

  // =========================================================================
  console.log("\n[RT6] ★ 联网增强不可用 → 明确提示 + 本地基础反馈");
  // =========================================================================
  await global.window.__runtimeDebug.enhancedReply();
  for (let i = 0; i < 30; i++) await flush();
  const eBody = postedBody("/api/v1/runtime/enhanced_reply");
  check("RT6.1 POST /enhanced_reply 带 question", eBody && eBody.question === "查看上次数据", eBody);
  check("RT6.2 ★ 明确提示「联网增强不可用」", String(els.rtReplyOut.textContent).includes("联网增强不可用"),
    els.rtReplyOut.textContent);
  check("RT6.3 ★ 同时给出本地基础反馈（不是假装成功）",
    String(els.rtReplyOut.textContent).includes("本地基础反馈") &&
    String(els.rtReplyOut.textContent).includes("最新一条"), els.rtReplyOut.textContent);

  // =========================================================================
  console.log("\n[RT7] 接入记录：目标端(edge_host) 与 本机进程内(server_inprocess) 分开标注");
  // =========================================================================
  const integHtml = String(els.rtIntegrations.innerHTML);
  check("RT7.1 目标端记录标注「目标端（边缘主机）」", integHtml.includes("目标端（边缘主机）"), integHtml.slice(0, 80));
  check("RT7.2 回退记录标注「本机进程内（非目标端）」", integHtml.includes("本机进程内（非目标端）"));
  check("RT7.3 记录显示目标设备验收状态", integHtml.includes("目标设备验收"));

  // =========================================================================
  console.log("\n[RT8] 源码级红线核对");
  // =========================================================================
  check("RT8.1 调用运行位置接口族",
    APP_SRC.includes("/api/v1/runtime/target_infer") &&
    APP_SRC.includes("/api/v1/runtime/capability_table"));
  check("RT8.2 页面不出现「准确率」", !APP_SRC.includes("准确率"));
  check("RT8.3 文案含「近端边缘验证」与「目标设备验收待补」",
    APP_SRC.includes("近端边缘验证") && APP_SRC.includes("目标设备验收"));

  console.log("\n" + "=".repeat(80));
  console.log((fails.length ? "失败 " + fails.length + " 项: " + fails.join(", ")
    : "全部通过") + "（" + checks[0] + " 项断言）");
  process.exit(fails.length ? 1 : 0);
})();
