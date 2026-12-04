# -*- coding: utf-8 -*-
"""migration_service.py —— 第 17 周：完成改进与个人项目迁移

本周要回答的问题
---------------------------------------------------------------------------
    本学期借助智能体自行开发的交互系统中，哪些模块能用于个人项目，自己能否解释并修改？

本模块记录"个人模块迁移"的可核验增量：
  · 一条迁移项：模块名、来源、目标项目、改动说明、**修改前后对照**、回归用例、发布索引；
  · 个人能力核验：能解释 **输入 / 状态 / 输出 / 一个失败处理**，并**独立完成一处小修改**；
  · 汇总：已迁移/待补数量，发布候选是否就绪；未完成项如实列出（外部依赖待补验）。

红线：迁移只要求**一个可运行模块**，不要求另做完整产品；个人修改与验证单独留证；
个人不能解释/不能改的，不因团队产物而成"个人能力"。
"""

import json
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timezone

__all__ = ["bind", "db_init", "upsert_item", "list_items", "verify",
           "record_regression", "summary"]

_LOCK = threading.Lock()
_CFG = {"db_path": None, "utc_now": None}

STATUSES = ("draft", "implemented", "verified")


def bind(**kw):
    for k, v in kw.items():
        if k in _CFG:
            _CFG[k] = v


_DDL = """
CREATE TABLE IF NOT EXISTS migration_items (
    item_id       TEXT PRIMARY KEY,
    device_id     TEXT,
    module_name   TEXT NOT NULL,
    source_ref    TEXT,
    target_project TEXT,
    description   TEXT,
    status        TEXT NOT NULL DEFAULT 'draft',
    before_after  TEXT,
    regression_json TEXT,
    evidence_path TEXT,
    created_at_utc TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mig_dev ON migration_items(device_id, updated_at_utc DESC);
CREATE TABLE IF NOT EXISTS migration_verifications (
    verify_id     TEXT PRIMARY KEY,
    item_id       TEXT NOT NULL,
    can_explain_input   INTEGER NOT NULL DEFAULT 0,
    can_explain_state   INTEGER NOT NULL DEFAULT 0,
    can_explain_output  INTEGER NOT NULL DEFAULT 0,
    can_explain_failure INTEGER NOT NULL DEFAULT 0,
    small_change_done   INTEGER NOT NULL DEFAULT 0,
    passed        INTEGER NOT NULL DEFAULT 0,
    notes         TEXT,
    created_at_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_migv_item ON migration_verifications(item_id, created_at_utc DESC);
"""


def db_init(conn):
    conn.executescript(_DDL)
    conn.commit()


def _db():
    path = _CFG["db_path"]
    if not path:
        raise RuntimeError("migration_service 未 bind(db_path=...)")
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


def upsert_item(payload):
    if not isinstance(payload, dict):
        return 400, _error("BAD_REQUEST", "请求体必须是 JSON 对象")
    module_name = (payload.get("module_name") or "").strip()
    if not module_name:
        return 400, _error("MISSING_MODULE", "缺少 module_name")
    device_id = (payload.get("device_id") or "").strip() or None
    status = (payload.get("status") or "draft").strip()
    if status not in STATUSES:
        return 400, _error("BAD_STATUS", "status 必须是 %s" % "/".join(STATUSES))
    now = _now_iso()
    item_id = (payload.get("item_id") or "").strip()
    with _LOCK:
        conn = _db()
        try:
            if item_id:
                row = conn.execute("SELECT * FROM migration_items WHERE item_id=?", (item_id,)).fetchone()
            else:
                row = None
            if row is None:
                item_id = "mig_" + uuid.uuid4().hex[:12]
                conn.execute(
                    """INSERT INTO migration_items (item_id,device_id,module_name,source_ref,
                       target_project,description,status,before_after,regression_json,evidence_path,
                       created_at_utc,updated_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (item_id, device_id, module_name, payload.get("source_ref"),
                     payload.get("target_project"), payload.get("description"), status,
                     payload.get("before_after"), None, payload.get("evidence_path"), now, now))
            else:
                conn.execute(
                    """UPDATE migration_items SET module_name=?,source_ref=?,target_project=?,
                       description=?,status=?,before_after=?,evidence_path=?,updated_at_utc=?
                       WHERE item_id=?""",
                    (module_name, payload.get("source_ref"), payload.get("target_project"),
                     payload.get("description"), status, payload.get("before_after"),
                     payload.get("evidence_path"), now, item_id))
            conn.commit()
            r = conn.execute("SELECT * FROM migration_items WHERE item_id=?", (item_id,)).fetchone()
        finally:
            conn.close()
    return 201, {"ok": True, "item": _row(r)}


def _row(r):
    d = dict(r)
    d["regression"] = _load(d.pop("regression_json", None), [])
    return d


def list_items(device_id=None):
    sql = "SELECT * FROM migration_items WHERE 1=1"
    args = []
    if device_id:
        sql += " AND device_id=?"
        args.append(device_id)
    sql += " ORDER BY updated_at_utc DESC"
    with _LOCK:
        conn = _db()
        try:
            rows = conn.execute(sql, args).fetchall()
        finally:
            conn.close()
    return 200, {"ok": True, "count": len(rows), "items": [_row(r) for r in rows]}


def verify(payload):
    if not isinstance(payload, dict):
        return 400, _error("BAD_REQUEST", "请求体必须是 JSON 对象")
    item_id = (payload.get("item_id") or "").strip()
    if not item_id:
        return 400, _error("MISSING_ITEM", "缺少 item_id")
    flags = {k: 1 if payload.get(k) else 0 for k in
             ("can_explain_input", "can_explain_state", "can_explain_output",
              "can_explain_failure", "small_change_done")}
    passed = 1 if all(flags.values()) else 0
    now = _now_iso()
    with _LOCK:
        conn = _db()
        try:
            item = conn.execute("SELECT * FROM migration_items WHERE item_id=?", (item_id,)).fetchone()
            if item is None:
                return 404, _error("ITEM_NOT_FOUND", "迁移项不存在: %s" % item_id)
            conn.execute(
                """INSERT INTO migration_verifications (verify_id,item_id,can_explain_input,
                   can_explain_state,can_explain_output,can_explain_failure,small_change_done,
                   passed,notes,created_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                ("mgv_" + uuid.uuid4().hex[:12], item_id, flags["can_explain_input"],
                 flags["can_explain_state"], flags["can_explain_output"],
                 flags["can_explain_failure"], flags["small_change_done"], passed,
                 payload.get("notes"), now))
            if passed:
                conn.execute("UPDATE migration_items SET status='verified', updated_at_utc=? WHERE item_id=?",
                             (now, item_id))
            conn.commit()
        finally:
            conn.close()
    missing = [k for k, v in flags.items() if not v]
    return 200, {"ok": True, "item_id": item_id, "passed": bool(passed),
                 "missing": missing,
                 "note": ("个人能力核验通过：能解释输入/状态/输出/失败并完成小修改"
                          if passed else "未通过：需补齐 %s 后再核验" % "/".join(missing))}


def record_regression(payload):
    if not isinstance(payload, dict):
        return 400, _error("BAD_REQUEST", "请求体必须是 JSON 对象")
    item_id = (payload.get("item_id") or "").strip()
    cases = payload.get("cases") or []
    if not item_id:
        return 400, _error("MISSING_ITEM", "缺少 item_id")
    if not isinstance(cases, list) or not cases:
        return 400, _error("MISSING_CASES", "cases 必须是非空数组")
    failed = [c for c in cases if not c.get("pass")]
    now = _now_iso()
    with _LOCK:
        conn = _db()
        try:
            item = conn.execute("SELECT * FROM migration_items WHERE item_id=?", (item_id,)).fetchone()
            if item is None:
                return 404, _error("ITEM_NOT_FOUND", "迁移项不存在: %s" % item_id)
            conn.execute("UPDATE migration_items SET regression_json=?, updated_at_utc=? WHERE item_id=?",
                         (json.dumps(cases, ensure_ascii=False), now, item_id))
            conn.commit()
        finally:
            conn.close()
    return 200, {"ok": True, "item_id": item_id, "total": len(cases),
                 "passed": len(cases) - len(failed), "failed": len(failed),
                 "all_pass": len(failed) == 0,
                 "note": "回归记录已保存；发布候选需回归全通过且个人核验通过。"}


def summary(device_id=None):
    with _LOCK:
        conn = _db()
        try:
            sql = "SELECT * FROM migration_items" + (" WHERE device_id=?" if device_id else "")
            rows = conn.execute(sql, ([device_id] if device_id else [])).fetchall()
        finally:
            conn.close()
    items = [_row(r) for r in rows]
    by_status = {}
    for it in items:
        by_status[it["status"]] = by_status.get(it["status"], 0) + 1
    ready = []
    unfinished = []
    for it in items:
        reg = it.get("regression") or []
        reg_ok = bool(reg) and all(c.get("pass") for c in reg)
        if it["status"] == "verified" and reg_ok and it.get("before_after"):
            ready.append({"item_id": it["item_id"], "module_name": it["module_name"]})
        else:
            reasons = []
            if it["status"] != "verified":
                reasons.append("个人核验未通过")
            if not reg_ok:
                reasons.append("回归未全通过")
            if not it.get("before_after"):
                reasons.append("缺修改前后对照")
            unfinished.append({"item_id": it["item_id"], "module_name": it["module_name"],
                               "reasons": reasons})
    return 200, {"ok": True, "device_id": device_id, "count": len(items),
                 "by_status": by_status,
                 "release_candidate_ready": bool(ready),
                 "release_candidate": ready,
                 "unfinished": unfinished,
                 "note": "个人迁移只要求一个可运行模块；硬件暂缺时在参考接口完成并标待实物验证。"}
