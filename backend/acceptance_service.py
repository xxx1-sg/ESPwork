# -*- coding: utf-8 -*-
"""acceptance_service.py —— 第 18 周：现场验收与联合复盘

本周要回答的问题
---------------------------------------------------------------------------
    能否用一个正常任务和一个失败任务，说明原型真正具备的能力？

本模块做现场验收清单与联合复盘记录：
  · 验收项分类：正常任务、失败恢复抽测、真实模型、实体操作、运行位置、
    数据来源、版本一致性；
  · **证据类型**：real / simulated / video / none。红线：**只有视频或模拟输出，
    不认定相应实物/模型能力达成**（这类项记为 pending，不算通过）；
  · 汇总：必检项覆盖、未完成能力（如实列出）、最终结论（pass / partial / fail）；
  · 复盘：记录下一学期需继续深化的模型/上下文/系统问题。

红线：运行结果与报告一致；未完成能力明确列出；不把模拟/视频当实物/模型通过。
"""

import json
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timezone

__all__ = ["bind", "db_init", "record_check", "list_checks", "finalize",
           "summary", "add_retro", "list_retro"]

_LOCK = threading.Lock()
_CFG = {"db_path": None, "utc_now": None}

# 必检类别（缺一不通过）；simulated/video 不能顶替 real
REQUIRED = ("normal_task", "failure_recovery", "real_model", "entity_feedback",
            "run_location", "data_source", "version")
REAL_ONLY = ("normal_task", "failure_recovery", "real_model", "entity_feedback")
CATEGORY_LABEL = {
    "normal_task": "正常任务现场运行",
    "failure_recovery": "失败任务抽测与恢复",
    "real_model": "真实模型证据",
    "entity_feedback": "实体操作/反馈证据",
    "run_location": "运行位置说明",
    "data_source": "数据来源说明",
    "version": "版本一致性",
}
EVIDENCE_KINDS = ("real", "simulated", "video", "none")


def bind(**kw):
    for k, v in kw.items():
        if k in _CFG:
            _CFG[k] = v


_DDL = """
CREATE TABLE IF NOT EXISTS acceptance_checks (
    check_id       TEXT PRIMARY KEY,
    device_id      TEXT,
    category       TEXT NOT NULL,
    name           TEXT,
    status         TEXT NOT NULL,          -- pass / fail / pending
    evidence_kind  TEXT NOT NULL,          -- real / simulated / video / none
    detail         TEXT,
    forced_pending INTEGER NOT NULL DEFAULT 0,
    created_at_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_acc_dev ON acceptance_checks(device_id, created_at_utc DESC);
CREATE TABLE IF NOT EXISTS acceptance_runs (
    run_id         TEXT PRIMARY KEY,
    device_id      TEXT,
    verdict        TEXT NOT NULL,
    unfinished_json TEXT,
    summary_json   TEXT,
    created_at_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS retro_items (
    retro_id       TEXT PRIMARY KEY,
    device_id      TEXT,
    topic          TEXT NOT NULL,
    next_action    TEXT,
    created_at_utc TEXT NOT NULL
);
"""


def db_init(conn):
    conn.executescript(_DDL)
    conn.commit()


def _db():
    path = _CFG["db_path"]
    if not path:
        raise RuntimeError("acceptance_service 未 bind(db_path=...)")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def _now_iso():
    fn = _CFG.get("utc_now")
    if fn:
        return fn()
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _error(code, message):
    return {"ok": False, "server_time_utc": _now_iso(),
            "error": {"code": code, "message": message}}


def _load(s, d):
    try:
        return json.loads(s) if s else d
    except (TypeError, ValueError):
        return d


def record_check(payload):
    if not isinstance(payload, dict):
        return 400, _error("BAD_REQUEST", "请求体必须是 JSON 对象")
    device_id = (payload.get("device_id") or "").strip()
    category = (payload.get("category") or "").strip()
    if not device_id:
        return 400, _error("MISSING_DEVICE", "缺少 device_id")
    if category not in REQUIRED:
        return 400, _error("BAD_CATEGORY", "未知验收类别: %s（合法：%s）"
                           % (category, "/".join(REQUIRED)))
    status = (payload.get("status") or "pass").strip()
    if status not in ("pass", "fail", "pending"):
        return 400, _error("BAD_STATUS", "status 必须是 pass/fail/pending")
    ev = (payload.get("evidence_kind") or "real").strip()
    if ev not in EVIDENCE_KINDS:
        return 400, _error("BAD_EVIDENCE", "evidence_kind 必须是 %s" % "/".join(EVIDENCE_KINDS))
    forced = 0
    note = None
    # 红线：视频/模拟不能顶替真实实物/模型能力 → 强制 pending
    if category in REAL_ONLY and status == "pass" and ev in ("simulated", "video", "none"):
        status = "pending"
        forced = 1
        note = "只有视频/模拟/无证据，不认定该实物/模型能力达成（记待补）"
    rec = {
        "check_id": "ack_" + uuid.uuid4().hex[:12],
        "device_id": device_id,
        "category": category,
        "name": payload.get("name") or CATEGORY_LABEL[category],
        "status": status,
        "evidence_kind": ev,
        "detail": payload.get("detail") or note,
        "forced_pending": forced,
        "created_at_utc": _now_iso(),
    }
    with _LOCK:
        conn = _db()
        try:
            conn.execute("INSERT INTO acceptance_checks (%s) VALUES (%s)"
                         % (", ".join(rec.keys()), ", ".join("?" for _ in rec)), list(rec.values()))
            conn.commit()
        finally:
            conn.close()
    return 201, {"ok": True, "check": rec, "forced_pending_note": note}


def list_checks(device_id=None, limit=200):
    sql = "SELECT * FROM acceptance_checks WHERE 1=1"
    args = []
    if device_id:
        sql += " AND device_id=?"
        args.append(device_id)
    sql += " ORDER BY created_at_utc DESC, rowid DESC LIMIT ?"
    args.append(int(limit))
    with _LOCK:
        conn = _db()
        try:
            rows = conn.execute(sql, args).fetchall()
        finally:
            conn.close()
    out = []
    for r in rows:
        d = dict(r)
        d["forced_pending"] = bool(d.get("forced_pending"))
        out.append(d)
    return 200, {"ok": True, "count": len(out), "checks": out}


def _latest_by_category(device_id):
    with _LOCK:
        conn = _db()
        try:
            rows = conn.execute(
                "SELECT * FROM acceptance_checks WHERE device_id=? ORDER BY created_at_utc ASC, rowid ASC",
                (device_id,)).fetchall()
        finally:
            conn.close()
    latest = {}
    for r in rows:                 # 后写覆盖前写
        latest[r["category"]] = dict(r)
    return latest


def summary(device_id):
    if not device_id:
        return 400, _error("MISSING_DEVICE", "缺少 device_id")
    latest = _latest_by_category(device_id)
    checklist = []
    unfinished = []
    passed = 0
    for cat in REQUIRED:
        r = latest.get(cat)
        if r is None:
            checklist.append({"category": cat, "label": CATEGORY_LABEL[cat],
                              "status": "missing", "evidence_kind": None})
            unfinished.append({"category": cat, "label": CATEGORY_LABEL[cat], "reason": "未检查"})
            continue
        checklist.append({"category": cat, "label": CATEGORY_LABEL[cat],
                          "status": r["status"], "evidence_kind": r["evidence_kind"],
                          "forced_pending": bool(r.get("forced_pending")),
                          "detail": r.get("detail")})
        if r["status"] == "pass":
            passed += 1
        else:
            unfinished.append({"category": cat, "label": CATEGORY_LABEL[cat],
                               "reason": r["status"] + ("（视频/模拟不认定实物）"
                                                        if r.get("forced_pending") else "")})
    verdict = ("pass" if passed == len(REQUIRED)
               else ("partial" if passed > 0 else "fail"))
    return 200, {"ok": True, "device_id": device_id,
                 "required_total": len(REQUIRED), "passed": passed,
                 "checklist": checklist, "unfinished": unfinished,
                 "verdict": verdict,
                 "redline": "只有视频或模拟输出，不认定相应实物/模型能力达成。"}


def finalize(payload):
    if not isinstance(payload, dict):
        return 400, _error("BAD_REQUEST", "请求体必须是 JSON 对象")
    device_id = (payload.get("device_id") or "").strip()
    if not device_id:
        return 400, _error("MISSING_DEVICE", "缺少 device_id")
    s = summary(device_id)[1]
    rid = "acc_" + uuid.uuid4().hex[:12]
    rec = (rid, device_id, s["verdict"],
           json.dumps(s["unfinished"], ensure_ascii=False),
           json.dumps(s["checklist"], ensure_ascii=False), _now_iso())
    with _LOCK:
        conn = _db()
        try:
            conn.execute("INSERT INTO acceptance_runs (run_id,device_id,verdict,unfinished_json,"
                         "summary_json,created_at_utc) VALUES (?,?,?,?,?,?)", rec)
            conn.commit()
        finally:
            conn.close()
    return 201, {"ok": True, "run": {
        "run_id": rid, "device_id": device_id, "verdict": s["verdict"],
        "passed": s["passed"], "required_total": s["required_total"],
        "unfinished": s["unfinished"], "created_at_utc": rec[5],
        "note": "运行结果须与报告一致；未完成能力已如实列出。" if s["unfinished"]
                else "必检项全部通过。"}}


def add_retro(payload):
    if not isinstance(payload, dict):
        return 400, _error("BAD_REQUEST", "请求体必须是 JSON 对象")
    topic = (payload.get("topic") or "").strip()
    if not topic:
        return 400, _error("MISSING_TOPIC", "缺少 topic")
    rec = ("rtr_" + uuid.uuid4().hex[:12], payload.get("device_id"), topic,
           payload.get("next_action"), _now_iso())
    with _LOCK:
        conn = _db()
        try:
            conn.execute("INSERT INTO retro_items (retro_id,device_id,topic,next_action,created_at_utc)"
                         " VALUES (?,?,?,?,?)", rec)
            conn.commit()
        finally:
            conn.close()
    return 201, {"ok": True, "retro": {"retro_id": rec[0], "topic": topic,
                                      "next_action": rec[3], "created_at_utc": rec[4]}}


def list_retro(device_id=None):
    sql = "SELECT * FROM retro_items WHERE 1=1"
    args = []
    if device_id:
        sql += " AND device_id=?"
        args.append(device_id)
    sql += " ORDER BY created_at_utc DESC"
    with _LOCK:
        conn = _db()
        try:
            rows = conn.execute(sql, args).fetchall()
        finally:
            conn.close()
    return 200, {"ok": True, "count": len(rows), "items": [dict(r) for r in rows]}
