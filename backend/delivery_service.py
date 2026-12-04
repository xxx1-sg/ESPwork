# -*- coding: utf-8 -*-
"""delivery_service.py —— 第 14 周：断网时明确告知，恢复后正确补传

本周要回答的问题
---------------------------------------------------------------------------
    没有网络时，用户怎样知道"操作已在本地记录、远端还未收到"？

本模块把"设备/近端缓存 → 远端接收"这条投递链路的状态**显式记账**，让页面能如实显示：
  · 在线 / 待发送 / 已接收 / 失败 四种状态；
  · **双重状态**："本地已保存 · 远端待接收"绝不写成"远端已收"；
  · 队列容量与丢弃（满/丢）**不静默隐藏**，给出可读异常；
  · 原始观测时间 vs 补传接收时间分开记；**恢复后补传的旧数据不冒充实时**。

三条红线（与本周当堂验证一一对应）
---------------------------------------------------------------------------
1. **本地缓存不显示为远端已收**：只有 status=received 才算"远端已接收"；
   local_saved / pending_send 永远单独计数，`received_confirmed` 只数 received。
2. **缓存满 / 数据丢失不静默隐藏**：`dropped>0` 或 `queue_depth>=capacity` 必生成
   `delivery_events` 异常，并在 state.anomalies 里显式返回（页面红标）。
3. **恢复后旧数据不冒充实时**：received 单元若 `received_at - observed_at > BACKFILL_MS`
   却没标 `backfilled`，判为 `freshness=suspect` 并记 `old_marked_realtime` 异常；
   实时值只来自 `freshness=realtime` 的单元。

设计：本模块只做"投递状态记账"，数据由设备/近端缓存或**明确标注的状态注入**上报
（`source`/`injected` 字段写清，不把注入当真实双链路）。
"""

import json
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timezone

__all__ = [
    "bind", "db_init", "report_link", "report_units", "state", "summary",
    "list_units", "list_events", "retry",
]

_LOCK = threading.Lock()
_CFG = {"db_path": None, "utc_now": None}

STATUSES = ("local_saved", "pending_send", "received", "failed")
STATUS_LABEL = {
    "local_saved": "本地已保存（待发送）",
    "pending_send": "待发送（重试中）",
    "received": "远端已接收",
    "failed": "发送失败",
}
# 补传阈值：接收时刻 - 观测时刻 超过它，就应视为"补传/迟到"，不该冒充实时
BACKFILL_MS = int(os.environ.get("DELIVERY_BACKFILL_MS", "5000"))
MAX_RETRY = int(os.environ.get("DELIVERY_MAX_RETRY", "5"))


def bind(**kw):
    for k, v in kw.items():
        if k in _CFG:
            _CFG[k] = v


_DDL = """
CREATE TABLE IF NOT EXISTS delivery_links (
    device_id       TEXT PRIMARY KEY,
    online          INTEGER NOT NULL DEFAULT 0,
    queue_depth     INTEGER NOT NULL DEFAULT 0,
    queue_capacity  INTEGER NOT NULL DEFAULT 0,
    dropped_total   INTEGER NOT NULL DEFAULT 0,
    last_contact_utc TEXT,
    updated_at_utc  TEXT NOT NULL,
    source          TEXT,
    injected        INTEGER NOT NULL DEFAULT 0,
    note            TEXT,
    version         INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS delivery_units (
    unit_id         TEXT PRIMARY KEY,
    device_id       TEXT NOT NULL,
    unit_key        TEXT,
    observed_at_utc TEXT,
    buffered_at_utc TEXT,
    sent_at_utc     TEXT,
    received_at_utc TEXT,
    status          TEXT NOT NULL,
    backfilled      INTEGER NOT NULL DEFAULT 0,
    seq             INTEGER,
    boot_count      INTEGER,
    bytes           INTEGER,
    attempt         INTEGER NOT NULL DEFAULT 0,
    last_error      TEXT,
    freshness       TEXT,
    note            TEXT,
    created_at_utc  TEXT NOT NULL,
    version         INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_dunit_key ON delivery_units(device_id, unit_key);
CREATE INDEX IF NOT EXISTS idx_dunit_dev ON delivery_units(device_id, status, created_at_utc DESC);
CREATE TABLE IF NOT EXISTS delivery_events (
    event_id        TEXT PRIMARY KEY,
    device_id       TEXT,
    kind            TEXT NOT NULL,
    count           INTEGER,
    detail_json     TEXT,
    at_utc          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_devent_dev ON delivery_events(device_id, at_utc DESC);
"""


def db_init(conn):
    conn.executescript(_DDL)
    conn.commit()


def _db():
    path = _CFG["db_path"]
    if not path:
        raise RuntimeError("delivery_service 未 bind(db_path=...)")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, timeout=15)
    conn.row_factory = sqlite3.Row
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
        return None


def _age_ms(now_iso, then_iso):
    a, b = _parse_iso(now_iso), _parse_iso(then_iso)
    if a is None or b is None:
        return None
    return int((a - b).total_seconds() * 1000)


def _error(code, message, retryable=False, **extra):
    err = {"code": code, "message": message, "retryable": bool(retryable)}
    err.update(extra)
    return {"ok": False, "server_time_utc": _now_iso(), "error": err}


def _new_id(p):
    return p + uuid.uuid4().hex[:12]


def _load(s, d):
    try:
        return json.loads(s) if s else d
    except (TypeError, ValueError):
        return d


def _event(conn, device_id, kind, count, detail):
    conn.execute(
        "INSERT INTO delivery_events (event_id,device_id,kind,count,detail_json,at_utc)"
        " VALUES (?,?,?,?,?,?)",
        (_new_id("dve_"), device_id, kind, count,
         json.dumps(detail or {}, ensure_ascii=False), _now_iso()))


# ===========================================================================
# 链路状态上报（在线/离线 + 队列容量/深度 + 丢弃）
# ===========================================================================
def report_link(payload):
    if not isinstance(payload, dict):
        return 400, _error("BAD_REQUEST", "请求体必须是 JSON 对象")
    device_id = (payload.get("device_id") or "").strip()
    if not device_id:
        return 400, _error("MISSING_DEVICE", "缺少 device_id")
    online = 1 if payload.get("online") else 0
    try:
        depth = max(0, int(payload.get("queue_depth") or 0))
        cap = max(0, int(payload.get("queue_capacity") or 0))
        dropped = max(0, int(payload.get("dropped") or 0))
    except (TypeError, ValueError):
        return 400, _error("BAD_QUEUE", "queue_depth/queue_capacity/dropped 必须是整数")
    source = (payload.get("source") or "state_injection").strip()
    injected = 1 if source != "device" or payload.get("injected") else 0
    now = _now_iso()

    with _LOCK:
        conn = _db()
        try:
            prev = conn.execute("SELECT * FROM delivery_links WHERE device_id=?",
                                (device_id,)).fetchone()
            prev_online = bool(prev["online"]) if prev else None
            dropped_total = (int(prev["dropped_total"]) if prev else 0) + dropped
            conn.execute(
                """INSERT INTO delivery_links
                   (device_id,online,queue_depth,queue_capacity,dropped_total,last_contact_utc,
                    updated_at_utc,source,injected,note,version)
                   VALUES (?,?,?,?,?,?,?,?,?,?,0)
                   ON CONFLICT(device_id) DO UPDATE SET
                     online=excluded.online, queue_depth=excluded.queue_depth,
                     queue_capacity=excluded.queue_capacity, dropped_total=excluded.dropped_total,
                     last_contact_utc=excluded.last_contact_utc, updated_at_utc=excluded.updated_at_utc,
                     source=excluded.source, injected=excluded.injected, note=excluded.note""",
                (device_id, online, depth, cap, dropped_total, now, now, source, injected,
                 payload.get("note")))
            # 事件：掉线 / 恢复 / 丢弃 / 队列满
            if prev_online is not None and prev_online != bool(online):
                _event(conn, device_id, "link_online" if online else "link_offline",
                       1, {"from": bool(prev_online), "to": bool(online)})
            if dropped > 0:
                _event(conn, device_id, "dropped", dropped,
                       {"dropped": dropped, "note": "缓存队列满，最早的报文被丢弃（不静默隐藏）"})
            if cap > 0 and depth >= cap:
                _event(conn, device_id, "queue_full", depth,
                       {"queue_depth": depth, "queue_capacity": cap})
            conn.commit()
        finally:
            conn.close()
    return 200, {"ok": True, "state": state(device_id)[1]["state"]}


# ===========================================================================
# 投递单元上报（本地已保存 / 待发送 / 已接收 / 失败）
# ===========================================================================
def report_units(payload):
    if not isinstance(payload, dict):
        return 400, _error("BAD_REQUEST", "请求体必须是 JSON 对象")
    device_id = (payload.get("device_id") or "").strip()
    units = payload.get("units")
    if not device_id:
        return 400, _error("MISSING_DEVICE", "缺少 device_id")
    if not isinstance(units, list) or not units:
        return 400, _error("MISSING_UNITS", "units 必须是非空数组")
    now = _now_iso()
    accepted, rejected = [], []
    with _LOCK:
        conn = _db()
        try:
            for i, u in enumerate(units):
                if not isinstance(u, dict):
                    rejected.append({"index": i, "error": "unit 不是对象"})
                    continue
                status = (u.get("status") or "").strip()
                if status not in STATUSES:
                    rejected.append({"index": i, "error": "status 必须是 %s" % "/".join(STATUSES)})
                    continue
                unit_key = (u.get("unit_key") or "").strip()
                if not unit_key:
                    rejected.append({"index": i, "error": "缺少 unit_key（幂等键）"})
                    continue
                observed = u.get("observed_at")
                received = u.get("received_at") or (now if status == "received" else None)
                backfilled = 1 if u.get("backfilled") else 0
                freshness = "local"
                if status == "received":
                    age = _age_ms(received, observed) if (received and observed) else None
                    if age is not None and age > BACKFILL_MS and not backfilled:
                        # 旧数据却按实时接收 → 记异常，判 suspect，不冒充实时
                        freshness = "suspect"
                        _event(conn, device_id, "old_marked_realtime", 1,
                               {"unit_key": unit_key, "age_ms": age,
                                "note": "接收时刻比观测时刻晚 %sms，却未标 backfilled" % age})
                    elif backfilled:
                        freshness = "backfilled"
                    else:
                        freshness = "realtime"
                elif status == "failed":
                    freshness = "failed"

                uid = conn.execute("SELECT unit_id FROM delivery_units WHERE device_id=? AND unit_key=?",
                                   (device_id, unit_key)).fetchone()
                if uid is None:
                    conn.execute(
                        """INSERT INTO delivery_units
                           (unit_id,device_id,unit_key,observed_at_utc,buffered_at_utc,sent_at_utc,
                            received_at_utc,status,backfilled,seq,boot_count,bytes,attempt,last_error,
                            freshness,note,created_at_utc,version)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)""",
                        (_new_id("du_"), device_id, unit_key, observed, u.get("buffered_at"),
                         u.get("sent_at"), received, status, backfilled, u.get("seq"),
                         u.get("boot_count"), u.get("bytes"), int(u.get("attempt") or 0),
                         u.get("last_error"), freshness, u.get("note"), now))
                else:
                    # 已存在：只允许状态前进（local_saved→pending_send→received），received 不被覆盖
                    cur = conn.execute("SELECT status FROM delivery_units WHERE unit_id=?",
                                       (uid["unit_id"],)).fetchone()
                    order = {"local_saved": 0, "pending_send": 1, "failed": 1, "received": 2}
                    if order.get(status, 0) >= order.get(cur["status"], 0) or status == "failed":
                        conn.execute(
                            """UPDATE delivery_units SET status=?, received_at_utc=COALESCE(?,received_at_utc),
                               sent_at_utc=COALESCE(?,sent_at_utc), backfilled=?, freshness=?,
                               last_error=COALESCE(?,last_error) WHERE unit_id=?""",
                            (status, received, u.get("sent_at"), backfilled, freshness,
                             u.get("last_error"), uid["unit_id"]))
                accepted.append(unit_key)
            conn.commit()
        finally:
            conn.close()
    st = state(device_id)[1]["state"]
    return 201, {"ok": True, "accepted": len(accepted), "rejected": rejected, "state": st}


# ===========================================================================
# 状态（双重状态 + 队列 + 异常 + 新鲜度）
# ===========================================================================
def _state(device_id):
    now = _now_iso()
    with _LOCK:
        conn = _db()
        try:
            link = conn.execute("SELECT * FROM delivery_links WHERE device_id=?",
                                (device_id,)).fetchone()
            rows = conn.execute("SELECT * FROM delivery_units WHERE device_id=?", (device_id,)).fetchall()
            evs = conn.execute(
                "SELECT * FROM delivery_events WHERE device_id=? ORDER BY at_utc DESC, rowid DESC LIMIT 20",
                (device_id,)).fetchall()
        finally:
            conn.close()

    counts = {s: 0 for s in STATUSES}
    backfilled_n = suspect_n = realtime_n = 0
    oldest_pending_age = None
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
        if r["status"] == "received":
            if r["freshness"] == "backfilled":
                backfilled_n += 1
            elif r["freshness"] == "suspect":
                suspect_n += 1
            elif r["freshness"] == "realtime":
                realtime_n += 1
        if r["status"] in ("local_saved", "pending_send") and r["observed_at_utc"]:
            a = _age_ms(now, r["observed_at_utc"])
            if a is not None and (oldest_pending_age is None or a > oldest_pending_age):
                oldest_pending_age = a

    link_d = dict(link) if link else None
    if link_d:
        link_d["online"] = bool(link_d.get("online"))
        link_d["injected"] = bool(link_d.get("injected"))
        link_d["queue_full"] = bool(link_d.get("queue_capacity")
                                    and link_d.get("queue_depth") >= link_d.get("queue_capacity"))
    events = []
    for e in evs:
        d = dict(e)
        d["detail"] = _load(d.pop("detail_json", None), {})
        events.append(d)
    anomalies = [e for e in events if e["kind"] in
                 ("queue_full", "dropped", "old_marked_realtime", "missing_seq")]
    received_confirmed = counts.get("received", 0)
    dual = ("本地已保存/待发送 %d 条 · 远端已接收 %d 条 · 失败 %d 条"
            "（本地缓存不显示为远端已收）"
            % (counts.get("local_saved", 0) + counts.get("pending_send", 0),
               received_confirmed, counts.get("failed", 0)))
    return {
        "device_id": device_id,
        "link": link_d,
        "counts": counts,
        "status_label": STATUS_LABEL,
        "received_confirmed": received_confirmed,
        "not_received": counts.get("local_saved", 0) + counts.get("pending_send", 0) + counts.get("failed", 0),
        "dual_state_text": dual,
        "queue": {
            "depth": (link_d or {}).get("queue_depth", 0),
            "capacity": (link_d or {}).get("queue_capacity", 0),
            "full": bool((link_d or {}).get("queue_full")),
            "dropped_total": (link_d or {}).get("dropped_total", 0),
        },
        "freshness": {
            "realtime_received": realtime_n,
            "backfilled_received": backfilled_n,
            "suspect_received": suspect_n,
            "oldest_pending_age_ms": oldest_pending_age,
            "backfill_threshold_ms": BACKFILL_MS,
        },
        "anomalies": anomalies,
        "anomaly_count": len(anomalies),
        "recent_events": events,
        "note": "只有 status=received 才算远端已接收；补传/迟到数据按 observed_at 记年龄，不冒充实时。",
    }


def state(device_id):
    if not device_id:
        return 400, _error("MISSING_DEVICE", "缺少 device_id")
    with _LOCK:
        conn = _db()
        try:
            r = conn.execute("SELECT 1 FROM delivery_links WHERE device_id=?", (device_id,)).fetchone()
        finally:
            conn.close()
    return 200, {"ok": True, "state": _state(device_id)}


def summary(device_id=None):
    with _LOCK:
        conn = _db()
        try:
            devs = [d[0] for d in conn.execute(
                "SELECT DISTINCT device_id FROM delivery_links").fetchall()]
        finally:
            conn.close()
    items = []
    total_anom = 0
    for d in devs:
        s = _state(d)
        total_anom += s["anomaly_count"]
        items.append({"device_id": d, "counts": s["counts"],
                      "received_confirmed": s["received_confirmed"],
                      "anomaly_count": s["anomaly_count"],
                      "queue_full": s["queue"]["full"],
                      "freshness": s["freshness"]})
    return 200, {"ok": True, "device_count": len(devs), "total_anomalies": total_anom,
                 "devices": items,
                 "disclaimer": "本地缓存不显示为远端已收；队列满/丢失不静默隐藏；补传旧数据不冒充实时。"}


def list_units(device_id, status=None, limit=50):
    if not device_id:
        return 400, _error("MISSING_DEVICE", "缺少 device_id")
    try:
        limit = max(1, min(int(limit), 200))
    except (TypeError, ValueError):
        limit = 50
    sql = "SELECT * FROM delivery_units WHERE device_id=?"
    args = [device_id]
    if status:
        if status not in STATUSES:
            return 400, _error("BAD_STATUS", "status 必须是 %s" % "/".join(STATUSES))
        sql += " AND status=?"
        args.append(status)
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
        d["backfilled"] = bool(d.get("backfilled"))
        out.append(d)
    return 200, {"ok": True, "count": len(out), "units": out}


def list_events(device_id=None, limit=50):
    try:
        limit = max(1, min(int(limit), 200))
    except (TypeError, ValueError):
        limit = 50
    sql = "SELECT * FROM delivery_events WHERE 1=1"
    args = []
    if device_id:
        sql += " AND device_id=?"
        args.append(device_id)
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
        out.append(d)
    return 200, {"ok": True, "count": len(out), "events": out}


def retry(payload):
    """受控重试：只把 failed/pending_send 且未超次数上限的单元放回待发送，限量。"""
    if not isinstance(payload, dict):
        return 400, _error("BAD_REQUEST", "请求体必须是 JSON 对象")
    device_id = (payload.get("device_id") or "").strip()
    if not device_id:
        return 400, _error("MISSING_DEVICE", "缺少 device_id")
    try:
        limit = max(1, min(int(payload.get("limit") or 20), 100))
    except (TypeError, ValueError):
        limit = 20
    max_attempts = int(payload.get("max_attempts") or MAX_RETRY)
    now = _now_iso()
    with _LOCK:
        conn = _db()
        try:
            rows = conn.execute(
                "SELECT * FROM delivery_units WHERE device_id=? AND status IN ('failed','pending_send')"
                " AND attempt < ? ORDER BY created_at_utc ASC LIMIT ?",
                (device_id, max_attempts, limit)).fetchall()
            ids = [r["unit_id"] for r in rows]
            for uid in ids:
                conn.execute(
                    "UPDATE delivery_units SET status='pending_send', attempt=attempt+1,"
                    " last_error=NULL WHERE unit_id=?", (uid,))
            if ids:
                _event(conn, device_id, "retry", len(ids), {"retried": len(ids), "limit": limit})
            conn.commit()
        finally:
            conn.close()
    return 200, {"ok": True, "retried": len(ids), "state": _state(device_id)}
