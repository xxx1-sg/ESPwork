#!/usr/bin/env node
/**
 * test_web_vision.js —— 用打桩 DOM 实测前端「视觉推理反馈 + 主动询问」（不需要浏览器）
 *
 * 直接加载真实的 web/app.js，用假 DOM + 假 fetch 驱动，断言页面**实际写进**
 * #visLabel / #visScore / #visSeen / #visUncertain / #visAskBox / #visHistory 的内容。
 *
 * 本周前端的核心不是"能不能显示一个分数"，而是**这个分数怎么被说清楚**：
 *   VW1 推理 → 渲染标签 + 分数，但分数必须标"未校准、不代表正确率"
 *   VW2 ★ 拒识（还不确定）时不给硬标签，明确说"模型给不出确定结论"
 *   VW3 ★ 页面源码里绝不出现"准确率"，分数不换算成正确率
 *   VW4 场景粗分类要原样展示"不能判断位置/人身安全"的限制
 *   VW5 画面不可用 → 弹出主动询问"要不要重拍"
 *   VW6 ★ 用户"不用了"→ 询问框收起，并回报 decline（冷却由后端强制）
 *   VW7 人工纠正 → POST feedback（corrected_label=所选），确认 → confirm
 *   VW8 历史把 真实/静态/回放 分开标注
 *   VW9 源码级红线核对
 *
 * 运行: node tools/test_web_vision.js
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
    id, className: "", width: 0, height: 0, disabled: false, src: "", value: "",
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
  Object.defineProperty(el, "textContent", {
    get() { return this._text; }, set(v) { this._text = v; },
  });
  Object.defineProperty(el, "innerHTML", {
    get() { return this._html; }, set(v) { this._html = v; },
  });
  Object.defineProperty(el, "clientWidth", { get() { return 1200; } });
  return el;
}

const ctx = new Proxy({}, {
  get: (t, p) => (p in t ? t[p] : () => {}),
  set: (t, p, v) => { t[p] = v; return true; },
});

global.document = {
  getElementById: (id) => els[id] || (els[id] = makeElement(id)),
  body: { classList: { add: () => {}, remove: () => {}, contains: () => false } },
  addEventListener: () => {},
  activeElement: null,
  hidden: false,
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

// index.html 里已有的初始文案
for (const m of HTML_SRC.matchAll(/id="([A-Za-z0-9_]+)"[^>]*>([^<]*)</g)) {
  const stub = els[m[1]] || (els[m[1]] = makeElement(m[1]));
  if (stub) stub.textContent = m[2].trim();
}
els.cameraPanel.classList.add("hidden");
els.camImg.classList.add("hidden");
els.visImg.classList.add("hidden");
els.visAskBox.classList.add("hidden");

// ---------------------------------------------------------------------------
// 假后端
// ---------------------------------------------------------------------------
const calls = [];
const DEV = "esp32s3eye-1C704C";
const T0 = "2026-11-27T01:00:00.000Z";
const SID = "snp_20261127T010000-aaaaaa";

let statusBody = null;
let snapCreateResp = null;
let snapStates = [];
let snapListBody = { ok: true, count: 0, snapshots: [] };
let visInferResp = null;
let visFeedbackResp = null;
let visRecaptureResp = null;
let visAsksRespondResp = null;
let visListBody = { ok: true, count: 0, inferences: [] };
let visSummaryBody = { ok: true, total: 0, abstained: 0, low_score: 0,
  evidence: { real_model: 0, static_ui_only: 0 }, feedback: {},
  comparison: { high_score_total: 0, high_score_misjudged: 0, high_score_correct: 0 } };
let visModelsBody = { ok: true, models: [
  { id: "teacher_baseline_v1", version: "2026.11.08-baseline", role: "teacher", is_real_model: true,
    description: "教师基线" }], thresholds: { abstain_below: 0.55, high_score_at: 0.8 } };

function jsonResponse(status, body) {
  return { status, text: async () => JSON.stringify(body) };
}

function infRec(over) {
  const base = {
    inference_id: "vin_20261127T010000-aaaaaa",
    device_id: DEV, snapshot_id: SID, task: "image_usability",
    model: { id: "teacher_baseline_v1", version: "2026.11.08-baseline", role: "teacher",
             is_real_model: true,
             runtime_location: "本机后端进程 backend/（纯标准库解析 JPEG 的 DC 系数，CPU，不联网）" },
    requested_model: "teacher_baseline_v1", fallback_reason: null,
    evidence_kind: "real_model", labels: ["usable", "occluded"],
    label: "usable", label_text: "画面可用", score: 0.98,
    score_kind: "uncalibrated_model_score",
    score_note: "这是模型自评分，未经校准，只在同一模型内部可比较，不等于现实正确率。",
    abstained: false, abstain_reason: null,
    top: [{ label: "usable", score: 0.98 }, { label: "occluded", score: 0.02 }],
    thresholds: { abstain_below: 0.55, high_score_at: 0.8 },
    metrics: { mean_luma: 118.0, luma_std: 40.0 },
    seen: "画面可用：亮度 118.0、块间标准差 40.0，有正常的明暗结构",
    uncertain: "画面里具体有什么本模型不做识别；分数 0.98 未校准，不代表现实正确率。",
    limits: "只测画面亮度与纹理，不识别画面里的物体/人物，也不判断是否有人身危险。",
    explain: "模型判断为「画面可用」。",
    has_image: true,
    image_url: "/api/v1/vision/inference/vin_20261127T010000-aaaaaa/image",
    created_at_utc: T0, simulated: false, counts_as_evidence: true,
    latest_feedback: null, judgement: null,
  };
  return Object.assign(base, over || {});
}

global.fetch = async (url, opts) => {
  const u = String(url);
  const method = (opts && opts.method) || "GET";
  calls.push({ url: u, method, body: opts && opts.body });

  // ---- 第 8/9 周：视觉 ----
  if (u.includes("/api/v1/vision/inferences")) return jsonResponse(200, visListBody);
  if (u.includes("/api/v1/vision/summary")) return jsonResponse(200, visSummaryBody);
  if (u.includes("/api/v1/vision/models")) return jsonResponse(200, visModelsBody);
  if (/\/api\/v1\/vision\/inference\/[^/]+\/feedback$/.test(u)) {
    return jsonResponse(200, visFeedbackResp);
  }
  if (/\/api\/v1\/vision\/inference\/[^/]+\/recapture$/.test(u)) {
    return jsonResponse(202, visRecaptureResp);
  }
  if (/\/api\/v1\/proactive\/ask\/[^/]+\/respond$/.test(u)) {
    return jsonResponse(200, visAsksRespondResp);
  }
  if (u.includes("/api/v1/vision/infer") && method === "POST") {
    return jsonResponse(201, visInferResp);
  }

  // ---- 第 7 周：快照（用于给视觉提供 snapshot_id）----
  if (u.includes("/api/v1/cam/snapshots")) return jsonResponse(200, snapListBody);
  if (u.includes("/api/v1/cam/snapshot/summary")) return jsonResponse(200, { ok: true, settings: {} });
  if (/\/api\/v1\/cam\/snapshot\/snp_[^/?]+$/.test(u) && method === "GET") {
    const next = snapStates.length > 1 ? snapStates.shift() : snapStates[0];
    return jsonResponse(200, { ok: true, snapshot: next });
  }
  if (u.includes("/api/v1/cam/snapshot") && method === "POST") {
    return jsonResponse(snapCreateResp.status, snapCreateResp.body);
  }

  // ---- 既有端点 ----
  if (u.includes("/api/v1/cam/status")) return jsonResponse(200, statusBody);
  if (u.includes("/api/v1/cam/photos")) return jsonResponse(200, { ok: true, count: 0, photos: [] });
  if (u.includes("/api/v1/cam/capture")) return jsonResponse(200, { ok: true, device_id: DEV, capture_ttl_s: 10 });
  if (u.includes("/api/v1/records")) return jsonResponse(200, { ok: true, count: 0, records: [] });
  if (u.includes("/api/v1/latest")) return jsonResponse(404, { ok: false, error: "没有记录" });
  if (u.includes("/api/v1/devices")) {
    return jsonResponse(200, { ok: true, devices: [{ device_id: DEV, n: 10, last_seen: T0,
      model: "QMA6100P", last_seq: 9, mac: "94:A9:90:1C:70:4C", last_status: "online",
      last_seen_utc: T0, periodic_enabled: 1, pending_commands: 0 }] });
  }
  if (u.includes("/api/v1/stats")) return jsonResponse(200, { ok: true, records: 0, raw_uploads: 0, devices: 1 });
  if (u.includes("/api/v1/collect_requests")) return jsonResponse(200, { ok: true, data: { count: 0, requests: [] } });
  if (u.includes("/api/v1/help_events")) return jsonResponse(200, { ok: true, data: { count: 0, help_events: [] } });
  if (u.includes("/api/v1/nl/")) return jsonResponse(200, { ok: true, tools: [] });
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
async function flush() { for (let i = 0; i < 50; i++) await sleep(0); }
async function click(id, ev) {
  const el = els[id];
  const ls = el && el._listeners && el._listeners.click;
  if (ls) ls.forEach((fn) => fn(ev || { target: el }));
  await flush();
}
function postedIncludes(sub) {
  return calls.some((c) => c.method === "POST" && String(c.url).includes(sub));
}
function postedBody(sub) {
  const c = calls.filter((x) => x.method === "POST" && String(x.url).includes(sub)).pop();
  if (!c) return null;
  try { return JSON.parse(c.body); } catch (e) { return null; }
}

function statusWithFrame() {
  return {
    ok: true, has_frame: true, device_id: DEV,
    frame: { device_id: DEV, seq: 321, w: 320, h: 240, bytes: 11264, frame_no: 7, received_at_utc: T0 },
    camera: { device_id: DEV, ready: true, pid: 38, error: "" },
    devices_with_frames: [DEV], photo_count: 0, capture_pending: false,
  };
}

(async function main() {
  console.log("=".repeat(80));
  console.log("前端「视觉推理反馈 + 主动询问」自检（打桩 DOM，不需要浏览器）");
  console.log("=".repeat(80));

  // 前置：打开相机面板，让 camDeviceId() 有设备；并取一张快照作为推理输入
  statusBody = statusWithFrame();
  await click("btnCamera");
  for (let i = 0; i < 20; i++) await flush();
  check("VW0 前置：相机面板打开后拿得到设备",
    calls.some((c) => c.url.includes("/api/v1/cam/status")));

  snapCreateResp = { status: 202, body: { ok: true, snapshot: { snapshot_id: SID, state: "pending",
    has_image: false, image_url: null, requested_at_utc: T0, explain: "已登记。" } } };
  snapStates = [
    { snapshot_id: SID, state: "requested", has_image: false, image_url: null, explain: "已下发。" },
    { snapshot_id: SID, state: "ok", has_image: true,
      image_url: `/api/v1/cam/snapshot/${SID}/image`, captured_at_utc: T0,
      received_at_utc: T0, latency_total_ms: 900, captured_is_est: true,
      quality_verdict: "usable", quality_note: "画面可用", quality: { mean_luma: 118, luma_std: 40 },
      explain: "采集成功。" },
  ];
  await click("snapAsk");
  for (let i = 0; i < 40; i++) await flush();
  check("VW0b 已取到一张快照（供推理用）",
    String(global.window.__snapDebug.state().rec && global.window.__snapDebug.state().rec.state) === "ok",
    global.window.__snapDebug.state().rec && global.window.__snapDebug.state().rec.state);

  // =========================================================================
  console.log("\n[VW1] 推理 → 渲染标签与分数，分数必须标「未校准」");
  // =========================================================================
  visInferResp = { ok: true, inference: infRec(), ask_decision: "not_unusable" };
  await click("visInfer");
  for (let i = 0; i < 40; i++) await flush();
  const vb = postedBody("/api/v1/vision/infer");
  check("VW1.1 确实 POST /api/v1/vision/infer", !!vb && postedIncludes("/api/v1/vision/infer"));
  check("VW1.2 请求带 snapshot_id", vb && vb.snapshot_id === SID, vb && vb.snapshot_id);
  check("VW1.3 请求带 device_id", vb && vb.device_id === DEV);
  check("VW1.4 请求 task=image_usability", vb && vb.task === "image_usability", vb && vb.task);
  check("VW1.5 标签显示「画面可用」", String(els.visLabel.textContent).includes("画面可用"),
    els.visLabel.textContent);
  check("VW1.6 ★ 分数行标明「未校准」", String(els.visScore.textContent).includes("未校准"),
    els.visScore.textContent);
  check("VW1.7 ★ 分数行写明「不代表正确率」", String(els.visScore.textContent).includes("不代表"),
    els.visScore.textContent);
  check("VW1.8 分数值来自接口（0.98）", String(els.visScore.textContent).includes("0.98"),
    els.visScore.textContent);
  check("VW1.9 显示「看到了什么」", String(els.visSeen.textContent).includes("看到了什么"),
    els.visSeen.textContent);
  check("VW1.10 显示「还不能确定」", String(els.visUncertain.textContent).includes("还不能确定"),
    els.visUncertain.textContent);
  check("VW1.11 显示模型 id 与运行位置", String(els.visModel.textContent).includes("teacher_baseline_v1")
    && String(els.visModel.textContent).includes("运行位置"), els.visModel.textContent);
  check("VW1.12 图像 src 指向输入图接口", String(els.visImg.getAttribute("src"))
    .includes("/api/v1/vision/inference/vin_20261127T010000-aaaaaa/image"),
    els.visImg.getAttribute("src"));
  check("VW1.13 纠正下拉含 usable/occluded 两个选项",
    String(els.visCorrectSel.innerHTML).includes("usable")
    && String(els.visCorrectSel.innerHTML).includes("occluded"), els.visCorrectSel.innerHTML);

  // =========================================================================
  console.log("\n[VW2] ★ 拒识（还不确定）不给硬标签");
  // =========================================================================
  visInferResp = { ok: true, ask_decision: "triggered:low_score",
    inference: infRec({ label: null, label_text: "（无结论）", score: 0.53, abstained: true,
      abstain_reason: "模型自评分 0.53 低于拒识阈值 0.55 —— 边界态，系统不硬给结论。",
      seen: "暂时看不准（画面处于可用/不可用的边界）",
      uncertain: "亮度/纹理都卡在阈值附近，无法确定到底能不能看清；建议重新采集。",
      top: [{ label: "occluded", score: 0.53 }, { label: "usable", score: 0.47 }] }),
    proactive_ask: { ask_id: "ask_x", status: "pending", trigger_kind: "low_score",
      question: "这次画面看得不太准（模型给不出确定结论）。要不要重拍一张？" } };
  await click("visInfer");
  for (let i = 0; i < 40; i++) await flush();
  check("VW2.1 状态徽标是「还不确定」", String(els.visState.textContent) === "还不确定",
    els.visState.textContent);
  check("VW2.2 标签显示「还不确定（模型未给出结论）」",
    String(els.visLabel.textContent).includes("还不确定"), els.visLabel.textContent);
  check("VW2.3 「还不能确定」给出拒识原因",
    String(els.visUncertain.textContent).includes("边界"), els.visUncertain.textContent);

  // =========================================================================
  console.log("\n[VW3] ★ 源码级：绝不把分数写成准确率");
  // =========================================================================
  check("VW3.1 app.js 不含「准确率」", !/准确率/.test(APP_SRC));
  check("VW3.2 app.js 含「未校准」说明", /未校准/.test(APP_SRC));
  check("VW3.3 app.js 含「不代表正确率」的澄清", /不代表正确率/.test(APP_SRC));
  check("VW3.4 分数渲染来自接口字段 rec.score", /rec\.score/.test(APP_SRC));
  check("VW3.5 没有把分数 ×100 拼成百分比正确率", !/score\s*\*\s*100/.test(APP_SRC));

  // =========================================================================
  console.log("\n[VW4] 场景粗分类的限制原样展示");
  // =========================================================================
  visInferResp = { ok: true, ask_decision: "not_unusable",
    inference: infRec({ task: "scene_coarse", labels: ["bright", "normal", "dim", "flat"],
      label: "normal", label_text: "一般室内", score: 0.84,
      limits: "场景粗分类只给粗粒度类别，不能用于判断精确位置或人身安全。",
      seen: "场景粗分类：一般室内（平均亮度 118.0，块间标准差 40.0）",
      uncertain: "这只是粗粒度场景类别，不是精确位置，也不能用于人身安全判断。" }) };
  await click("visInfer");
  for (let i = 0; i < 40; i++) await flush();
  check("VW4.1 展示场景粗分类标签", String(els.visLabel.textContent).includes("一般室内"),
    els.visLabel.textContent);
  check("VW4.2 ★ 限制里明说「不能用于判断精确位置或人身安全」",
    String(els.visLimits.textContent).includes("不能用于判断精确位置")
    && String(els.visLimits.textContent).includes("人身安全"), els.visLimits.textContent);

  // =========================================================================
  console.log("\n[VW5] 画面不可用 → 主动询问「要不要重拍」");
  // =========================================================================
  visInferResp = { ok: true, ask_decision: "triggered:vision_unusable",
    inference: infRec({ label: "occluded", label_text: "画面不可用（疑似遮挡）", score: 0.98,
      seen: "画面疑似被遮挡/不可用：亮度 18.0、块间标准差 0.0（偏低）",
      uncertain: "到底是镜头被挡住还是对着纯色表面，本模型不识别遮挡物；分数未校准。" }),
    proactive_ask: { ask_id: "ask_20261127T010000-bbbbbb", status: "pending",
      trigger_kind: "vision_unusable",
      question: "这次没看清现场（画面疑似被遮挡）。要不要重拍一张？" } };
  await click("visInfer");
  for (let i = 0; i < 40; i++) await flush();
  check("VW5.1 状态徽标是「画面不可用」", String(els.visState.textContent) === "画面不可用",
    els.visState.textContent);
  check("VW5.2 ★ 询问框弹出", !els.visAskBox.classList.contains("hidden"));
  check("VW5.3 问句包含「重拍」", String(els.visAskQ.textContent).includes("重拍"),
    els.visAskQ.textContent);

  // =========================================================================
  console.log("\n[VW6] ★ 用户「不用了」→ 询问收起、回报 decline，不反复打扰");
  // =========================================================================
  visAsksRespondResp = { ok: true, user_choice: "不用重拍",
    note: "已按用户选择处理：不再重拍。冷却 300 秒内即使画面再次不可用也不会再询问。",
    cooldown_until_utc: "2026-11-27T01:05:00.000Z", cooldown_s: 300,
    ask: { ask_id: "ask_20261127T010000-bbbbbb", status: "declined" } };
  await click("visAskDecline");
  for (let i = 0; i < 30; i++) await flush();
  const rb = postedBody("/api/v1/proactive/ask/ask_20261127T010000-bbbbbb/respond");
  check("VW6.1 真的 POST 了 respond", !!rb);
  check("VW6.2 回报 action=decline", rb && rb.action === "decline", rb && rb.action);
  check("VW6.3 ★ 询问框收起", els.visAskBox.classList.contains("hidden"));
  check("VW6.4 内部状态清空当前询问",
    global.window.__visDebug.state().ask === null,
    String(global.window.__visDebug.state().ask));

  // 同意重拍
  visInferResp = { ok: true, ask_decision: "triggered:vision_unusable",
    inference: infRec({ label: "occluded", label_text: "画面不可用（疑似遮挡）", score: 0.98 }),
    proactive_ask: { ask_id: "ask_20261127T010100-cccccc", status: "pending",
      trigger_kind: "vision_unusable", question: "这次没看清现场（画面疑似被遮挡）。要不要重拍一张？" } };
  await click("visInfer");
  for (let i = 0; i < 40; i++) await flush();
  visAsksRespondResp = { ok: true, user_choice: "同意重拍",
    note: "已按用户选择处理：开始重拍。", cooldown_until_utc: "2026-11-27T01:06:00.000Z", cooldown_s: 300,
    recapture_snapshot: { snapshot_id: "snp_20261127T010100-dddddd", state: "pending" },
    ask: { ask_id: "ask_20261127T010100-cccccc", status: "accepted" } };
  await click("visAskAccept");
  for (let i = 0; i < 30; i++) await flush();
  const ab = postedBody("/api/v1/proactive/ask/ask_20261127T010100-cccccc/respond");
  check("VW6.5 同意重拍 → 回报 action=accept", ab && ab.action === "accept", ab && ab.action);
  check("VW6.6 同意后询问框收起", els.visAskBox.classList.contains("hidden"));

  // =========================================================================
  console.log("\n[VW7] 人工纠正：correct 带 corrected_label，confirm 也走同一接口");
  // =========================================================================
  visInferResp = { ok: true, ask_decision: "not_unusable", inference: infRec() };
  await click("visInfer");
  for (let i = 0; i < 40; i++) await flush();
  els.visCorrectSel.value = "occluded";       // 用户认为其实是被挡住了
  visFeedbackResp = { ok: true, judgement: "misjudged",
    feedback: { action: "correct", corrected_label: "occluded", model_label: "usable", model_score: 0.98, changed: 1 },
    inference: infRec({ label: "usable" }) };
  await click("visCorrect");
  for (let i = 0; i < 30; i++) await flush();
  const fb = postedBody("/vision/inference/vin_20261127T010000-aaaaaa/feedback");
  check("VW7.1 真的 POST 了 feedback", !!fb);
  check("VW7.2 ★ 纠正带 action=correct", fb && fb.action === "correct", fb && fb.action);
  check("VW7.3 ★ 纠正带 corrected_label=所选(occluded)",
    fb && fb.corrected_label === "occluded", fb && fb.corrected_label);

  visFeedbackResp = { ok: true, judgement: "confirmed",
    feedback: { action: "confirm", model_label: "usable", changed: 0 }, inference: infRec() };
  await click("visConfirm");
  for (let i = 0; i < 30; i++) await flush();
  const fb2 = postedBody("/vision/inference/vin_20261127T010000-aaaaaa/feedback");
  check("VW7.4 确认 → action=confirm", fb2 && fb2.action === "confirm", fb2 && fb2.action);

  // =========================================================================
  console.log("\n[VW8] 历史：真实 / 静态 / 回放 分开标注；汇总含高分误判对照");
  // =========================================================================
  visListBody = { ok: true, count: 3, inferences: [
    infRec({ inference_id: "v1", label: "usable", label_text: "画面可用", score: 0.98 }),
    infRec({ inference_id: "v2", label: null, abstained: true, score: 0.53, evidence_kind: "real_model",
      abstain_reason: "边界态" }),
    infRec({ inference_id: "v3", evidence_kind: "static_ui_only", source: "static", label: "usable" }),
  ] };
  await global.window.__visDebug.history();
  for (let i = 0; i < 20; i++) await flush();
  const hist = String(els.visHistory.innerHTML);
  check("VW8.1 历史渲染 3 行", (hist.match(/class="snap-row"/g) || []).length === 3,
    (hist.match(/class="snap-row"/g) || []).length);
  check("VW8.2 标注了「真实」", hist.includes("真实"));
  check("VW8.3 标注了「静态」", hist.includes("静态"));
  check("VW8.4 拒识那条显示「还不确定」", hist.includes("还不确定"));

  visSummaryBody = { ok: true, total: 5, abstained: 1, low_score: 1,
    evidence: { real_model: 4, static_ui_only: 1 },
    feedback: { confirmed: 1, corrected: 1 },
    comparison: { high_score_total: 2, high_score_misjudged: 1, high_score_correct: 1 } };
  await global.window.__visDebug.summary();
  for (let i = 0; i < 20; i++) await flush();
  check("VW8.5 汇总显示「高分误判」对照", String(els.visSummary.textContent).includes("高分误判"),
    els.visSummary.textContent);
  check("VW8.6 汇总区分静态标签不计入真实证据",
    String(els.visSummary.textContent).includes("静态标签"), els.visSummary.textContent);

  // =========================================================================
  console.log("\n[VW9] 源码级红线核对");
  // =========================================================================
  check("VW9.1 结论文案来自后端字段（rec.seen / rec.uncertain）",
    /rec\.seen/.test(APP_SRC) && /rec\.uncertain/.test(APP_SRC));
  check("VW9.2 场景限制来自后端 rec.limits（前端不自己编）", /rec\.limits/.test(APP_SRC));
  check("VW9.3 询问问句来自后端 ask.question", /ask\.question/.test(APP_SRC));
  check("VW9.4 摘图用 removeAttribute（不留旧地址）", /img\.removeAttribute\("src"\)/.test(APP_SRC));
  check("VW9.5 图像地址带 iid 做 cache-buster", /image_url\}\?iid=/.test(APP_SRC));
  check("VW9.6 页面包含了视觉面板与询问区", els.visionBox && els.visAskBox
    && HTML_SRC.includes("visionBox") && HTML_SRC.includes("visAskBox"));
  check("VW9.7 调试入口暴露 infer/feedback/respond",
    !!(global.window.__visDebug && global.window.__visDebug.infer
       && global.window.__visDebug.feedback && global.window.__visDebug.respond));

  console.log("\n" + "=".repeat(80));
  if (fails.length) {
    console.log("失败用例: " + fails.join(" | "));
    process.exit(1);
  }
  console.log("全部用例通过 ✔（" + checks[0] + " 项）—— 分数说清未校准，询问尊重用户选择");
  console.log("=".repeat(80));
  process.exit(0);
})();
