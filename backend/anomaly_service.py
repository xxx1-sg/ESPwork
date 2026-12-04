# -*- coding: utf-8 -*-
"""anomaly_service.py —— 第 15 周：处理重复、迟到与过期任务

本周要回答的问题
---------------------------------------------------------------------------
    网络恢复后旧命令到达，系统会不会再次提醒或执行已经取消的任务？

本模块做两件事：
  1. **异常事件的分类、去重与归因记账**：把 duplicate / out_of_order / timeout /
     expired / cancelled_late / late_ack / service_unavailable / model / feedback
     统一落库，并**归因到具体环节**（设备链路 / 传输 / 服务端状态机 / 模型 / 实体反馈 / 交互），
     满足"任一故障能定位到具体环节"。
  2. **异常序列联调记录**：把确定性异常序列（重复、乱序、超时、服务不可用）的
     用例结果与剩余问题落库，产出"系统联调版本 + 异常序列测试记录 + 剩余问题与补验安排"。

事件去重：同一 (kind, event_key) 重复到达只记一条（`deduplicated=true`），
与第 12 周提醒去重、第 2 周重复批拒收是同一条"同一事件不重复"的红线。

注意：真正的"取消/过期不复活"由服务端状态机保证（见 server.submit_observation 的
终态/过期拒收、device_ack 的迟到回执标注）；本模块负责**记录与归因**，不替代状态机。
"""

import json
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timezone

__all__ = ["bind", "db_init", "rules_info", "record_event", "record_system",
           "list_events", "summary", "record_run", "list_runs", "guide"]

_LOCK = threading.Lock()
_CFG = {"db_path": None, "utc_now": None}

# kind -> (归因环节, 说明, 默认处置)
RULES = {
    "duplicate": ("interaction", "交互/去重层",
                  "同一事件重复到达：应去重，不重复提醒/不重复计数"),
    "out_of_order": ("transport", "链路层（乱序/补传）",
                     "旧观测晚到：作为历史保留，但不覆盖当前状态"),
    "timeout": ("transport", "链路层（超时）",
                "指令超时：置 timeout，等不到回执不再等"),
    "expired": ("server_state", "服务端状态机（任务有效期）",
                "过期控制任务不得继续执行；迟到观测只作历史记录"),
    "cancelled_late": ("server_state", "服务端状态机（取消优先）",
                       "已取消任务不得因迟到观测/回执而复活"),
    "late_ack": ("transport", "链路层（迟到回执）",
                 "终态后到达的回执：只记事实，不改状态"),
    "service_unavailable": ("server_state", "服务端（服务不可用）",
                            "外部/上游不可用：如实报不可用，不伪造成功"),
    "model": ("model", "模型层", "模型侧问题（拒识/误判），走人工纠正"),
    "feedback": ("feedback", "实体反馈层", "本地反馈路径问题（蜂鸣/LED/屏）"),
}

EVENT_KINDS = tuple(RULES.keys())


def bind(**kw):
    for k, v in kw.items():
        if k in _CFG:
            _CFG[k] = v


_DDL = """
CREATE TABLE IF NOT EXISTS anomaly_events (
    event_id        TEXT PRIMARY KEY,
    device_id       TEXT,
    kind            TEXT NOT NULL,
    event_key       TEXT,
    request_id      TEXT,
    observed_at_utc TEXT,
    received_at_utc TEXT,
    attribution     TEXT NOT NULL,
    link_label      TEXT,
    detail_json     TEXT,
    resolved        INTEGER NOT NULL DEFAULT 0,
    at_utc          TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_anom_key ON anomaly_events(kind, event_key);
CREATE INDEX IF NOT EXISTS idx_anom_dev ON anomaly_events(device_id, at_utc DESC);
CREATE TABLE IF NOT EXISTS anomaly_runs (
    run_id          TEXT PRIMARY KEY,
    title           TEXT,
    total           INTEGER, passed INTEGER, failed INTEGER,
    cases_json      TEXT,
    residual_json   TEXT,
    created_at_utc  TEXT NOT NULL
);
"""


def db_init(conn):
    conn.executescript(_DDL)
    conn.commit()


def _db():
    path = _CFG["db_path"]
    if not path:
        raise RuntimeError("anomaly_service 未 bind(db_path=...)")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def _now_iso():
    fn = _CFG.get("utc_now")
    if fn:
        return fn()
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _error(code, message, retryable=False):
    return {"ok": False, "server_time_utc": _now_iso(),
            "error": {"code": code, "message": message, "retryable": bool(retryable)}}


def _load(s, d):
    try:
        return json.loads(s) if s else d
    except (TypeError, ValueError):
        return d


def rules_info():
    return 200, {
        "ok": True,
        "kinds": [{"kind": k, "attribution": v[0], "link_label": v[1], "rule": v[2]}
                  for k, v in RULES.items()],
        "attribution_links": ["device_link", "transport", "server_state", "model",
                              "feedback", "interaction"],
        "dedup_rule": "同一 (kind, event_key) 重复到达只记一条（deduplicated=true）。",
        "note": "取消/过期不复活由服务端状态机保证；本服务负责记录与归因。",
    }


def _record(conn, payload, resolve_attribution=True):
    kind = (payload.get("kind") or "").strip()
    if kind not in RULES:
        return None, _error("BAD_KIND", "未知异常类型: %s（合法：%s）"
                            % (kind, "/".join(EVENT_KINDS)))
    event_key = (payload.get("event_key") or "").strip() or None
    if event_key:
        dup = conn.execute("SELECT * FROM anomaly_events WHERE kind=? AND event_key=?",
                           (kind, event_key)).fetchone()
        if dup is not None:
            d = dict(dup)
            d["detail"] = _load(d.pop("detail_json", None), {})
            d["deduplicated"] = True
            return d, None
    attribution = (payload.get("attribution") or RULES[kind][0])
    link_label = RULES[kind][1]
    rec = {
        "event_id": "anm_" + uuid.uuid4().hex[:12],
        "device_id": payload.get("device_id"),
        "kind": kind,
        "event_key": event_key,
        "request_id": payload.get("request_id"),
        "observed_at_utc": payload.get("observed_at"),
        "received_at_utc": payload.get("received_at") or _now_iso(),
        "attribution": attribution,
        "link_label": link_label,
        "detail_json": json.dumps(payload.get("detail") or {}, ensure_ascii=False),
        "resolved": 1 if payload.get("resolved") else 0,
        "at_utc": _now_iso(),
    }
    conn.execute("INSERT INTO anomaly_events (%s) VALUES (%s)"
                 % (", ".join(rec.keys()), ", ".join("?" for _ in rec)), list(rec.values()))
    d = dict(rec)
    d["detail"] = payload.get("detail") or {}
    d["deduplicated"] = False
    return d, None


def record_event(payload):
    if not isinstance(payload, dict):
        return 400, _error("BAD_REQUEST", "请求体必须是 JSON 对象")
    with _LOCK:
        conn = _db()
        try:
            d, err = _record(conn, payload)
            if err:
                return 400, err
            conn.commit()
        finally:
            conn.close()
    return 200, {"ok": True, "event": d}


def record_system(kind, device_id=None, request_id=None, observed_at=None,
                  received_at=None, detail=None, event_key=None):
    """供 server 状态机在拒收/迟到时调用（失败不影响主流程）。"""
    try:
        payload = {"kind": kind, "device_id": device_id, "request_id": request_id,
                   "observed_at": observed_at, "received_at": received_at,
                   "detail": detail or {}, "event_key": event_key}
        with _LOCK:
            conn = _db()
            try:
                d, err = _record(conn, payload)
                conn.commit()
            finally:
                conn.close()
        return d
    except Exception:
        return None


def list_events(device_id=None, kind=None, limit=50):
    try:
        limit = max(1, min(int(limit), 200))
    except (TypeError, ValueError):
        limit = 50
    sql = "SELECT * FROM anomaly_events WHERE 1=1"
    args = []
    if device_id:
        sql += " AND device_id=?"
        args.append(device_id)
    if kind:
        sql += " AND kind=?"
        args.append(kind)
    sql += " ORDER BY at_utc DESC, rowid DESC LIMIT ?"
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
        d["detail"] = _load(d.pop("detail_json", None), {})
        d["resolved"] = bool(d.get("resolved"))
        out.append(d)
    return 200, {"ok": True, "count": len(out), "events": out}


def summary(device_id=None):
    with _LOCK:
        conn = _db()
        try:
            cond = " WHERE device_id=?" if device_id else ""
            args = [device_id] if device_id else []
            rows = conn.execute("SELECT kind, attribution, resolved, COUNT(*) AS n "
                                "FROM anomaly_events" + cond + " GROUP BY kind, attribution, resolved",
                                args).fetchall()
            last = conn.execute("SELECT * FROM anomaly_runs ORDER BY created_at_utc DESC LIMIT 1").fetchone()
        finally:
            conn.close()
    by_kind, by_attr = {}, {}
    unresolved = 0
    total = 0
    for r in rows:
        n = int(r["n"])
        total += n
        by_kind[r["kind"]] = by_kind.get(r["kind"], 0) + n
        by_attr[r["attribution"]] = by_attr.get(r["attribution"], 0) + n
        if not r["resolved"]:
            unresolved += n
    run = None
    if last:
        run = dict(last)
        run["cases"] = _load(run.pop("cases_json", None), [])
        run["residual"] = _load(run.pop("residual_json", None), [])
    return 200, {"ok": True, "total": total, "unresolved": unresolved,
                 "by_kind": by_kind, "by_attribution": by_attr,
                 "last_run": run,
                 "dedup_rule": "同一 (kind,event_key) 只记一条。",
                 "note": "每个异常都带 attribution（归因到具体环节）。"}


def record_run(payload):
    """记录一次异常序列联调：cases/剩余问题。"""
    if not isinstance(payload, dict):
        return 400, _error("BAD_REQUEST", "请求体必须是 JSON 对象")
    cases = payload.get("cases") or []
    residual = payload.get("residual") or []
    if not isinstance(cases, list):
        return 400, _error("BAD_CASES", "cases 必须是数组")
    passed = sum(1 for c in cases if c.get("pass"))
    failed = len(cases) - passed
    rid = "anr_" + uuid.uuid4().hex[:12]
    rec = (rid, payload.get("title") or "异常序列联调", len(cases), passed, failed,
           json.dumps(cases, ensure_ascii=False), json.dumps(residual, ensure_ascii=False),
           _now_iso())
    with _LOCK:
        conn = _db()
        try:
            conn.execute(
                "INSERT INTO anomaly_runs (run_id,title,total,passed,failed,cases_json,"
                "residual_json,created_at_utc) VALUES (?,?,?,?,?,?,?,?)", rec)
            conn.commit()
        finally:
            conn.close()
    return 201, {"ok": True, "run": {
        "run_id": rid, "title": rec[1], "total": len(cases), "passed": passed,
        "failed": failed, "cases": cases, "residual": residual,
        "created_at_utc": rec[7],
        "verdict": "全部通过" if failed == 0 else "有未通过用例",
    }}


def list_runs(limit=20):
    try:
        limit = max(1, min(int(limit), 100))
    except (TypeError, ValueError):
        limit = 20
    with _LOCK:
        conn = _db()
        try:
            rows = conn.execute("SELECT * FROM anomaly_runs ORDER BY created_at_utc DESC LIMIT ?",
                                (limit,)).fetchall()
        finally:
            conn.close()
    out = []
    for r in rows:
        d = dict(r)
        d["cases"] = _load(d.pop("cases_json", None), [])
        d["residual"] = _load(d.pop("residual_json", None), [])
        out.append(d)
    return 200, {"ok": True, "count": len(out), "runs": out}


def guide():
    return 200, {
        "ok": True,
        "in_class_verification": [
            {"id": "V1", "name": "同一事件重复到达不重复提醒",
             "how": "同 (kind,event_key) 重放 → anomaly_events 只 1 条（deduplicated）；提醒去重见第12周"},
            {"id": "V2", "name": "取消/过期任务不复活",
             "how": "终态请求的迟到观测 → 409 REQUEST_ALREADY_FINAL / TASK_EXPIRED，状态不改写"},
            {"id": "V3", "name": "任一故障能定位到具体环节",
             "how": "每条异常带 attribution（device_link/transport/server_state/model/feedback/interaction）"},
        ],
        "anomaly_kinds": list(EVENT_KINDS),
    }
