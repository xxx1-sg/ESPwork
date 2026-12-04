# -*- coding: utf-8 -*-
"""runtime_service.py —— 第 13 周：连接目标端推理与联网服务

本周要回答的问题
---------------------------------------------------------------------------
    哪些功能在设备端运行，哪些依赖网络，断开外网后还能完成什么？

本模块只做"**运行位置编排 + 能力记账**"，不重新造平台：
  1. **运行位置清单**（`inventory`）：读同期课程/已有系统的目标端模型、运行接口与
     性能记录（`vision_model.MODELS` + 目标端运行包 `/health`、`/perf`），把每项能力
     标清"跑在哪"——设备端 / 近端边缘主机 / 本机后端（服务器角色）/ 浏览器 / 云端。
  2. **本地/联网能力表**（`capability_table`）：区分"本地基础"与"联网增强"，写清
     断外网后"仍可用 / 降级 / 不可用"，以及本地替代操作与不可用提示。
  3. **目标端真实推理接入**（`target_infer_*`）：把一张图交给"近端边缘主机"上的
     目标端运行包做一次真实推理，落一条可复核的接入记录（runtime_location / 传输 /
     真实耗时 / 模型 id·version / evidence_kind）。运行包不可用时**如实回退**到本机
     进程内推理并标注 `route=server_inprocess`、`counts_as_evidence=0`——不冒充目标端证据。
  4. **本地基础反馈 vs 联网语言增强**（`local_reply` / `enhanced_reply`）：联网增强
     不可用（未配置 / 外网断开）时，给出**能力不可用提示**，并同时给出**本地基础反馈**
     作为可执行的本地操作，功能不中断。
  5. **当堂验证**（`summary`）：断外网（模拟）后本地推理与本地反馈仍运行；仅电脑/边缘
     主机推理时标为"近端边缘验证"，目标设备验收待补。

三条红线
---------------------------------------------------------------------------
· 运行位置不混：每条推理都带 `runtime_location` 与 `route`，绝不把进程内推理标成目标端；
· 分数不改成正确率：原样透传 `score_kind=uncalibrated_model_score`；
· 不假装"目标设备已验证"：`target_device_status` 恒为 `pending`（除非真有设备端运行接口）。
"""

import json
import os
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from http import HTTPStatus
from urllib.parse import urlparse, parse_qs

try:                                        # 允许两种启动方式
    import vision_model
except ImportError:                          # pragma: no cover
    import sys
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import vision_model

__all__ = [
    "bind", "db_init",
    "get_connectivity", "set_connectivity",
    "inventory", "capability_table", "summary",
    "target_infer_bytes", "target_infer_snapshot", "target_infer_latest",
    "list_integrations", "get_integration",
    "local_reply", "enhanced_reply",
]

# ---------------------------------------------------------------------------
# 运行位置常量
# ---------------------------------------------------------------------------
LOC_DEVICE = "device"
LOC_EDGE = "near_end_edge_host"
LOC_SERVER = "server"
LOC_BROWSER = "browser"
LOC_CLOUD = "cloud"

LOCATION_LABELS = {
    LOC_DEVICE: "设备端（ESP32-S3-EYE）",
    LOC_EDGE: "近端边缘主机（本机 PC）",
    LOC_SERVER: "本机后端（服务器角色，127.0.0.1）",
    LOC_BROWSER: "浏览器",
    LOC_CLOUD: "云端（外部网络）",
}
LOCATION_ORDER = [LOC_DEVICE, LOC_EDGE, LOC_SERVER, LOC_BROWSER, LOC_CLOUD]

CATEGORY_LABELS = {"local_basic": "本地基础", "network_enhanced": "联网增强"}
OFFLINE_LABELS = {"works": "仍可用", "degraded": "降级（本地替代）", "unavailable": "不可用"}

_LOCK = threading.Lock()
_CFG = {
    "db_path": None,
    "utc_now": None,
    "edge_url": "http://127.0.0.1:8025",
    "edge_timeout": 10.0,
    "snapshot_get": None,
    "snapshot_dir": None,
    "vision_dir": None,         # 目标端推理输入副本目录（默认 backend/data/runtime_infer）
    "latest_frame": None,       # (device_id) -> {"jpeg":bytes,...} | None
    "local_query": None,        # (payload) -> (status, body)  ← nl_assistant.handle_query
    "llm_enabled": None,        # () -> bool
    "llm_model": None,          # () -> str|None
}

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

TARGET_DEVICE_NOTE = ("目标设备（ESP32-S3-EYE）本次未运行该目标端模型接口："
                      "仅近端边缘主机推理时标为「近端边缘验证」，目标设备验收待补。")


# ===========================================================================
# 基础设施
# ===========================================================================
def bind(**kw):
    for k, v in kw.items():
        if k in _CFG:
            _CFG[k] = v


def _db():
    path = _CFG["db_path"]
    if not path:
        raise RuntimeError("runtime_service 未 bind(db_path=...)")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def _now_iso():
    fn = _CFG.get("utc_now")
    if fn:
        return fn()
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _err(code, message, retryable=False, **extra):
    err = {"code": code, "message": message, "retryable": bool(retryable)}
    err.update(extra)
    return {"ok": False, "server_time_utc": _now_iso(), "error": err}


_DDL = """
CREATE TABLE IF NOT EXISTS runtime_integrations (
    integration_id     TEXT PRIMARY KEY,
    device_id          TEXT,
    snapshot_id        TEXT,
    task               TEXT NOT NULL,
    model_id           TEXT,
    model_version      TEXT,
    model_role         TEXT,
    is_real_model      INTEGER NOT NULL DEFAULT 0,
    route              TEXT NOT NULL,               -- edge_host / server_inprocess
    runtime_location   TEXT NOT NULL,
    runtime_location_label TEXT,
    transport          TEXT,
    endpoint           TEXT,
    verification_scope TEXT NOT NULL,               -- near_end_edge / server_inprocess_local
    target_device_status TEXT,                      -- pending / accepted / n/a
    target_device_note TEXT,
    used_fallback      INTEGER NOT NULL DEFAULT 0,
    fallback_reason    TEXT,
    evidence_kind      TEXT NOT NULL,
    counts_as_evidence INTEGER NOT NULL DEFAULT 0,  -- 1 = 计入"目标端真实推理"证据
    label              TEXT,
    label_text         TEXT,
    score              REAL,
    score_kind         TEXT,
    abstained          INTEGER NOT NULL DEFAULT 0,
    abstain_reason     TEXT,
    latency_ms         INTEGER,
    total_ms           INTEGER,
    input_sha256       TEXT,
    input_byte_len     INTEGER,
    input_width        INTEGER,
    input_height       INTEGER,
    input_filename     TEXT,                          -- 输入副本（相对 vision_dir）
    connectivity_mode  TEXT,
    source             TEXT,
    result_json        TEXT,
    created_at_utc     TEXT NOT NULL,
    version            INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_rtinf_created ON runtime_integrations(created_at_utc DESC);
CREATE INDEX IF NOT EXISTS idx_rtinf_route   ON runtime_integrations(route, counts_as_evidence);

CREATE TABLE IF NOT EXISTS runtime_settings (
    key            TEXT PRIMARY KEY,
    value          TEXT,
    updated_at_utc TEXT
);

CREATE TABLE IF NOT EXISTS runtime_events (
    event_id       TEXT PRIMARY KEY,
    kind           TEXT NOT NULL,      -- connectivity.set / target_infer / local_reply / enhanced_reply
    mode           TEXT,               -- online / offline_simulated
    ok             INTEGER,
    reason         TEXT,
    detail_json    TEXT,
    created_at_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rtev_kind ON runtime_events(kind, created_at_utc DESC);
"""


def db_init(conn):
    conn.executescript(_DDL)
    conn.commit()


def _log_event(kind, mode, ok, reason=None, detail=None):
    try:
        with _LOCK:
            conn = _db()
            try:
                conn.execute(
                    "INSERT INTO runtime_events (event_id,kind,mode,ok,reason,detail_json,created_at_utc)"
                    " VALUES (?,?,?,?,?,?,?)",
                    ("rte_" + uuid.uuid4().hex[:12], kind, mode, 1 if ok else 0, reason,
                     json.dumps(detail or {}, ensure_ascii=False), _now_iso()))
                conn.commit()
            finally:
                conn.close()
    except Exception:
        pass


def _event_count(kind, mode=None, ok_only=True):
    sql = "SELECT COUNT(*) AS n FROM runtime_events WHERE kind=?"
    args = [kind]
    if mode:
        sql += " AND mode=?"
        args.append(mode)
    if ok_only:
        sql += " AND ok=1"
    with _LOCK:
        conn = _db()
        try:
            r = conn.execute(sql, args).fetchone()
        finally:
            conn.close()
    return int(r["n"]) if r else 0


# ===========================================================================
# 连通性（外网开关模拟）
# ===========================================================================
VALID_MODES = ("online", "offline_simulated")


def get_connectivity():
    mode = "online"
    updated = None
    try:
        with _LOCK:
            conn = _db()
            try:
                r = conn.execute("SELECT value, updated_at_utc FROM runtime_settings WHERE key=?",
                                 ("connectivity_mode",)).fetchone()
            finally:
                conn.close()
        if r and r["value"] in VALID_MODES:
            mode = r["value"]
            updated = r["updated_at_utc"]
    except Exception:
        pass
    return {
        "mode": mode,
        "external_network_available": (mode == "online"),
        "simulated_offline": (mode == "offline_simulated"),
        "updated_at_utc": updated,
        "note": ("当前为「在线」：外部网络可用，联网语言增强按配置生效。"
                 if mode == "online" else
                 "当前为「断开外网（模拟）」：只关掉对外部网络的访问；127.0.0.1 回环、"
                 "设备端本地反馈、近端边缘主机本地推理均不受影响。"),
    }


def set_connectivity(payload):
    mode = (payload or {}).get("mode")
    if mode not in VALID_MODES:
        return 400, _err("RUNTIME_BAD_MODE",
                         "mode 只能是 online / offline_simulated，收到 %r" % (mode,))
    now = _now_iso()
    with _LOCK:
        conn = _db()
        try:
            conn.execute(
                "INSERT INTO runtime_settings (key,value,updated_at_utc) VALUES (?,?,?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value,"
                " updated_at_utc=excluded.updated_at_utc",
                ("connectivity_mode", mode, now))
            conn.commit()
        finally:
            conn.close()
    _log_event("connectivity.set", mode, True, reason=None, detail={"mode": mode})
    return 200, {"ok": True, "connectivity": get_connectivity(), "server_time_utc": now}


# ===========================================================================
# 目标端运行包（近端边缘主机）调用
# ===========================================================================
def _edge_parts():
    u = urlparse(_CFG.get("edge_url") or "http://127.0.0.1:8025")
    host = u.hostname or "127.0.0.1"
    port = u.port or 8025
    base = "http://%s:%d" % (host, port)
    return host, port, base


def _edge_get(path, timeout=None):
    import http.client
    host, port, base = _edge_parts()
    timeout = timeout or min(3.0, float(_CFG.get("edge_timeout") or 3.0))
    try:
        c = http.client.HTTPConnection(host, port, timeout=timeout)
        c.request("GET", path, headers={"Accept": "application/json"})
        r = c.getresponse()
        raw = r.read()
        c.close()
        return {"ok": r.status == 200, "status": r.status,
                "body": json.loads(raw.decode("utf-8", "ignore") or "{}"), "base": base}
    except Exception as e:                       # noqa: BLE001
        return {"ok": False, "status": None, "error": "%s: %s" % (type(e).__name__, e),
                "base": base}


def _edge_infer(jpeg, task, model_id):
    import http.client
    host, port, base = _edge_parts()
    qs = "?task=%s" % (task or vision_model.TASK_USABILITY)
    if model_id:
        qs += "&model_id=" + model_id
    try:
        c = http.client.HTTPConnection(host, port, timeout=float(_CFG.get("edge_timeout") or 10.0))
        c.request("POST", "/infer" + qs, body=jpeg,
                  headers={"Content-Type": "image/jpeg", "Content-Length": str(len(jpeg))})
        r = c.getresponse()
        raw = r.read()
        c.close()
        body = json.loads(raw.decode("utf-8", "ignore") or "{}")
        if r.status != 200 or not body.get("ok"):
            return {"ok": False, "status": r.status,
                    "error": (body.get("error") or "edge_infer_failed"), "base": base}
        body["base"] = base
        return body
    except Exception as e:                       # noqa: BLE001
        return {"ok": False, "status": None, "error": "%s: %s" % (type(e).__name__, e),
                "base": base}


def _edge_health():
    h = _edge_get("/health")
    if h.get("ok"):
        b = h.get("body") or {}
        return {"available": True, "url": h["base"], "health": b}
    return {"available": False, "url": h.get("base"), "error": h.get("error") or "unreachable"}


# ===========================================================================
# 能力登记（运行位置清单 / 本地联网能力表的数据源）
# ===========================================================================
def _capabilities():
    """返回能力登记列表（每次现算，反映连通性与运行包状态）。"""
    conn = get_connectivity()
    offline = conn["simulated_offline"]
    llm_ok = bool(_CFG["llm_enabled"]()) if _CFG.get("llm_enabled") else False
    llm_model = _CFG["llm_model"]() if _CFG.get("llm_model") else None

    def ev(rel):
        return {"evidence": rel, "evidence_present": os.path.isfile(os.path.join(_ROOT, rel))}

    caps = [
        # ---- 设备端（ESP32-S3-EYE 固件）----
        dict(capability_id="device.help_local_feedback", name="按键求助 → 蜂鸣 / LED 本地反馈",
             location=LOC_DEVICE, category="local_basic", requires_external_network=False,
             offline_behavior="works", must_be_local=True,
             detail="按键按下即在板端蜂鸣与点亮 LED，不调用任何网络函数；断网也必须发生。",
             local_alternative=None,
             **ev("firmware/src/feedback.c")),
        dict(capability_id="device.imu_sampling", name="IMU（QMA6100P）10Hz 采样",
             location=LOC_DEVICE, category="local_basic", requires_external_network=False,
             offline_behavior="degraded", must_be_local=False,
             detail="采样在板端本地进行；上行需网络，断网时本地排队、恢复后补传。",
             local_alternative="本地继续采样并排队，联网后补传",
             **ev("firmware/src/imu_qma6100p.c")),
        dict(capability_id="device.camera_capture", name="OV2640 画面采集",
             location=LOC_DEVICE, category="local_basic", requires_external_network=False,
             offline_behavior="degraded", must_be_local=False,
             detail="拍照/取帧在板端本地完成；图像上传需网络。",
             local_alternative="本地采集，联网后上传",
             **ev("firmware/src/camera.c")),
        # ---- 近端边缘主机（本机 PC，目标端运行包）----
        dict(capability_id="edge.vision_inference", name="目标端视觉推理（教师基线）",
             location=LOC_EDGE, category="local_basic", requires_external_network=False,
             offline_behavior="works", must_be_local=False, target_inference=True,
             detail="经 /infer 运行真实模型（image_usability / scene_coarse）；回环调用，断外网仍可用。",
             local_alternative=None, endpoint="%s/infer" % _edge_parts()[2],
             **ev("backend/vision_model.py")),
        dict(capability_id="edge.asr", name="离线中文语音识别（vosk small）",
             location=LOC_EDGE, category="local_basic", requires_external_network=False,
             offline_behavior="works", must_be_local=False,
             detail="模型在本地 .models/，纯 CPU 推理，不联网。",
             local_alternative=None, **ev("backend/voice_engine.py")),
        dict(capability_id="edge.tts", name="语音合成（Windows SAPI）",
             location=LOC_EDGE, category="local_basic", requires_external_network=False,
             offline_behavior="works", must_be_local=False,
             detail="系统自带中文语音，本地合成。",
             local_alternative=None, **ev("backend/voice_engine.py")),
        dict(capability_id="edge.nl_intent", name="受限工具意图解析（本地规则）",
             location=LOC_EDGE, category="local_basic", requires_external_network=False,
             offline_behavior="works", must_be_local=False,
             detail="规则解析 + 固定模板回答，是「本地基础反馈」的核心。",
             local_alternative=None, **ev("backend/nl_assistant.py")),
        # ---- 本机后端（服务器角色）----
        dict(capability_id="server.storage", name="SQLite 落库与页面服务",
             location=LOC_SERVER, category="local_basic", requires_external_network=False,
             offline_behavior="works", must_be_local=False,
             detail="127.0.0.1 本地服务与本地数据库；不依赖外部网络。",
             local_alternative=None, **ev("backend/server.py")),
        dict(capability_id="server.context_reminder", name="多源上下文 + 提醒治理（本地规则）",
             location=LOC_SERVER, category="local_basic", requires_external_network=False,
             offline_behavior="works", must_be_local=False,
             detail="固定规则 + 有效时间窗 + 显式偏好；不联网、不训练。",
             local_alternative=None, **ev("backend/context_service.py")),
        # ---- 浏览器 ----
        dict(capability_id="browser.render", name="页面渲染与交互",
             location=LOC_BROWSER, category="local_basic", requires_external_network=False,
             offline_behavior="works", must_be_local=False,
             detail="页面为本地静态资源（127.0.0.1）。",
             local_alternative=None, evidence="web/index.html", evidence_present=os.path.isfile(
                 os.path.join(_ROOT, "web", "index.html"))),
        dict(capability_id="browser.audio_io", name="麦克风采集 / 音频播放",
             location=LOC_BROWSER, category="local_basic", requires_external_network=False,
             offline_behavior="works", must_be_local=False,
             detail="浏览器本地音频设备。",
             local_alternative=None, evidence="web/app.js", evidence_present=os.path.isfile(
                 os.path.join(_ROOT, "web", "app.js"))),
        # ---- 联网增强（需要外部网络）----
        dict(capability_id="cloud.llm_enhance", name="联网大语言增强（更丰富的自然语言回答）",
             location=LOC_CLOUD, category="network_enhanced", requires_external_network=True,
             offline_behavior="unavailable", must_be_local=False,
             configured=bool(llm_ok), configured_model=llm_model,
             detail=("调用外部大语言服务把回答组织得更自然；未配置或不联网时不可用。"
                     if llm_ok else "尚未配置外部大语言服务（NL_LLM_* 未设置）。"),
             local_alternative="本地基础反馈：nl_assistant 规则解析 + 固定模板回答",
             unavailable_hint=("外网已断开（模拟）：联网语言增强不可用；已改用本地基础反馈，功能不中断。"
                               if offline else
                               ("联网语言增强未配置（NL_LLM_BASE_URL/API_KEY/MODEL 未设置）："
                                "已改用本地基础反馈，功能不中断。" if not llm_ok else None)),
             evidence="backend/nl_assistant.py", evidence_present=os.path.isfile(
                 os.path.join(_ROOT, "backend", "nl_assistant.py"))),
        dict(capability_id="cloud.asr_enhance", name="联网语音识别增强（可选）",
             location=LOC_CLOUD, category="network_enhanced", requires_external_network=True,
             offline_behavior="unavailable", must_be_local=False, configured=False,
             detail="更准的云端识别为可选增强；当前一律使用本地 vosk 识别。",
             local_alternative="本地 vosk 离线识别",
             unavailable_hint=("外网已断开（模拟）：联网识别增强不可用；本地 vosk 识别不受影响。"
                               if offline else "联网识别增强未配置；本地 vosk 识别不受影响。"),
             evidence="backend/voice_engine.py", evidence_present=os.path.isfile(
                 os.path.join(_ROOT, "backend", "voice_engine.py"))),
    ]
    # 计算展示状态
    for c in caps:
        c["location_label"] = LOCATION_LABELS[c["location"]]
        c["category_label"] = CATEGORY_LABELS[c["category"]]
        c["offline_label"] = OFFLINE_LABELS[c["offline_behavior"]]
        if c["category"] == "network_enhanced":
            if offline:
                c["status"] = "unavailable_offline"
            elif not c.get("configured"):
                c["status"] = "unconfigured"
            else:
                c["status"] = "available"
        else:
            c["status"] = "available_local"
    return caps


# ===========================================================================
# 运行位置清单
# ===========================================================================
def inventory():
    conn = get_connectivity()
    edge = _edge_health()
    caps = _capabilities()

    # 近端边缘主机：视觉推理能力的状态跟随运行包可用性
    for c in caps:
        if c["capability_id"] == "edge.vision_inference":
            c["status"] = "available_local" if edge["available"] else "unavailable_local"
            c["runtime_available"] = edge["available"]
            c["edge_error"] = None if edge["available"] else edge.get("error")

    by_loc = {loc: [] for loc in LOCATION_ORDER}
    for c in caps:
        by_loc.setdefault(c["location"], []).append(c)
    locations = []
    for loc in LOCATION_ORDER:
        items = by_loc.get(loc) or []
        if not items:
            continue
        locations.append({
            "location": loc,
            "location_label": LOCATION_LABELS[loc],
            "capability_count": len(items),
            "capabilities": items,
        })

    # 读同期课程/已有系统的目标端模型、接口与性能记录（真实数据源）
    models = []
    for mid in vision_model.MODELS:
        info = vision_model.model_info(mid)
        if info:
            models.append({
                "id": info["id"], "version": info["version"], "role": info["role"],
                "is_real_model": info["is_real_model"], "tasks": info["tasks"],
                "runtime_location": info["runtime_location"],
            })

    return 200, {
        "ok": True,
        "generated_at_utc": _now_iso(),
        "connectivity": conn,
        "edge_service": {
            "available": edge["available"],
            "url": edge.get("url"),
            "error": edge.get("error"),
            "runtime_location": LOC_EDGE,
            "runtime_location_label": LOCATION_LABELS[LOC_EDGE],
            "health": edge.get("health"),
            "perf": (edge.get("health") or {}).get("perf"),
        },
        "locations": locations,
        "models": models,
        "model_source_note": ("模型 id / version / 运行位置读取自 vision_model.MODELS 登记表；"
                              "性能（推理耗时）读取自目标端运行包 /health 与 /perf。"),
        "summary": _summary_counts(caps, conn, edge),
    }


def _summary_counts(caps, conn, edge):
    local = [c for c in caps if c["category"] == "local_basic"]
    net = [c for c in caps if c["category"] == "network_enhanced"]
    local_available = [c for c in local if c["offline_behavior"] in ("works", "degraded")]
    net_unavailable = [c for c in net if c["status"] != "available"]
    return {
        "location_count": len([loc for loc in LOCATION_ORDER
                               if any(c["location"] == loc for c in caps)]),
        "capability_count": len(caps),
        "local_basic_count": len(local),
        "network_enhanced_count": len(net),
        "local_available_count": len(local_available),
        "network_unavailable_count": len(net_unavailable),
        "edge_service_available": bool(edge["available"]),
        "connectivity_mode": conn["mode"],
    }


# ===========================================================================
# 本地/联网能力表
# ===========================================================================
def capability_table():
    conn = get_connectivity()
    caps = _capabilities()
    rows = []
    for c in caps:
        rows.append({
            "capability_id": c["capability_id"],
            "name": c["name"],
            "location": c["location"],
            "location_label": c["location_label"],
            "category": c["category"],
            "category_label": c["category_label"],
            "requires_external_network": c["requires_external_network"],
            "offline_behavior": c["offline_behavior"],
            "offline_label": c["offline_label"],
            "status": c.get("status"),
            "local_alternative": c.get("local_alternative"),
            "unavailable_hint": c.get("unavailable_hint"),
            "must_be_local": bool(c.get("must_be_local")),
            "evidence": c.get("evidence"),
            "evidence_present": c.get("evidence_present"),
        })
    must_local = [c for c in caps if c.get("must_be_local")]
    return 200, {
        "ok": True,
        "generated_at_utc": _now_iso(),
        "connectivity": conn,
        "columns": [
            {"key": "name", "label": "能力"},
            {"key": "location_label", "label": "运行位置"},
            {"key": "category_label", "label": "类别"},
            {"key": "requires_external_network", "label": "需外网"},
            {"key": "offline_label", "label": "断外网后"},
            {"key": "local_alternative", "label": "本地替代 / 说明"},
            {"key": "evidence", "label": "证据"},
        ],
        "rows": rows,
        "must_be_local": [
            {"capability_id": c["capability_id"], "name": c["name"],
             "location_label": c["location_label"], "why": c["detail"]}
            for c in must_local
        ],
        "disclaimer": ("本地基础能力断外网仍可用；联网增强在未配置或断外网时不可用，"
                       "并给出本地替代操作。分数为未校准自评分，不是正确率。"),
    }


# ===========================================================================
# 目标端真实推理接入（落库）
# ===========================================================================
def _save_input(device_id, integration_id, jpeg):
    base = _CFG.get("vision_dir") or os.path.join(_ROOT, "backend", "data", "runtime_infer")
    try:
        sub = os.path.join(base, device_id or "_unknown")
        os.makedirs(sub, exist_ok=True)
        rel = os.path.join(device_id or "_unknown", integration_id + ".jpg")
        full = os.path.join(base, rel)
        tmp = full + ".part"
        with open(tmp, "wb") as f:
            f.write(jpeg)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, full)
        return rel
    except Exception:
        return None


def _record_integration(device_id, snapshot_id, task, result, meta, jpeg, connectivity_mode,
                        source):
    iid = "rti_" + uuid.uuid4().hex[:12]
    rel = _save_input(device_id, iid, jpeg)
    model = result.get("model") or {}
    route = meta["route"]
    rec = {
        "integration_id": iid,
        "device_id": device_id,
        "snapshot_id": snapshot_id,
        "task": task,
        "model_id": model.get("id") or meta.get("model_id"),
        "model_version": model.get("version") or meta.get("model_version"),
        "model_role": model.get("role"),
        "is_real_model": 1 if model.get("is_real_model") else 0,
        "route": route,
        "runtime_location": meta["runtime_location"],
        "runtime_location_label": LOCATION_LABELS.get(meta["runtime_location"]),
        "transport": meta["transport"],
        "endpoint": meta["endpoint"],
        "verification_scope": meta["verification_scope"],
        "target_device_status": "pending",
        "target_device_note": TARGET_DEVICE_NOTE,
        "used_fallback": 1 if meta.get("used_fallback") else 0,
        "fallback_reason": meta.get("fallback_reason"),
        "evidence_kind": result.get("evidence_kind"),
        "counts_as_evidence": (1 if (result.get("evidence_kind") == "real_model"
                                     and route == "edge_host") else 0),
        "label": result.get("label"),
        "label_text": result.get("label_text"),
        "score": result.get("score"),
        "score_kind": result.get("score_kind"),
        "abstained": 1 if result.get("abstained") else 0,
        "abstain_reason": result.get("abstain_reason"),
        "latency_ms": meta.get("latency_ms"),
        "total_ms": meta.get("total_ms"),
        "input_sha256": (result.get("input") or {}).get("sha256"),
        "input_byte_len": (result.get("input") or {}).get("byte_len"),
        "input_width": (result.get("input") or {}).get("width"),
        "input_height": (result.get("input") or {}).get("height"),
        "connectivity_mode": connectivity_mode,
        "source": source,
        "result_json": json.dumps(result, ensure_ascii=False),
        "created_at_utc": _now_iso(),
        "version": 0,
        "input_filename": rel,
    }
    with _LOCK:
        conn = _db()
        try:
            conn.execute("INSERT INTO runtime_integrations (%s) VALUES (%s)"
                         % (", ".join(rec.keys()), ", ".join("?" for _ in rec)),
                         list(rec.values()))
            conn.commit()
        finally:
            conn.close()
    return iid


def target_infer_bytes(device_id, jpeg, task=None, model_id=None, source="upload",
                       snapshot_id=None, allow_fallback=True):
    """把一张 JPEG 交给近端边缘主机的目标端运行包做一次真实推理并落库。

    运行包可用 → route=edge_host（计入目标端真实推理证据）；
    运行包不可用 → 如允许，回退本机进程内推理并标 route=server_inprocess（不计入目标端证据）。
    """
    task = task or vision_model.TASK_USABILITY
    if not jpeg:
        return 400, _err("RUNTIME_NO_IMAGE", "缺少图像字节（body 必须是 JPEG）")
    if jpeg[:2] != b"\xff\xd8":
        return 400, _err("RUNTIME_NOT_JPEG", "body 不是 JPEG（缺 SOI）")

    mode = get_connectivity()["mode"]
    t0 = time.perf_counter()
    edge = _edge_infer(jpeg, task, model_id)
    now = _now_iso()

    if edge.get("ok"):
        result = edge["result"]
        em = edge.get("edge") or {}
        meta = {
            "route": "edge_host",
            "runtime_location": em.get("runtime_location", LOC_EDGE),
            "transport": "http",
            "endpoint": (edge.get("base") or _edge_parts()[2]) + "/infer",
            "verification_scope": "near_end_edge",
            "latency_ms": em.get("latency_ms"),
            "used_fallback": False,
        }
    else:
        fallback_reason = edge.get("error") or "edge_unavailable"
        if not allow_fallback:
            _log_event("target_infer", mode, False, reason="edge_unavailable",
                       detail={"device_id": device_id, "error": fallback_reason})
            return 503, _err(
                "RUNTIME_EDGE_UNAVAILABLE",
                "目标端推理运行包不可用：%s。请启动 backend/edge_infer_service.py，"
                "或允许回退到本机进程内推理。" % fallback_reason,
                retryable=True)

        t1 = time.perf_counter()
        try:
            result = vision_model.predict(jpeg, task, model_id)
        except ValueError as e:
            return 400, _err("RUNTIME_BAD_MODEL_OR_TASK", str(e))
        latency_ms = int((time.perf_counter() - t1) * 1000)
        meta = {
            "route": "server_inprocess",
            "runtime_location": LOC_SERVER,
            "transport": "inproc",
            "endpoint": "in-process vision_model.predict",
            "verification_scope": "server_inprocess_local",
            "latency_ms": latency_ms,
            "used_fallback": True,
            "fallback_reason": fallback_reason,
        }
    meta["total_ms"] = int((time.perf_counter() - t0) * 1000)

    iid = _record_integration(device_id, snapshot_id, task, result, meta, jpeg, mode, source)
    ok = True
    _log_event("target_infer", mode, ok, reason=meta["route"],
               detail={"integration_id": iid, "route": meta["route"],
                       "runtime_location": meta["runtime_location"],
                       "counts_as_evidence": 1 if (result.get("evidence_kind") == "real_model"
                                                   and meta["route"] == "edge_host") else 0})
    status, resp = get_integration(iid)
    body = resp
    body["verification"] = {
        "scope": meta["verification_scope"],
        "scope_label": ("近端边缘验证" if meta["verification_scope"] == "near_end_edge"
                        else "本机进程内验证"),
        "target_device_status": "pending",
        "target_device_note": TARGET_DEVICE_NOTE,
    }
    body["note"] = ("已接入一次目标端推理并落库（runtime_location=%s，route=%s）。"
                    "仅近端边缘主机推理时标为「近端边缘验证」，目标设备验收待补。"
                    % (meta["runtime_location"], meta["route"]))
    if meta.get("used_fallback"):
        body["note"] += "（运行包不可用，已回退本机进程内推理：%s）" % meta.get("fallback_reason")
    return 201, body


def target_infer_snapshot(payload):
    sid = (payload or {}).get("snapshot_id")
    if not sid:
        return 400, _err("RUNTIME_NO_SNAPSHOT", "缺少 snapshot_id")
    getter = _CFG.get("snapshot_get")
    rec = getter(sid) if getter else None
    if not rec:
        return 404, _err("RUNTIME_SNAPSHOT_NOT_FOUND", "没有这个快照: %s" % sid)
    if not rec.get("has_image") or not rec.get("filename"):
        return 409, _err("RUNTIME_SNAPSHOT_NO_IMAGE",
                         "这张快照没有可用图像（state=%s）" % rec.get("state"))
    base = os.path.abspath(_CFG.get("snapshot_dir") or "")
    full = os.path.abspath(os.path.join(base, rec["filename"]))
    if not full.startswith(base + os.sep) or not os.path.isfile(full):
        return 404, _err("RUNTIME_SNAPSHOT_IMAGE_MISSING", "快照图像文件不在磁盘上")
    with open(full, "rb") as f:
        jpeg = f.read()
    device_id = (payload or {}).get("device_id") or rec.get("device_id")
    return target_infer_bytes(
        device_id, jpeg,
        task=(payload or {}).get("task") or vision_model.TASK_USABILITY,
        model_id=(payload or {}).get("model_id"),
        source="snapshot",
        snapshot_id=sid,
        allow_fallback=bool((payload or {}).get("allow_fallback", True)))


def target_infer_latest(payload):
    device_id = (payload or {}).get("device_id")
    if not device_id:
        return 400, _err("RUNTIME_NO_DEVICE", "缺少 device_id")
    getter = _CFG.get("latest_frame")
    frame = getter(device_id) if getter else None
    if not frame or not frame.get("jpeg"):
        return 409, _err("RUNTIME_NO_FRAME",
                         "该设备当前没有画面（未上传过帧），无法做目标端推理。"
                         "请先打开相机预览让设备上传一帧，或改用探针上传一张真实照片。",
                         retryable=True)
    return target_infer_bytes(
        device_id, frame["jpeg"],
        task=(payload or {}).get("task") or vision_model.TASK_USABILITY,
        model_id=(payload or {}).get("model_id"),
        source="web_latest_frame",
        allow_fallback=bool((payload or {}).get("allow_fallback", True)))


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------
def _integration_row(row):
    if row is None:
        return None
    d = dict(row)
    for k in ("is_real_model", "used_fallback", "counts_as_evidence", "abstained"):
        d[k] = bool(d.get(k))
    try:
        d["result"] = json.loads(d.get("result_json") or "{}")
    except ValueError:
        d["result"] = {}
    d.pop("result_json", None)
    d["has_image"] = bool(d.pop("input_filename", None))
    d["runtime_location_label"] = d.get("runtime_location_label") or LOCATION_LABELS.get(d.get("runtime_location"))
    return d


def get_integration(iid):
    with _LOCK:
        conn = _db()
        try:
            r = conn.execute("SELECT * FROM runtime_integrations WHERE integration_id=?",
                             (iid,)).fetchone()
        finally:
            conn.close()
    d = _integration_row(r)
    if d is None:
        return 404, _err("RUNTIME_INTEGRATION_NOT_FOUND", "没有这条接入记录: %s" % iid)
    return 200, {"ok": True, "integration": d}


def list_integrations(device_id=None, limit=20, route=None):
    try:
        limit = max(1, min(int(limit), 200))
    except (TypeError, ValueError):
        limit = 20
    sql = "SELECT * FROM runtime_integrations WHERE 1=1"
    args = []
    if device_id:
        sql += " AND device_id=?"
        args.append(device_id)
    if route:
        sql += " AND route=?"
        args.append(route)
    sql += " ORDER BY created_at_utc DESC, rowid DESC LIMIT ?"
    args.append(limit)
    with _LOCK:
        conn = _db()
        try:
            rows = conn.execute(sql, args).fetchall()
        finally:
            conn.close()
    return 200, {"ok": True, "count": len(rows),
                 "integrations": [_integration_row(r) for r in rows]}


# ===========================================================================
# 本地基础反馈 vs 联网语言增强
# ===========================================================================
def _local_answer(question, device_id):
    fn = _CFG.get("local_query")
    if not fn:
        return None, "local_query 未注入"
    status, resp = fn({"q": question, "device_id": device_id, "parser": "rule"})
    if isinstance(resp, dict) and resp.get("ok"):
        return (resp.get("data") or {}), None
    err = (resp or {}).get("error") if isinstance(resp, dict) else None
    return None, (err.get("message") if isinstance(err, dict) else str(err or "local_query_failed"))


def local_reply(payload):
    question = (payload or {}).get("question") or (payload or {}).get("q") or "查看上次数据"
    device_id = (payload or {}).get("device_id")
    mode = get_connectivity()["mode"]
    data, err = _local_answer(question, device_id)
    if data is None:
        _log_event("local_reply", mode, False, reason="local_failed", detail={"error": err})
        return 502, _err("RUNTIME_LOCAL_FAILED", "本地基础反馈执行失败：%s" % err)
    _log_event("local_reply", mode, True, reason=None, detail={"question": question})
    return 200, {
        "ok": True,
        "enhanced": False,
        "runtime_location": LOC_SERVER,
        "runtime_location_label": "本机后端（本地基础反馈）",
        "mode": mode,
        "question": question,
        "answer": data.get("answer"),
        "intent": data.get("intent"),
        "intent_label": data.get("intent_label"),
        "claim": data.get("claim"),
        "parser": data.get("parser"),
        "note": "本地基础反馈：规则解析 + 固定模板回答，不依赖外部网络；断开外网仍可用。",
    }


def enhanced_reply(payload):
    question = (payload or {}).get("question") or (payload or {}).get("q") or "查看上次数据"
    device_id = (payload or {}).get("device_id")
    conn = get_connectivity()
    mode = conn["mode"]
    llm_ok = bool(_CFG["llm_enabled"]()) if _CFG.get("llm_enabled") else False
    llm_model = _CFG["llm_model"]() if _CFG.get("llm_model") else None

    available = (not conn["simulated_offline"]) and llm_ok
    reason = None
    hint = None
    if conn["simulated_offline"]:
        reason = "external_network_off"
        hint = "外网已断开（模拟）：联网语言增强不可用；已改用本地基础反馈，功能不中断。"
    elif not llm_ok:
        reason = "not_configured"
        hint = ("联网语言增强未配置（NL_LLM_BASE_URL/API_KEY/MODEL 未设置）："
                "已改用本地基础反馈，功能不中断。")

    # 无论增强是否可用，都给出本地基础反馈（真正的"本地操作"，保证功能连续）
    local_data, local_err = _local_answer(question, device_id)

    if available:
        # 联网增强：不带 parser=rule，允许走外部大语言服务
        fn = _CFG.get("local_query")
        status, resp = fn({"q": question, "device_id": device_id})
        if isinstance(resp, dict) and resp.get("ok"):
            data = resp.get("data") or {}
            used_llm = (data.get("parser") == "llm")
            if used_llm:
                _log_event("enhanced_reply", mode, True, reason="llm",
                           detail={"question": question, "model": llm_model})
                return 200, {
                    "ok": True, "enhanced": True, "available": True, "reason": None,
                    "runtime_location": LOC_CLOUD,
                    "runtime_location_label": "云端（外部大语言服务）",
                    "mode": mode, "model": llm_model, "question": question,
                    "answer": data.get("answer"), "intent": data.get("intent"),
                    "claim": data.get("claim"), "parser": data.get("parser"),
                    "note": "联网语言增强已生效（外部大语言服务）。",
                }
            # LLM 配置了但调用失败 → 降级
            notes = " / ".join(data.get("notes") or [])
            reason = "llm_failed"
            hint = "联网语言增强调用失败（%s）：已改用本地基础反馈，功能不中断。" % (notes or "未知原因")

    # 不可用（或增强失败）→ 明确提示 + 本地基础反馈
    _log_event("enhanced_reply", mode, False, reason=reason,
               detail={"question": question, "model": llm_model})
    return 200, {
        "ok": True,
        "enhanced": False,
        "available": False,
        "reason": reason,
        "hint": hint,
        "runtime_location": LOC_SERVER,
        "runtime_location_label": "本机后端（本地基础反馈，联网增强不可用）",
        "mode": mode,
        "model": llm_model,
        "question": question,
        "local_fallback": {
            "answer": (local_data or {}).get("answer"),
            "intent": (local_data or {}).get("intent"),
            "claim": (local_data or {}).get("claim"),
            "parser": (local_data or {}).get("parser"),
            "error": local_err,
        },
        "disclaimer": ("联网语言增强只是「锦上添花」，本地基础反馈才是保底："
                       "断外网/未配置时功能不中断，但表达会更朴素。"),
    }


# ===========================================================================
# 汇总（当堂验证）
# ===========================================================================
def summary(device_id=None):
    conn = get_connectivity()
    edge = _edge_health()
    caps = _capabilities()
    counts = _summary_counts(caps, conn, edge)

    # 目标端真实推理接入记录（route=edge_host 且 real_model）
    with _LOCK:
        conn_db = _db()
        try:
            n_target = conn_db.execute(
                "SELECT COUNT(*) AS n FROM runtime_integrations"
                " WHERE route='edge_host' AND counts_as_evidence=1").fetchone()["n"]
            n_fallback = conn_db.execute(
                "SELECT COUNT(*) AS n FROM runtime_integrations"
                " WHERE route='server_inprocess'").fetchone()["n"]
            last = conn_db.execute(
                "SELECT * FROM runtime_integrations ORDER BY created_at_utc DESC, rowid DESC LIMIT 1"
            ).fetchone()
        finally:
            conn_db.close()

    offline_infer = _event_count("target_infer", mode="offline_simulated", ok_only=True)
    offline_local = _event_count("local_reply", mode="offline_simulated", ok_only=True)
    offline_verified = (offline_infer > 0 and offline_local > 0)

    must_local = [c for c in caps if c.get("must_be_local")]
    return 200, {
        "ok": True,
        "generated_at_utc": _now_iso(),
        "connectivity": conn,
        "counts": counts,
        "target_inference": {
            "edge_host_records": int(n_target),
            "server_inprocess_records": int(n_fallback),
            "at_least_one_real_target_record": bool(n_target > 0),
            "last": _integration_row(last),
        },
        "offline_verification": {
            "verified": bool(offline_verified),
            "offline_infer_events": offline_infer,
            "offline_local_reply_events": offline_local,
            "note": ("断开外网（模拟）后，目标端本地推理与本地基础反馈均成功运行。"
                     if offline_verified else
                     "尚未在「断开外网（模拟）」下跑过本地推理 + 本地反馈；请先切到 offline_simulated 再验证。"),
        },
        "target_device": {
            "status": "pending",
            "verified": False,
            "note": TARGET_DEVICE_NOTE,
        },
        "must_be_local_declared": (
            [{"capability_id": c["capability_id"], "name": c["name"],
              "location_label": c["location_label"]} for c in must_local] or
            [{"capability_id": "device.help_local_feedback",
              "name": "按键求助 → 蜂鸣 / LED 本地反馈",
              "location_label": LOCATION_LABELS[LOC_DEVICE]}]),
        "disclaimer": ("运行位置不混：每条推理带 runtime_location 与 route；"
                       "分数为未校准自评分，不是正确率；目标设备验收待补。"),
    }
