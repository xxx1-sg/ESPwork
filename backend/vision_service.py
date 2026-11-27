# -*- coding: utf-8 -*-
"""vision_service.py —— 第 8/9 周：视觉推理的"系统行为"层（纯标准库 + SQLite）

它把 vision_model.py 的"一次推理结果"接进系统，回答两个问题：
  · 第 8 周：把标签/分数变成**可理解反馈**，并保留"输入—结果—反馈"三者对应；
            低分/未知可重采、可人工纠正；能对照"高分误判 vs 正常样例"。
  · 第 9 周：当视觉结果**不可用**时，触发一次**主动询问**"要不要重拍"，
            并尊重用户选择（确认重拍 / 忽略 / 拒绝），带**冷却时间**，拒绝后不反复打扰。

设计纪律（与前几周一致）
---------------------------------------------------------------------------
1. **不把模型分数写成正确率**：数据库里存的是 `score` + `score_kind`，
   任何汇总/文案都不换算成"准确率"。高分误判对照用的是"人工反馈"，不是编的准确率。
2. **输入—结果—反馈三者对应**：每条推理都存下**输入图像的指纹（sha256）与副本文件**、
   模型结果、以及后续的人工反馈。三者用 `inference_id` 串起来，可逐条复核。
3. **静态标签不进真实推理证据**：`evidence_kind=static_ui_only` 的记录单独计数，
   `counts_as_evidence=0`，汇总里不会被算进"真实推理"。
4. **主动询问要"尊重选择、可冷却"**：用户拒绝/忽略后写入 cooldown，
   冷却期内即便画面再次不可用**也不会再问**——这条是硬约束，自检会钉住。

与 server.py 的耦合全部走 bind() 注入的回调，本模块不 import server（避免两份单例）。
"""

import json
import os
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

import vision_model

__all__ = [
    "bind", "db_init",
    "infer", "infer_bytes", "get_inference", "list_inferences",
    "add_feedback", "recapture", "summary", "models_info", "image_path",
    "list_asks", "get_ask", "respond_ask", "ask_summary",
    "record_task_test", "list_task_tests",
]

_lock = threading.Lock()
_CFG = {
    "db_path": None,
    "snapshot_dir": None,
    "vision_dir": None,
    "snapshot_get": None,       # (sid) -> snapshot dict | None
    "request_snapshot": None,   # (payload) -> (status, resp)
    "utc_now": None,            # () -> ISO8601 Z 字符串
}

# 主动询问冷却时间（秒）。拒绝/忽略/接受后都进入冷却，冷却期内不再打扰。
ASK_COOLDOWN_S = int(os.environ.get("SENSOR_VISION_ASK_COOLDOWN_S", "300"))

_ASKS_FINAL = ("accepted", "declined", "ignored", "expired", "superseded")

# ===========================================================================
# 建表（全部 IF NOT EXISTS，旧库平滑升级；与前几周一样不动任何已有表）
# ===========================================================================
_DDL = """
CREATE TABLE IF NOT EXISTS vision_inferences (
    inference_id      TEXT PRIMARY KEY,
    device_id         TEXT,
    snapshot_id       TEXT,
    task              TEXT NOT NULL,
    model_id          TEXT NOT NULL,
    model_version     TEXT NOT NULL,
    model_role        TEXT,
    is_real_model     INTEGER NOT NULL DEFAULT 0,
    requested_model   TEXT,
    fallback_reason   TEXT,
    evidence_kind     TEXT NOT NULL DEFAULT 'real_model',
    label             TEXT,
    label_text        TEXT,
    score             REAL,
    abstained         INTEGER NOT NULL DEFAULT 0,
    abstain_reason    TEXT,
    top_json          TEXT,
    thresholds_json   TEXT,
    metrics_json      TEXT,
    seen              TEXT,
    uncertain         TEXT,
    limits            TEXT,
    explain           TEXT,
    input_sha256      TEXT,
    input_width       INTEGER,
    input_height      INTEGER,
    input_byte_len    INTEGER,
    input_filename    TEXT,                -- 相对 vision_dir 的副本（保证"输入"这一副本不会因清理而丢）
    source            TEXT,                -- live / sim / replay / upload / static
    simulated         INTEGER NOT NULL DEFAULT 0,
    counts_as_evidence INTEGER NOT NULL DEFAULT 1,
    latency_ms        INTEGER,
    created_at_utc    TEXT NOT NULL,
    version           INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_vinf_dev  ON vision_inferences(device_id, created_at_utc DESC);
CREATE INDEX IF NOT EXISTS idx_vinf_task ON vision_inferences(task);

CREATE TABLE IF NOT EXISTS vision_feedback (
    feedback_id     TEXT PRIMARY KEY,
    inference_id    TEXT NOT NULL,
    action          TEXT NOT NULL,          -- confirm / correct / reject / recapture_requested
    corrected_label TEXT,
    note            TEXT,
    actor           TEXT,
    model_label     TEXT,
    model_score     REAL,
    changed         INTEGER NOT NULL DEFAULT 0,  -- 1 = 与模型结论不同（判为误判）
    at_utc          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_vfb_inf ON vision_feedback(inference_id, at_utc DESC);

CREATE TABLE IF NOT EXISTS proactive_asks (
    ask_id                TEXT PRIMARY KEY,
    device_id             TEXT,
    inference_id          TEXT,
    snapshot_id           TEXT,
    trigger_kind          TEXT NOT NULL,      -- vision_unusable / low_score / manual
    reason                TEXT,
    question              TEXT NOT NULL,
    status                TEXT NOT NULL,      -- pending/accepted/declined/ignored/expired/superseded
    priority              INTEGER NOT NULL DEFAULT 100,
    asked_at_utc          TEXT NOT NULL,
    answered_at_utc       TEXT,
    answered_by           TEXT,
    recapture_snapshot_id TEXT,
    cooldown_until_utc    TEXT,
    attempt               INTEGER NOT NULL DEFAULT 1,
    version               INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_ask_dev    ON proactive_asks(device_id, asked_at_utc DESC);
CREATE INDEX IF NOT EXISTS idx_ask_status ON proactive_asks(status);

CREATE TABLE IF NOT EXISTS task_test_runs (
    run_id           TEXT PRIMARY KEY,
    device_id        TEXT,
    outcome          TEXT,
    steps_json       TEXT,
    issues_json      TEXT,
    started_at_utc   TEXT,
    finished_at_utc  TEXT
);
CREATE INDEX IF NOT EXISTS idx_ttr_dev ON task_test_runs(device_id, started_at_utc DESC);
"""


# ===========================================================================
# 基础设施
# ===========================================================================
def bind(**kw):
    """由 server.py 注入运行时依赖（与 voice_pipeline.bind 同一种做法）。"""
    for k, v in kw.items():
        if k in _CFG:
            _CFG[k] = v
    for k in ("snapshot_dir", "vision_dir"):
        if _CFG.get(k):
            os.makedirs(_CFG[k], exist_ok=True)


def db_init(conn):
    """由 server.db_init() 调用，建本周的表。"""
    conn.executescript(_DDL)
    conn.commit()


def _db():
    path = _CFG["db_path"]
    if not path:
        raise RuntimeError("vision_service 未 bind(db_path=...)")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _now_iso():
    fn = _CFG.get("utc_now")
    if fn:
        return fn()
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _parse_iso(s):
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
    except ValueError:
        try:
            return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            return None


def _new_id(prefix):
    return prefix + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + \
        "-" + uuid.uuid4().hex[:6]


def _error(code, message, retryable=False, **extra):
    e = {"code": code, "message": message, "retryable": bool(retryable)}
    e.update(extra)
    return {"ok": False, "error": e}


def _dump(obj):
    return json.dumps(obj, ensure_ascii=False)


def _load(s, default):
    if not s:
        return default
    try:
        return json.loads(s)
    except (ValueError, TypeError):
        return default


# ===========================================================================
# 输入副本：每条推理都把"当时那张图的字节"复制一份留证
# ===========================================================================
def _save_input(device_id, iid, jpeg):
    base = _CFG["vision_dir"]
    dev = (device_id or "_anon").replace("/", "_").replace("\\", "_")
    folder = os.path.join(base, dev)
    os.makedirs(folder, exist_ok=True)
    rel = "%s/%s.jpg" % (dev, iid)
    abs_path = os.path.join(base, rel)
    tmp = abs_path + ".part"
    with open(tmp, "wb") as f:
        f.write(jpeg)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, abs_path)
    return rel


# ===========================================================================
# 行 → dict
# ===========================================================================
def _row(row, latest_feedback=None):
    if row is None:
        return None
    d = dict(row)
    for k in ("is_real_model", "abstained", "simulated", "counts_as_evidence"):
        d[k] = bool(d.get(k))
    d["top"] = _load(d.pop("top_json", None), [])
    d["thresholds"] = _load(d.pop("thresholds_json", None), {})
    d["metrics"] = _load(d.pop("metrics_json", None), {})
    d["model"] = vision_model.model_info(d.get("model_id")) or {
        "id": d.get("model_id"), "version": d.get("model_version"),
        "role": d.get("model_role"), "is_real_model": d.get("is_real_model"),
    }
    d["score_kind"] = ("static_ui_only" if d.get("evidence_kind") == "static_ui_only"
                       else "uncalibrated_model_score")
    d["score_note"] = ("静态标签，仅界面联调，不代表任何正确率。"
                       if d.get("evidence_kind") == "static_ui_only"
                       else "模型自评分，未经校准，不等于现实正确率。")
    d["has_image"] = bool(d.get("input_filename"))
    d["image_url"] = ("/api/v1/vision/inference/%s/image" % d["inference_id"]
                      if d["has_image"] else None)
    d["latest_feedback"] = latest_feedback
    d["judgement"] = _judgement_from_feedback(latest_feedback)
    return d


def _judgement_from_feedback(fb):
    if not fb:
        return None
    action = fb.get("action")
    if action == "confirm":
        return "confirmed"
    if action in ("correct", "reject"):
        return "misjudged" if fb.get("changed") else "confirmed"
    return action


def _latest_feedback(inference_id):
    with _lock:
        conn = _db()
        try:
            r = conn.execute(
                "SELECT * FROM vision_feedback WHERE inference_id=? "
                "ORDER BY at_utc DESC, rowid DESC LIMIT 1", (inference_id,)).fetchone()
        finally:
            conn.close()
    return dict(r) if r else None


# ===========================================================================
# 推理
# ===========================================================================
def infer(snapshot_id, device_id=None, task=vision_model.TASK_USABILITY,
          model_id=None, source=None):
    """对一张**已存在的按需快照**做推理（最常见；输入=那次采集的真实证据）。"""
    if not snapshot_id:
        return 400, _error("BAD_REQUEST", "缺少 snapshot_id（推理必须指向一张已采集的画面）")
    getter = _CFG.get("snapshot_get")
    rec = getter(snapshot_id) if getter else None
    if rec is None:
        return 404, _error("VISION_SNAPSHOT_NOT_FOUND",
                           "没有这个快照: %s（先按需采集一张，再推理）" % snapshot_id)
    if not rec.get("has_image") or not rec.get("filename"):
        return 409, _error("VISION_SNAPSHOT_NO_IMAGE",
                           "这张快照没有可用图像（state=%s），无法推理" % rec.get("state"))
    base = os.path.abspath(_CFG["snapshot_dir"])
    full = os.path.abspath(os.path.join(base, rec["filename"]))
    if not full.startswith(base + os.sep) or not os.path.isfile(full):
        return 404, _error("VISION_SNAPSHOT_IMAGE_MISSING", "快照图像文件不在磁盘上")
    with open(full, "rb") as f:
        jpeg = f.read()

    simulated = bool(rec.get("simulated"))
    is_replay = bool(rec.get("is_replay"))
    src = source or ("replay" if is_replay else ("sim" if simulated else "live"))
    return _do_infer(device_id or rec.get("device_id"), jpeg, task, model_id,
                     source=src, snapshot_id=rec.get("snapshot_id"),
                     simulated=simulated, is_replay=is_replay)


def infer_bytes(device_id, jpeg, task=vision_model.TASK_USABILITY, model_id=None,
                source="upload", simulated=False):
    """对一段**直接上传的 JPEG**做推理（备用路径/探针用；不依赖设备链路）。"""
    if not jpeg:
        return 400, _error("BAD_REQUEST", "缺少图像字节（body 必须是 JPEG）")
    if jpeg[:2] != b"\xff\xd8":
        return 400, _error("VISION_NOT_JPEG", "body 不是 JPEG（缺 SOI）")
    return _do_infer(device_id, jpeg, task, model_id, source=source,
                     snapshot_id=None, simulated=bool(simulated), is_replay=False)


def _do_infer(device_id, jpeg, task, model_id, source, snapshot_id,
              simulated, is_replay):
    t0 = time.perf_counter()
    try:
        result = vision_model.predict(jpeg, task, model_id)
    except ValueError as e:
        return 400, _error("VISION_BAD_MODEL_OR_TASK", str(e))
    latency_ms = int((time.perf_counter() - t0) * 1000)

    iid = _new_id("vin")
    rel = _save_input(device_id, iid, jpeg)
    evidence_kind = result["evidence_kind"]
    counts = 0 if (simulated or is_replay or evidence_kind != "real_model") else 1

    rec = {
        "inference_id": iid,
        "device_id": device_id,
        "snapshot_id": snapshot_id,
        "task": task,
        "model_id": result["model"]["id"],
        "model_version": result["model"]["version"],
        "model_role": result["model"]["role"],
        "is_real_model": 1 if result["model"]["is_real_model"] else 0,
        "requested_model": result.get("requested_model"),
        "fallback_reason": result.get("fallback_reason"),
        "evidence_kind": evidence_kind,
        "label": result.get("label"),
        "label_text": result.get("label_text"),
        "score": result.get("score"),
        "abstained": 1 if result.get("abstained") else 0,
        "abstain_reason": result.get("abstain_reason"),
        "top_json": _dump(result.get("top") or []),
        "thresholds_json": _dump(result.get("thresholds") or {}),
        "metrics_json": _dump(result.get("metrics") or {}),
        "seen": result.get("seen"),
        "uncertain": result.get("uncertain"),
        "limits": result.get("limits"),
        "explain": result.get("explain"),
        "input_sha256": result["input"].get("sha256"),
        "input_width": result["input"].get("width"),
        "input_height": result["input"].get("height"),
        "input_byte_len": result["input"].get("byte_len"),
        "input_filename": rel,
        "source": source,
        "simulated": 1 if simulated else 0,
        "counts_as_evidence": counts,
        "latency_ms": latency_ms,
        "created_at_utc": _now_iso(),
        "version": 0,
    }
    with _lock:
        conn = _db()
        try:
            conn.execute("INSERT INTO vision_inferences (%s) VALUES (%s)"
                         % (", ".join(rec.keys()), ", ".join("?" for _ in rec)),
                         list(rec.values()))
            conn.commit()
        finally:
            conn.close()

    out = _row_from_id(iid)
    resp = {"ok": True, "inference": out}
    decision = _maybe_ask(out)
    resp["ask_decision"] = decision.get("reason")
    if decision.get("ask"):
        resp["proactive_ask"] = decision["ask"]
    print("[vision] %s task=%s model=%s label=%s score=%s abstain=%s evidence=%s "
          "src=%s latency=%dms ask=%s"
          % (iid, task, rec["model_id"], rec["label"], rec["score"],
             rec["abstained"], evidence_kind, source, latency_ms, decision.get("reason")))
    return 201, resp


def _row_from_id(iid):
    with _lock:
        conn = _db()
        try:
            r = conn.execute("SELECT * FROM vision_inferences WHERE inference_id=?",
                             (iid,)).fetchone()
        finally:
            conn.close()
    return _row(r, _latest_feedback(iid))


def get_inference(iid):
    out = _row_from_id(iid)
    if out is None:
        return 404, _error("VISION_INFERENCE_NOT_FOUND", "没有这条推理记录: %s" % iid)
    return 200, {"ok": True, "inference": out}


def list_inferences(device_id=None, task=None, limit=20):
    try:
        limit = max(1, min(int(limit), 200))
    except (TypeError, ValueError):
        limit = 20
    sql = "SELECT * FROM vision_inferences WHERE 1=1"
    args = []
    if device_id:
        sql += " AND device_id=?"
        args.append(device_id)
    if task:
        sql += " AND task=?"
        args.append(task)
    sql += " ORDER BY created_at_utc DESC, rowid DESC LIMIT ?"
    args.append(limit)
    with _lock:
        conn = _db()
        try:
            rows = conn.execute(sql, args).fetchall()
        finally:
            conn.close()
    items = []
    for r in rows:
        iid = r["inference_id"]
        items.append(_row(r, _latest_feedback(iid)))
    return 200, {"ok": True, "count": len(items), "inferences": items}


def image_path(iid):
    with _lock:
        conn = _db()
        try:
            r = conn.execute("SELECT inference_id, input_filename FROM vision_inferences "
                             "WHERE inference_id=?", (iid,)).fetchone()
        finally:
            conn.close()
    if r is None:
        return None, None
    rel = r["input_filename"]
    if not rel:
        return dict(r), None
    base = os.path.abspath(_CFG["vision_dir"])
    full = os.path.abspath(os.path.join(base, rel))
    if not full.startswith(base + os.sep) or not os.path.isfile(full):
        return dict(r), None
    return dict(r), full


# ===========================================================================
# 人工纠正 / 反馈
# ===========================================================================
def add_feedback(iid, payload):
    payload = payload or {}
    with _lock:
        conn = _db()
        try:
            r = conn.execute("SELECT * FROM vision_inferences WHERE inference_id=?",
                             (iid,)).fetchone()
        finally:
            conn.close()
    if r is None:
        return 404, _error("VISION_INFERENCE_NOT_FOUND", "没有这条推理记录: %s" % iid)
    task = r["task"]
    action = payload.get("action") or "confirm"
    if action not in ("confirm", "correct", "reject", "recapture_requested"):
        return 400, _error("VISION_BAD_ACTION",
                           "action 只能是 confirm/correct/reject/recapture_requested（收到 %r）"
                           % action)
    corrected = payload.get("corrected_label")
    labels = vision_model.labels_for(task)
    if action == "correct":
        if corrected not in labels:
            return 400, _error("VISION_BAD_LABEL",
                               "corrected_label 必须是 %s 之一（收到 %r）" % (labels, corrected))

    model_label = r["label"]
    model_score = r["score"]
    changed = 0
    if action == "correct" and corrected != model_label:
        changed = 1
    elif action == "reject":
        changed = 1

    fid = _new_id("vfb")
    fbrec = {
        "feedback_id": fid,
        "inference_id": iid,
        "action": action,
        "corrected_label": corrected,
        "note": (payload.get("note") or "")[:500],
        "actor": (payload.get("actor") or payload.get("by") or "")[:120],
        "model_label": model_label,
        "model_score": model_score,
        "changed": changed,
        "at_utc": _now_iso(),
    }
    with _lock:
        conn = _db()
        try:
            conn.execute("INSERT INTO vision_feedback (%s) VALUES (%s)"
                         % (", ".join(fbrec.keys()), ", ".join("?" for _ in fbrec)),
                         list(fbrec.values()))
            conn.commit()
        finally:
            conn.close()

    fb = _latest_feedback(iid)
    return 200, {
        "ok": True,
        "feedback": fb,
        "judgement": _judgement_from_feedback(fb),
        "inference": _row_from_id(iid),
        "note": ("已记录人工纠正：模型判断为「%s」，人工改为「%s」。这条会进入'高分误判 vs 正常样例'对照。"
                 % (vision_model.label_text(task, model_label),
                    vision_model.label_text(task, corrected))
                 if changed else "已记录反馈。"),
    }


# ===========================================================================
# 重新采集（低分/未知/误判后）
# ===========================================================================
def recapture(iid, payload):
    payload = payload or {}
    with _lock:
        conn = _db()
        try:
            r = conn.execute("SELECT * FROM vision_inferences WHERE inference_id=?",
                             (iid,)).fetchone()
        finally:
            conn.close()
    if r is None:
        return 404, _error("VISION_INFERENCE_NOT_FOUND", "没有这条推理记录: %s" % iid)
    device = payload.get("device_id") or r["device_id"]
    if not device:
        return 400, _error("BAD_REQUEST", "缺少 device_id，无法重新采集")

    # 记录一次"重采请求"（不改判模型对错，只是一种动作留痕）
    add_feedback(iid, {"action": "recapture_requested",
                       "actor": payload.get("by") or "ui",
                       "note": "低分/未知/误判后触发重新采集"})

    fn = _CFG.get("request_snapshot")
    if not fn:
        return 503, _error("RECAPTURE_UNAVAILABLE", "后端未接通快照能力，暂时无法重新采集")
    status, resp = fn({
        "device_id": device, "mode": "qvga", "trigger": "vision_recapture",
        "reason": "重新采集（源自推理 %s）" % iid,
        "requested_by": payload.get("by") or "ui",
    })
    snap = (resp or {}).get("snapshot") or {}
    if status in (200, 202):
        return 202, {
            "ok": True,
            "original_inference": iid,
            "recapture_snapshot": snap,
            "note": "已登记一次重新采集。等设备取图后，对新的快照再做一次推理即可形成闭环。",
        }
    return status, {
        "ok": False,
        "original_inference": iid,
        "error": (resp or {}).get("error") or {"code": "RECAPTURE_FAILED", "message": "重新采集未成行"},
        "snapshot": snap or None,
    }


# ===========================================================================
# 汇总：真实/静态分开；高分误判 vs 正常样例对照
# ===========================================================================
def summary(device_id=None):
    sql = "SELECT * FROM vision_inferences WHERE 1=1"
    args = []
    if device_id:
        sql += " AND device_id=?"
        args.append(device_id)
    sql += " ORDER BY created_at_utc DESC, rowid DESC"
    with _lock:
        conn = _db()
        try:
            rows = conn.execute(sql, args).fetchall()
            fbs = conn.execute("SELECT * FROM vision_feedback ORDER BY at_utc DESC").fetchall()
        finally:
            conn.close()

    by_task, by_label = {}, {}
    abstained = low_score = 0
    real_ev = sim = replay = static_ui = 0
    total = len(rows)
    for r in rows:
        by_task[r["task"]] = by_task.get(r["task"], 0) + 1
        key = r["label"] if r["label"] else "(abstain)"
        by_label[key] = by_label.get(key, 0) + 1
        if r["abstained"]:
            abstained += 1
        if r["score"] is not None and not r["abstained"] \
                and r["score"] < vision_model.HIGH_SCORE_AT:
            low_score += 1
        ek = r["evidence_kind"]
        if ek == "static_ui_only":
            static_ui += 1
        elif r["source"] == "replay":
            replay += 1
        elif r["simulated"]:
            sim += 1
        elif r["is_real_model"] and r["counts_as_evidence"]:
            real_ev += 1

    # feedback 按 inference 归并
    fb_by_inf = {}
    for fb in fbs:
        fb_by_inf.setdefault(fb["inference_id"], []).append(dict(fb))

    confirmed = corrected = rejected = recapture_req = 0
    high_total = high_misjudged = high_correct = 0
    misjudged_samples, normal_samples = [], []
    index = {r["inference_id"]: r for r in rows}
    for iid, flist in fb_by_inf.items():
        for fb in flist:
            a = fb["action"]
            if a == "confirm":
                confirmed += 1
            elif a == "correct":
                corrected += 1
            elif a == "reject":
                rejected += 1
            elif a == "recapture_requested":
                recapture_req += 1
        # 用"最新一条判断性反馈"来定样例性质
        judged = [f for f in flist if f["action"] in ("confirm", "correct", "reject")]
        if not judged:
            continue
        newest = judged[0]
        r = index.get(iid)
        if r is None:
            continue
        is_high = (r["score"] is not None and r["score"] >= vision_model.HIGH_SCORE_AT)
        if is_high:
            high_total += 1
            if newest["changed"]:
                high_misjudged += 1
                misjudged_samples.append(_sample(iid, r, newest))
            else:
                high_correct += 1
                normal_samples.append(_sample(iid, r, newest))

    return 200, {
        "ok": True,
        "device_id": device_id,
        "server_time_utc": _now_iso(),
        "total": total,
        "by_task": by_task,
        "by_label": by_label,
        "abstained": abstained,
        "low_score": low_score,
        "evidence": {
            "real_model": real_ev,
            "simulated": sim,
            "replayed": replay,
            "static_ui_only": static_ui,
            "note": "真实推理只统计教师基线/已就绪学生模型的记录；模拟、回放、静态标签分开计数，不充数。",
        },
        "feedback": {
            "confirmed": confirmed, "corrected": corrected,
            "rejected": rejected, "recapture_requested": recapture_req,
        },
        "comparison": {
            "high_score_total": high_total,
            "high_score_misjudged": high_misjudged,
            "high_score_correct": high_correct,
            "definition": "高分误判 = 模型自评分 ≥ %.2f 但人工纠正为错误；正常样例 = 同分数段内人工确认正确。"
                          % vision_model.HIGH_SCORE_AT,
            "misjudged_samples": misjudged_samples[:5],
            "normal_samples": normal_samples[:5],
        },
        "thresholds": {"abstain_below": vision_model.ABSTAIN_BELOW,
                       "high_score_at": vision_model.HIGH_SCORE_AT},
        "note": "分数是未校准的模型自评分，本汇总不把它换算成任何现实正确率。",
    }


def _sample(iid, r, fb):
    return {
        "inference_id": iid,
        "task": r["task"],
        "model_label": r["label"],
        "model_score": r["score"],
        "human_label": fb.get("corrected_label") or ("正确" if fb["action"] == "confirm" else "错误"),
        "feedback_action": fb["action"],
        "at_utc": fb["at_utc"],
        "explain": r["explain"],
    }


def models_info():
    return 200, {
        "ok": True,
        "tasks": [
            {"task": t, "name": v["name"], "labels": v["labels"],
             "default_model": v["default_model"], "note": v["note"]}
            for t, v in vision_model.TASKS.items()
        ],
        "models": [vision_model.model_info(mid) for mid in vision_model.MODELS],
        "thresholds": {"abstain_below": vision_model.ABSTAIN_BELOW,
                       "high_score_at": vision_model.HIGH_SCORE_AT},
        "note": "分数是模型自评分，未经校准；场景粗分类不能用于判断精确位置或人身安全。",
    }


# ===========================================================================
# 第 9 周：主动询问
# ===========================================================================
def _ask_row(row):
    if row is None:
        return None
    d = dict(row)
    d["is_final"] = d.get("status") in _ASKS_FINAL
    return d


def _asks_for(where, args, limit=50):
    sql = "SELECT * FROM proactive_asks WHERE " + where + \
        " ORDER BY asked_at_utc DESC, rowid DESC LIMIT ?"
    with _lock:
        conn = _db()
        try:
            rows = conn.execute(sql, args + [limit]).fetchall()
        finally:
            conn.close()
    return [_ask_row(r) for r in rows]


def list_asks(device_id=None, status=None, limit=20):
    try:
        limit = max(1, min(int(limit), 200))
    except (TypeError, ValueError):
        limit = 20
    conds, args = ["1=1"], []
    if device_id:
        conds.append("device_id=?")
        args.append(device_id)
    if status:
        conds.append("status=?")
        args.append(status)
    items = _asks_for(" AND ".join(conds), args, limit)
    return 200, {"ok": True, "count": len(items), "asks": items}


def get_ask(ask_id):
    with _lock:
        conn = _db()
        try:
            r = conn.execute("SELECT * FROM proactive_asks WHERE ask_id=?",
                             (ask_id,)).fetchone()
        finally:
            conn.close()
    if r is None:
        return 404, _error("ASK_NOT_FOUND", "没有这条主动询问: %s" % ask_id)
    return 200, {"ok": True, "ask": _ask_row(r)}


def _has_pending(device_id):
    if not device_id:
        return False
    with _lock:
        conn = _db()
        try:
            r = conn.execute("SELECT 1 FROM proactive_asks WHERE device_id=? AND status='pending' "
                             "LIMIT 1", (device_id,)).fetchone()
        finally:
            conn.close()
    return r is not None


def _ask_exists_for_inference(inference_id):
    with _lock:
        conn = _db()
        try:
            r = conn.execute("SELECT 1 FROM proactive_asks WHERE inference_id=? LIMIT 1",
                             (inference_id,)).fetchone()
        finally:
            conn.close()
    return r is not None


def _latest_cooldown(device_id):
    if not device_id:
        return None
    with _lock:
        conn = _db()
        try:
            r = conn.execute(
                "SELECT cooldown_until_utc FROM proactive_asks WHERE device_id=? "
                "AND cooldown_until_utc IS NOT NULL "
                "ORDER BY cooldown_until_utc DESC LIMIT 1", (device_id,)).fetchone()
        finally:
            conn.close()
    return _parse_iso(r["cooldown_until_utc"]) if r else None


def _trigger_of(inf):
    """判断这条推理是否触发"主动询问"。返回 (bool, trigger_kind, reason)。"""
    task = inf.get("task")
    label = inf.get("label")
    if inf.get("abstained"):
        return True, "low_score", "模型未能给出确定结论（%s）" % (inf.get("abstain_reason") or "分数不足")
    if task == vision_model.TASK_USABILITY and label == "occluded":
        return True, "vision_unusable", "画面不可用（疑似遮挡）"
    if task == vision_model.TASK_SCENE and label == "flat":
        return True, "vision_unusable", "画面几乎无纹理"
    return False, None, None


def _question_for(inf, kind):
    if kind == "low_score":
        return "这次画面看得不太准（模型给不出确定结论）。要不要重拍一张？"
    if inf.get("task") == vision_model.TASK_SCENE:
        return "这次画面几乎没有可看的纹理。要不要重拍一张？"
    return "这次没看清现场（画面疑似被遮挡）。要不要重拍一张？"


def _maybe_ask(inf):
    """推理完成后，按"事件触发 + 条件 + 冷却"决定是否主动询问。"""
    if not inf:
        return {"asked": False, "reason": "no_inference"}
    ok, kind, reason = _trigger_of(inf)
    if not ok:
        return {"asked": False, "reason": "not_unusable"}
    device = inf.get("device_id")
    if not device:
        return {"asked": False, "reason": "no_device"}
    if inf.get("evidence_kind") == "static_ui_only":
        return {"asked": False, "reason": "static_ui_only_no_real_event"}
    if _ask_exists_for_inference(inf["inference_id"]):
        return {"asked": False, "reason": "already_asked_for_this_inference"}
    if _has_pending(device):
        return {"asked": False, "reason": "already_pending_ask"}
    cd = _latest_cooldown(device)
    now = datetime.now(timezone.utc)
    if cd is not None and now < cd:
        return {"asked": False,
                "reason": "cooldown_until %s（用户已拒绝/忽略过，冷却期内不再打扰）"
                          % cd.strftime("%Y-%m-%dT%H:%M:%SZ")}
    ask = _create_ask(device, inf, kind, reason)
    return {"asked": True, "reason": "triggered:" + kind, "ask": ask}


def _create_ask(device_id, inf, kind, reason):
    ask_id = _new_id("ask")
    priority = 120 if kind == "low_score" else 110
    with _lock:
        conn = _db()
        try:
            attempt = conn.execute("SELECT COUNT(*) AS n FROM proactive_asks WHERE device_id=?",
                                   (device_id,)).fetchone()["n"] + 1
        finally:
            conn.close()
    rec = {
        "ask_id": ask_id,
        "device_id": device_id,
        "inference_id": inf.get("inference_id"),
        "snapshot_id": inf.get("snapshot_id"),
        "trigger_kind": kind,
        "reason": reason,
        "question": _question_for(inf, kind),
        "status": "pending",
        "priority": priority,
        "asked_at_utc": _now_iso(),
        "attempt": attempt,
        "version": 0,
    }
    with _lock:
        conn = _db()
        try:
            conn.execute("INSERT INTO proactive_asks (%s) VALUES (%s)"
                         % (", ".join(rec.keys()), ", ".join("?" for _ in rec)),
                         list(rec.values()))
            conn.commit()
        finally:
            conn.close()
    print("[vision] 主动询问 %s device=%s kind=%s reason=%s" % (ask_id, device_id, kind, reason))
    with _lock:
        conn = _db()
        try:
            r = conn.execute("SELECT * FROM proactive_asks WHERE ask_id=?", (ask_id,)).fetchone()
        finally:
            conn.close()
    return _ask_row(r)


def respond_ask(ask_id, payload):
    """用户回应主动询问。★ 尊重选择：拒绝/忽略不重拍，且进入冷却。"""
    payload = payload or {}
    action = payload.get("action")
    if action not in ("accept", "decline", "ignore"):
        return 400, _error("ASK_BAD_ACTION", "action 只能是 accept/decline/ignore（收到 %r）" % action)
    with _lock:
        conn = _db()
        try:
            r = conn.execute("SELECT * FROM proactive_asks WHERE ask_id=?", (ask_id,)).fetchone()
        finally:
            conn.close()
    if r is None:
        return 404, _error("ASK_NOT_FOUND", "没有这条主动询问: %s" % ask_id)
    if r["status"] != "pending":
        return 409, _error("ASK_ALREADY_ANSWERED",
                           "这条询问已经处理过（%s），不再重复打扰" % r["status"],
                           ask=_ask_row(r))

    status = {"accept": "accepted", "decline": "declined", "ignore": "ignored"}[action]
    now = datetime.now(timezone.utc)
    cooldown_until = (now + timedelta(seconds=ASK_COOLDOWN_S)).strftime(
        "%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    recapture_sid = None
    recapture_resp = None
    if action == "accept":
        fn = _CFG.get("request_snapshot")
        if fn:
            st, rp = fn({"device_id": r["device_id"], "mode": "qvga",
                         "trigger": "vision_recapture",
                         "reason": "用户同意重拍（源自询问 %s）" % ask_id,
                         "requested_by": payload.get("by") or "user"})
            recapture_resp = rp
            if st in (200, 202):
                recapture_sid = ((rp or {}).get("snapshot") or {}).get("snapshot_id")

    with _lock:
        conn = _db()
        try:
            conn.execute(
                "UPDATE proactive_asks SET status=?, answered_at_utc=?, answered_by=?, "
                "recapture_snapshot_id=?, cooldown_until_utc=?, version=version+1 "
                "WHERE ask_id=?",
                (status, _now_iso(), (payload.get("by") or "user")[:120],
                 recapture_sid, cooldown_until, ask_id))
            conn.commit()
            r2 = conn.execute("SELECT * FROM proactive_asks WHERE ask_id=?", (ask_id,)).fetchone()
        finally:
            conn.close()

    out = {
        "ok": True,
        "ask": _ask_row(r2),
        "user_choice": {"accept": "同意重拍", "decline": "不用重拍", "ignore": "忽略"}[action],
        "cooldown_until_utc": cooldown_until,
        "cooldown_s": ASK_COOLDOWN_S,
        "note": ("已按用户选择处理：%s。冷却 %d 秒内即使画面再次不可用也不会再询问。"
                 % ({"accept": "开始重拍", "decline": "不再重拍", "ignore": "已忽略"}[action],
                    ASK_COOLDOWN_S)),
    }
    if recapture_sid:
        out["recapture_snapshot"] = (recapture_resp or {}).get("snapshot")
    elif action == "accept":
        out["recapture_error"] = (recapture_resp or {}).get("error") or {
            "code": "RECAPTURE_FAILED", "message": "同意重拍但当前无法下发采集（设备可能离线）"}
    return 200, out


def ask_summary(device_id=None):
    conds, args = ["1=1"], []
    if device_id:
        conds.append("device_id=?")
        args.append(device_id)
    where = " AND ".join(conds)
    with _lock:
        conn = _db()
        try:
            rows = conn.execute("SELECT * FROM proactive_asks WHERE " + where, args).fetchall()
        finally:
            conn.close()
    by_status = {}
    for r in rows:
        by_status[r["status"]] = by_status.get(r["status"], 0) + 1
    pending = [_ask_row(r) for r in rows if r["status"] == "pending"]
    return 200, {
        "ok": True,
        "device_id": device_id,
        "total": len(rows),
        "by_status": by_status,
        "pending": sorted(pending, key=lambda x: x["asked_at_utc"], reverse=True)[:10],
        "cooldown_s": ASK_COOLDOWN_S,
        "note": "用户拒绝/忽略/接受后都进入冷却，冷却期内不再重复打扰。",
    }


# ===========================================================================
# 第 9 周：完整任务测试原始记录 + 问题归因（模型 / 端侧 / 交互）
# ===========================================================================
_ISSUE_CATEGORIES = ("model", "endpoint", "interaction", "other")


def record_task_test(payload):
    payload = payload or {}
    steps = payload.get("steps") or []
    issues = payload.get("issues") or []
    if not isinstance(steps, list) or not isinstance(issues, list):
        return 400, _error("BAD_REQUEST", "steps / issues 必须是数组")
    for it in issues:
        if not isinstance(it, dict):
            return 400, _error("BAD_REQUEST", "issues 里每一项必须是对象")
        if it.get("category") not in _ISSUE_CATEGORIES:
            return 400, _error("BAD_REQUEST",
                               "issue.category 只能是 %s（收到 %r）"
                               % (_ISSUE_CATEGORIES, it.get("category")))
    run_id = _new_id("vtt")
    rec = {
        "run_id": run_id,
        "device_id": payload.get("device_id"),
        "outcome": payload.get("outcome") or "unknown",
        "steps_json": _dump(steps),
        "issues_json": _dump(issues),
        "started_at_utc": payload.get("started_at_utc") or _now_iso(),
        "finished_at_utc": payload.get("finished_at_utc") or _now_iso(),
    }
    with _lock:
        conn = _db()
        try:
            conn.execute("INSERT INTO task_test_runs (%s) VALUES (%s)"
                         % (", ".join(rec.keys()), ", ".join("?" for _ in rec)),
                         list(rec.values()))
            conn.commit()
        finally:
            conn.close()
    return 201, {"ok": True, "run": _task_test_row(rec, parse=True)}


def list_task_tests(device_id=None, limit=20):
    try:
        limit = max(1, min(int(limit), 200))
    except (TypeError, ValueError):
        limit = 20
    sql = "SELECT * FROM task_test_runs WHERE 1=1"
    args = []
    if device_id:
        sql += " AND device_id=?"
        args.append(device_id)
    sql += " ORDER BY started_at_utc DESC, rowid DESC LIMIT ?"
    args.append(limit)
    with _lock:
        conn = _db()
        try:
            rows = conn.execute(sql, args).fetchall()
        finally:
            conn.close()
    items = [_task_test_row(dict(r), parse=True) for r in rows]
    return 200, {"ok": True, "count": len(items), "runs": items}


def _task_test_row(d, parse=False):
    d = dict(d)
    if parse:
        d["steps"] = _load(d.pop("steps_json", None), [])
        d["issues"] = _load(d.pop("issues_json", None), [])
    return d
