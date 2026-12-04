# -*- coding: utf-8 -*-
"""ux_test_service.py —— 第 16 周：用任务与运行数据检验体验

本周要回答的问题
---------------------------------------------------------------------------
    功能可以演示以后，如何证明用户看得懂、操作得了、出错后能恢复？

本模块把"第二轮任务测试"的**原始记录**与**指标计算**显式化：
  · 每条任务记录：参与者匿名编号、轮次(1=第9周 / 2=第16周)、任务类型、
    成功/失败、输入结束→首次反馈、输入结束→完成、帮助次数、状态理解是否正确、
    是否从失败中恢复、误触发次数、备注、构建版本；
  · 指标：任务完成率、响应时间、状态理解正确率、恢复成功率、误触发次数、
    以及**第1轮 vs 第2轮**的前后对照（同类任务）；
  · 保留**失败尝试与样本数**；"满意评价"不能替代任务成功证据；
  · 同伴测试如实标注，不外推到儿童/老人等目标人群。

三条红线
---------------------------------------------------------------------------
1. 指标只从**真实记录**计算，样本数一并给出；不补造参与者/数据。
2. 失败尝试必须保留（不因失败被剔除而虚高完成率）。
3. 同伴测试 ≠ 目标用户验证；不满意/满意评价都不能替代任务成功证据。
"""

import json
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timezone

__all__ = ["bind", "db_init", "record_task", "list_tasks", "metrics",
           "summary", "compare", "issues"]

_LOCK = threading.Lock()
_CFG = {"db_path": None, "utc_now": None}

ROUND_LABEL = {1: "第9周(首轮)", 2: "第16周(第二轮)"}
LIMITATION = ("本结果为**自愿成年同伴**形成性测试、小样本；不代表目标人群总体表现，"
              "不外推至儿童/老人。满意度不能替代任务成功证据。")


def bind(**kw):
    for k, v in kw.items():
        if k in _CFG:
            _CFG[k] = v


_DDL = """
CREATE TABLE IF NOT EXISTS ux_tasks (
    task_id          TEXT PRIMARY KEY,
    device_id        TEXT,
    round            INTEGER NOT NULL,
    participant      TEXT,
    task_type        TEXT NOT NULL,
    success          INTEGER NOT NULL DEFAULT 0,
    duration_ms      INTEGER,
    first_feedback_ms INTEGER,
    help_count       INTEGER NOT NULL DEFAULT 0,
    status_correct   INTEGER,
    recovered        INTEGER,
    mis_trigger      INTEGER NOT NULL DEFAULT 0,
    notes            TEXT,
    build_version    TEXT,
    created_at_utc   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_uxt_dev ON ux_tasks(device_id, round, created_at_utc DESC);
"""


def db_init(conn):
    conn.executescript(_DDL)
    conn.commit()


def _db():
    path = _CFG["db_path"]
    if not path:
        raise RuntimeError("ux_test_service 未 bind(db_path=...)")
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


def _bn(v):
    if v is None:
        return None
    return 1 if v else 0


def record_task(payload):
    if not isinstance(payload, dict):
        return 400, _error("BAD_REQUEST", "请求体必须是 JSON 对象")
    device_id = (payload.get("device_id") or "").strip()
    task_type = (payload.get("task_type") or "").strip()
    if not device_id:
        return 400, _error("MISSING_DEVICE", "缺少 device_id")
    if not task_type:
        return 400, _error("MISSING_TASK", "缺少 task_type")
    try:
        rnd = int(payload.get("round") or 2)
    except (TypeError, ValueError):
        rnd = 2
    if rnd not in (1, 2):
        return 400, _error("BAD_ROUND", "round 只能是 1(第9周) 或 2(第16周)")
    rec = {
        "task_id": "uxt_" + uuid.uuid4().hex[:12],
        "device_id": device_id,
        "round": rnd,
        "participant": payload.get("participant") or "P?",
        "task_type": task_type,
        "success": 1 if payload.get("success") else 0,
        "duration_ms": int(payload["duration_ms"]) if payload.get("duration_ms") is not None else None,
        "first_feedback_ms": int(payload["first_feedback_ms"]) if payload.get("first_feedback_ms") is not None else None,
        "help_count": int(payload.get("help_count") or 0),
        "status_correct": _bn(payload.get("status_correct")),
        "recovered": _bn(payload.get("recovered")),
        "mis_trigger": int(payload.get("mis_trigger") or 0),
        "notes": payload.get("notes"),
        "build_version": payload.get("build_version"),
        "created_at_utc": _now_iso(),
    }
    with _LOCK:
        conn = _db()
        try:
            conn.execute("INSERT INTO ux_tasks (%s) VALUES (%s)"
                         % (", ".join(rec.keys()), ", ".join("?" for _ in rec)), list(rec.values()))
            conn.commit()
        finally:
            conn.close()
    t = dict(rec)
    for k in ("success", "status_correct", "recovered"):
        t[k] = None if t[k] is None else bool(t[k])
    return 201, {"ok": True, "task": t}


def list_tasks(device_id, round=None, limit=100):
    if not device_id:
        return 400, _error("MISSING_DEVICE", "缺少 device_id")
    try:
        limit = max(1, min(int(limit), 500))
    except (TypeError, ValueError):
        limit = 100
    sql = "SELECT * FROM ux_tasks WHERE device_id=?"
    args = [device_id]
    if round:
        sql += " AND round=?"
        args.append(int(round))
    sql += " ORDER BY created_at_utc DESC, rowid DESC LIMIT ?"
    args.append(limit)
    with _LOCK:
        conn = _db()
        try:
            rows = conn.execute(sql, args).fetchall()
        finally:
            conn.close()
    out = []
    for r in rows:
        d = dict(r)
        for k in ("success", "status_correct", "recovered"):
            d[k] = None if d[k] is None else bool(d[k])
        out.append(d)
    return 200, {"ok": True, "count": len(out), "tasks": out}


def _rows(device_id, round):
    with _LOCK:
        conn = _db()
        try:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM ux_tasks WHERE device_id=? AND round=?", (device_id, round)).fetchall()]
        finally:
            conn.close()


def _metrics(rows):
    n = len(rows)
    if n == 0:
        return {"n": 0}
    succ = sum(1 for r in rows if r["success"])
    def avg(key):
        vals = [r[key] for r in rows if r.get(key) is not None]
        return round(sum(vals) / float(len(vals)), 1) if vals else None
    sc = [r["status_correct"] for r in rows if r.get("status_correct") is not None]
    rec = [r["recovered"] for r in rows if r.get("recovered") is not None]
    failed = [r for r in rows if not r["success"]]
    return {
        "n": n,
        "success_n": succ,
        "completion_rate": round(succ / float(n), 4),
        "avg_duration_ms": avg("duration_ms"),
        "avg_first_feedback_ms": avg("first_feedback_ms"),
        "help_total": sum(int(r.get("help_count") or 0) for r in rows),
        "status_understanding_rate": (round(sum(sc) / float(len(sc)), 4) if sc else None),
        "status_samples": len(sc),
        "recovery_rate": (round(sum(rec) / float(len(rec)), 4) if rec else None),
        "recovery_samples": len(rec),
        "mis_trigger_total": sum(int(r.get("mis_trigger") or 0) for r in rows),
        "failed_attempts": len(failed),
        "failed_task_ids": [r["task_id"] for r in failed],
    }


def metrics(device_id, round):
    if not device_id:
        return 400, _error("MISSING_DEVICE", "缺少 device_id")
    try:
        round = int(round)
    except (TypeError, ValueError):
        return 400, _error("BAD_ROUND", "round 必须是 1 或 2")
    m = _metrics(_rows(device_id, round))
    return 200, {"ok": True, "device_id": device_id, "round": round,
                 "round_label": ROUND_LABEL.get(round), "metrics": m,
                 "limitation": LIMITATION}


def compare(device_id):
    if not device_id:
        return 400, _error("MISSING_DEVICE", "缺少 device_id")
    m1, m2 = _metrics(_rows(device_id, 1)), _metrics(_rows(device_id, 2))
    delta = {}
    for key in ("completion_rate", "avg_duration_ms", "avg_first_feedback_ms",
                "status_understanding_rate", "recovery_rate", "mis_trigger_total"):
        a, b = m1.get(key), m2.get(key)
        if isinstance(a, (int, float)) and isinstance(b, (int, float)):
            delta[key] = round(b - a, 4)
    return 200, {"ok": True, "device_id": device_id,
                 "round1": m1, "round2": m2, "delta": delta,
                 "comparable": m1.get("n", 0) > 0 and m2.get("n", 0) > 0,
                 "note": "仅当两轮为同类任务且样本可得时可比；小样本只作形成性改进。",
                 "limitation": LIMITATION}


def summary(device_id):
    if not device_id:
        return 400, _error("MISSING_DEVICE", "缺少 device_id")
    m1, m2 = _metrics(_rows(device_id, 1)), _metrics(_rows(device_id, 2))
    return 200, {
        "ok": True, "device_id": device_id,
        "round1": m1, "round2": m2,
        "sample_total": m1.get("n", 0) + m2.get("n", 0),
        "failure_attempts_preserved": m1.get("failed_attempts", 0) + m2.get("failed_attempts", 0),
        "disclaimers": [
            "保留失败尝试与样本数，完成率不以剔除失败来虚高。",
            "满意度不能替代任务成功证据。",
            LIMITATION,
        ],
    }


def issues(device_id):
    """问题—证据—修改建议对应表（由失败记录聚合）。"""
    if not device_id:
        return 400, _error("MISSING_DEVICE", "缺少 device_id")
    rows = [r for r in _rows(device_id, 1) + _rows(device_id, 2) if not r["success"]]
    grouped = {}
    for r in rows:
        grouped.setdefault(r["task_type"], []).append(r)
    table = []
    for tt, items in grouped.items():
        table.append({
            "task_type": tt,
            "failures": len(items),
            "evidence_task_ids": [x["task_id"] for x in items],
            "observations": [x.get("notes") for x in items if x.get("notes")],
            "suggested_action": "定位该任务类型失败环节（状态提示/操作可恢复），修改后回归同一用例",
        })
    return 200, {"ok": True, "device_id": device_id, "count": len(table),
                 "table": table,
                 "note": "每条失败都保留证据（task_id + 观察），建议需在下一轮同类任务回归验证。"}
