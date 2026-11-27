# -*- coding: utf-8 -*-
"""sensor_state_service.py —— 第 10 周：区分传感器观测与当前状态

一句话
-------------------------------------------------------------------------------
定位、运动、网络这些**来源各自独立**地产生观测，它们**不是同时到达**，
也不是每次都能拿到。本模块回答一个问题：
**「我看到的是『当前状态』，还是『一条旧观测』，还是『这一次根本没有成功』？」**

设计纪律（与前几周一脉相承）
-------------------------------------------------------------------------------
1. **每个来源各自记账，绝不互相顶替**：GNSS 的位置、IMU 的运动、网络的在线状态
   各存各的观测、各自的观测时间与数据年龄。不要求同一时刻采样（课程明确允许）。
2. **观测时间 ≠ 接收时间**：每条观测同时记 `observed_at_utc`（设备观测时刻，权威）
   与 `received_at_utc`（服务端收到时刻）。补传/迟到的数据**按原观测时间解释年龄**，
   不因为"刚收到"就当成"刚刚的状态"。
3. **区分四种结局：未尝试 / 失败 / 成功 / 陈旧**：
   - `not_attempted`：这个来源根本没有上报过（未接入或未尝试——**不假定硬件已上线**）。
   - `failed`：最近一次尝试是**失败**（如 GNSS `no_fix`），本次没有可用值。
   - `success`：最近一次尝试成功，且数据**在有效期内** → 这才是「当前状态」。
   - `stale`：有值，但已超过有效期 → 只能作**历史参考**，绝不能包装成当前位置。
4. **GNSS 无有效解 ≠ 设备故障**：`no_fix` 只说明当时没解出位置（可能信号遮挡），
   它不是硬件坏了的证据。本模块把它记为来源级 `failed/ no_fix`，**不写设备故障**。
5. **无证据不补造位置**：`fix` 事件若缺经纬度直接 400 拒收；没有有效解/已过期时
   `current_value=None`，绝不拿旧值或默认值补一个"位置"。

它只与 server.py 通过 bind() 注入的 db_path / utc_now 耦合，不 import server。
"""

import json
import os
import re
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone

__all__ = [
    "bind", "db_init",
    "SOURCE_DEFS", "source_defs",
    "record_observation", "record_replay", "record_batch",
    "compute_state", "get_source", "list_observations", "summary",
]

_lock = threading.Lock()
_CFG = {
    "db_path": None,
    "utc_now": None,      # () -> ISO8601 Z 字符串
}

# ---------------------------------------------------------------------------
# 各来源定义：哪些事件算"成功取得值"，哪些算"本次尝试失败"，有效期多久
#   ★ ttl（有效期）是语义参数，不是性能参数：超过它，值就不再代表"当前"。
# ---------------------------------------------------------------------------
_SOURCE_ENV_TTL = {
    "gnss": ("SENSOR_STATE_GNSS_TTL_S", 60),
    "motion": ("SENSOR_STATE_MOTION_TTL_S", 6),
    "network": ("SENSOR_STATE_NETWORK_TTL_S", 90),
    "vision": ("SENSOR_STATE_VISION_TTL_S", 120),
}

SOURCE_DEFS = {
    "gnss": {
        "label": "定位（GNSS）",
        "kind": "position",
        "success_events": ("fix",),
        "failure_events": ("no_fix",),
        "evidence_kind": "observation",   # 直接观测
        "value_kind": "position",
        "absent_note": "没有收到任何定位上报：该来源可能未接入，或设备本次未尝试（不假定已上线）。",
        "failure_note": "本次尝试未取得有效解（no_fix）。这只表示当时没有位置可用，**不是设备故障**。",
    },
    "motion": {
        "label": "运动（IMU）",
        "kind": "motion",
        "success_events": ("sample",),
        "failure_events": ("sensor_error",),
        "evidence_kind": "observation",
        "value_kind": "motion",
        "absent_note": "没有收到任何运动数据：IMU 未接入或未上报（不假定已上线）。",
        "failure_note": "IMU 最近一次上报为传感器错误。",
    },
    "network": {
        "label": "网络",
        "kind": "network",
        "success_events": ("online", "heartbeat"),
        "failure_events": ("offline",),
        "evidence_kind": "observation",
        "value_kind": "network",
        "absent_note": "没有收到任何网络事件：无法判断是否在线。",
        "failure_note": "最近一次网络事件为离线。",
    },
    "vision": {
        "label": "画面可用性（视觉·模型推断）",
        "kind": "usability",
        "success_events": ("usable", "occluded", "abstained"),
        "failure_events": ("infer_failed",),
        "evidence_kind": "model_inference",   # 这是模型推断，不是直接观测
        "value_kind": "usability",
        "absent_note": "没有收到任何视觉推理结果。",
        "failure_note": "最近一次视觉推理失败。",
    },
}

SOURCE_ORDER = ("gnss", "motion", "network", "vision")
SOURCE_KINDS = ("live", "replay", "simulated")

# 补传判定：接收时间比观测时间晚超过这么多毫秒，就算"补传/迟到"
BACKFILL_THRESHOLD_MS = int(os.environ.get("SENSOR_STATE_BACKFILL_S", "5")) * 1000
# 同一来源两条观测的"同一时刻"窗口：用于发现取值冲突
CONFLICT_WINDOW_MS = int(os.environ.get("SENSOR_STATE_CONFLICT_WINDOW_S", "2")) * 1000


def _ttl_s(source):
    env, default = _SOURCE_ENV_TTL[source]
    try:
        return int(os.environ.get(env, str(default)))
    except (TypeError, ValueError):
        return default


# ===========================================================================
# 建表（全部 IF NOT EXISTS，旧库平滑升级；不动任何已有表）
# ===========================================================================
_DDL = """
CREATE TABLE IF NOT EXISTS source_observations (
    obs_id            TEXT PRIMARY KEY,
    device_id         TEXT NOT NULL,
    source            TEXT NOT NULL,            -- gnss / motion / network / vision
    event             TEXT NOT NULL,            -- fix / no_fix / sample / online / offline / usable / occluded ...
    ts_utc            TEXT NOT NULL,            -- 排序/年龄基准：观测时间优先，缺失则用接收时间
    ts_basis          TEXT NOT NULL,            -- observed / received_only
    observed_at_utc   TEXT,                     -- 设备观测时刻（权威；未对时=NULL）
    received_at_utc   TEXT NOT NULL,            -- 服务端接收时刻（永远非空）
    age_at_insert_ms  INTEGER,                  -- received - observed（补传量，可空）
    backfilled        INTEGER NOT NULL DEFAULT 0,
    out_of_order      INTEGER NOT NULL DEFAULT 0,
    source_kind       TEXT NOT NULL DEFAULT 'live',   -- live / replay / simulated
    counts_as_live    INTEGER NOT NULL DEFAULT 1,
    value_json        TEXT,
    raw_json          TEXT,
    note              TEXT,
    version           INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_sobs_dev_src ON source_observations(device_id, source, ts_utc DESC);
CREATE INDEX IF NOT EXISTS idx_sobs_dev     ON source_observations(device_id, ts_utc DESC);
"""


# ===========================================================================
# 基础设施
# ===========================================================================
def bind(**kw):
    for k, v in kw.items():
        if k in _CFG:
            _CFG[k] = v


def db_init(conn):
    conn.executescript(_DDL)
    conn.commit()


def _db():
    path = _CFG["db_path"]
    if not path:
        raise RuntimeError("sensor_state_service 未 bind(db_path=...)")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _now_dt():
    fn = _CFG.get("utc_now")
    s = fn() if fn else datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    return _parse_iso(s) or datetime.now(timezone.utc)


def _now_iso():
    return _iso(_now_dt())


def _iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


_ISO_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,6}))?(Z|[+-]\d{2}:?\d{2})?$")


def _parse_iso(s):
    if not s or not isinstance(s, str):
        return None
    s = s.strip()
    m = _ISO_RE.match(s)
    if m:
        y, mo, d, hh, mm, ss, frac, tz = m.groups()
        micro = int((frac or "0").ljust(6, "0"))
        try:
            dt = datetime(int(y), int(mo), int(d), int(hh), int(mm), int(ss), micro, tzinfo=timezone.utc)
        except ValueError:
            return None
        if tz and tz not in ("Z",):
            try:
                sign = 1 if tz[0] == "+" else -1
                tzh = int(tz[1:3])
                tzm = int(tz[3:5]) if len(tz) >= 5 else 0
                dt = dt - sign * timedelta(hours=tzh, minutes=tzm)
            except (ValueError, IndexError):
                return None
        return dt
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d.astimezone(timezone.utc)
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
    return json.dumps(obj, ensure_ascii=False) if obj is not None else None


def _load(s, default):
    if not s:
        return default
    try:
        return json.loads(s)
    except (ValueError, TypeError):
        return default


def source_defs():
    """来源登记表（标签、成功/失败事件、有效期），供前端与探针读取。"""
    items = []
    for src in SOURCE_ORDER:
        d = SOURCE_DEFS[src]
        items.append({
            "source": src, "label": d["label"], "kind": d["kind"],
            "success_events": list(d["success_events"]),
            "failure_events": list(d["failure_events"]),
            "evidence_kind": d["evidence_kind"],
            "ttl_s": _ttl_s(src),
            "absent_note": d["absent_note"],
        })
    return 200, {"ok": True, "sources": items,
                 "note": "各来源独立记账、独立有效期；不要求同一时刻采样。"}


# ===========================================================================
# 观测入库
# ===========================================================================
def _validate_value(source, event, value):
    """把来源取值校验并规范化；越界/缺证据 → 返回 (None, err)。"""
    if value is not None and not isinstance(value, dict):
        return None, _error("SOURCE_BAD_VALUE", "value 必须是对象（键值对）")
    v = dict(value or {})
    if source == "gnss" and event == "fix":
        # ★ 红线：没有经纬度就不许叫"定位成功"，更不许补造位置
        lat, lon = v.get("lat"), v.get("lon")
        if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
            return None, _error(
                "GNSS_FIX_NEEDS_LATLON",
                "GNSS fix 必须带数值 lat / lon；没有经纬度就不能算取得位置（不补造位置）")
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            return None, _error("GNSS_FIX_BAD_COORD", "经纬度超出合法范围")
    if source == "vision" and event in SOURCE_DEFS["vision"]["success_events"]:
        v.setdefault("usability", event)
        v.setdefault("evidence_kind", "model_inference")
    if source == "network" and event in ("online", "heartbeat"):
        v.setdefault("online", True)
    if source == "network" and event == "offline":
        v.setdefault("online", False)
    return v, None


def record_observation(payload):
    """设备/回放入库一条来源观测。返回 (status, dict)。"""
    if not isinstance(payload, dict):
        return 400, _error("BAD_REQUEST", "请求体必须是 JSON 对象")
    device_id = (payload.get("device_id") or "").strip()
    source = (payload.get("source") or "").strip()
    event = (payload.get("event") or "").strip()
    if not device_id:
        return 400, _error("MISSING_DEVICE", "缺少 device_id")
    if source not in SOURCE_DEFS:
        return 400, _error("SOURCE_UNKNOWN", "未知来源: %s（合法：%s）"
                           % (source, "/".join(SOURCE_ORDER)))
    d = SOURCE_DEFS[source]
    if event not in d["success_events"] and event not in d["failure_events"]:
        return 400, _error("SOURCE_BAD_EVENT", "来源 %s 不接受事件 %s（合法：%s）"
                           % (source, event,
                              "/".join(list(d["success_events"]) + list(d["failure_events"]))))

    source_kind = (payload.get("source_kind") or "live").strip()
    if source_kind not in SOURCE_KINDS:
        return 400, _error("SOURCE_BAD_KIND", "source_kind 必须是 %s" % "/".join(SOURCE_KINDS))

    obs_dt = None
    if payload.get("observed_at") is not None:
        obs_dt = _parse_iso(str(payload.get("observed_at")))
        if obs_dt is None:
            return 400, _error("TIME_BAD_FORMAT",
                               "observed_at 不是合法的 ISO8601 时间: %r" % (payload.get("observed_at"),))

    is_success = event in d["success_events"]
    value, verr = _validate_value(source, event, payload.get("value"))
    if verr is not None:
        return 400, verr

    now = _now_dt()
    received_iso = _iso(now)
    if obs_dt is not None:
        ts_iso = _iso(obs_dt)
        ts_basis = "observed"
        age_at_insert = int((now - obs_dt).total_seconds() * 1000)
    else:
        ts_iso = received_iso
        ts_basis = "received_only"
        age_at_insert = None
    backfilled = 1 if (age_at_insert is not None and age_at_insert > BACKFILL_THRESHOLD_MS) else 0

    # 迟到/乱序：这条观测的 ts 比该来源已有的最新 ts 还旧 → 不覆盖当前状态，只保留原始观测
    out_of_order = 0
    with _lock:
        conn = _db()
        try:
            r = conn.execute("SELECT MAX(ts_utc) AS mx FROM source_observations "
                             "WHERE device_id=? AND source=?", (device_id, source)).fetchone()
            if r and r["mx"] and ts_iso < r["mx"]:
                out_of_order = 1
            obs = {
                "obs_id": _new_id("obs_"),
                "device_id": device_id,
                "source": source,
                "event": event,
                "ts_utc": ts_iso,
                "ts_basis": ts_basis,
                "observed_at_utc": _iso(obs_dt) if obs_dt else None,
                "received_at_utc": received_iso,
                "age_at_insert_ms": age_at_insert,
                "backfilled": backfilled,
                "out_of_order": out_of_order,
                "source_kind": source_kind,
                "counts_as_live": 1 if source_kind == "live" else 0,
                "value_json": _dump(value) if value is not None else None,
                "raw_json": _dump(payload.get("raw") if payload.get("raw") is not None
                                  else {"value": payload.get("value")}),
                "note": payload.get("note"),
                "version": 0,
            }
            conn.execute("INSERT INTO source_observations (%s) VALUES (%s)"
                         % (", ".join(obs.keys()), ", ".join("?" for _ in obs)),
                         list(obs.values()))
            conn.commit()
        finally:
            conn.close()

    row = _row_out(obs)
    return 201, {"ok": True, "observation": row}


def record_batch(payload):
    """批量回放（备用路径）：明确来源，逐条入库。默认 source_kind=replay。"""
    if not isinstance(payload, dict):
        return 400, _error("BAD_REQUEST", "请求体必须是 JSON 对象")
    device_id = (payload.get("device_id") or "").strip()
    items = payload.get("items")
    if not device_id:
        return 400, _error("MISSING_DEVICE", "缺少 device_id")
    if not isinstance(items, list) or not items:
        return 400, _error("SOURCE_BAD_BATCH", "items 必须是非空数组")
    kind = (payload.get("source_kind") or "replay").strip()
    if kind not in SOURCE_KINDS:
        return 400, _error("SOURCE_BAD_KIND", "source_kind 必须是 %s" % "/".join(SOURCE_KINDS))
    results, errors = [], []
    for i, it in enumerate(items):
        if not isinstance(it, dict):
            errors.append({"index": i, "error": "item 不是对象"})
            continue
        one = dict(it)
        one.setdefault("device_id", device_id)
        one.setdefault("source_kind", kind)
        status, resp = record_observation(one)
        if status >= 400:
            errors.append({"index": i, "error": resp.get("error")})
        else:
            results.append(resp["observation"])
    return 201, {"ok": True, "count": len(results), "observations": results,
                 "errors": errors, "source_kind": kind}


def record_replay(payload):
    if isinstance(payload, dict):
        payload = dict(payload)
        payload.setdefault("source_kind", "replay")
    return record_batch(payload)


# ===========================================================================
# 行 → dict
# ===========================================================================
def _row_out(obs):
    d = dict(obs)
    for k in ("backfilled", "out_of_order", "counts_as_live"):
        d[k] = bool(d.get(k))
    d["value"] = _load(d.pop("value_json", None), None)
    d["raw"] = _load(d.pop("raw_json", None), None)
    return d


def _obs_rows(device_id, source=None, limit=100):
    conds, args = ["device_id=?"], [device_id]
    if source:
        conds.append("source=?")
        args.append(source)
    sql = ("SELECT * FROM source_observations WHERE " + " AND ".join(conds) +
           " ORDER BY ts_utc DESC, rowid DESC LIMIT ?")
    with _lock:
        conn = _db()
        try:
            rows = conn.execute(sql, args + [int(limit)]).fetchall()
        finally:
            conn.close()
    return [_row_out(r) for r in rows]


def list_observations(device_id, source=None, limit=100):
    if not device_id:
        return 400, _error("MISSING_DEVICE", "缺少 device_id（必须按设备查询）")
    try:
        limit = max(1, min(int(limit), 500))
    except (TypeError, ValueError):
        limit = 100
    if source and source not in SOURCE_DEFS:
        return 400, _error("SOURCE_UNKNOWN", "未知来源: %s" % source)
    rows = _obs_rows(device_id, source, limit)
    return 200, {"ok": True, "device_id": device_id, "count": len(rows),
                 "observations": rows,
                 "note": "原始观测按原样保留；age/backfilled/out_of_order 字段可用于核对时序。"}


# ===========================================================================
# 核心：逐来源计算「当前状态 vs 旧观测」
# ===========================================================================
def _age_ms(now, ts_iso):
    dt = _parse_iso(ts_iso)
    if dt is None:
        return None
    return int((now - dt).total_seconds() * 1000)


def _hint(source, status, age_ms, last_success_age_ms, latest_event):
    d = SOURCE_DEFS[source]
    label = d["label"]
    if status == "not_attempted":
        return d["absent_note"]
    if status == "failed":
        if source == "gnss" and latest_event == "no_fix":
            tail = ("" if last_success_age_ms is None
                    else "上一次有效位置是 %s，只能作历史参考。" % fmt_age(last_success_age_ms))
            return ("%s：本次尝试未取得有效解（no_fix）——这不等于设备故障，当前没有位置。%s"
                    % (label, tail))
        return d["failure_note"]
    if status == "stale":
        if source == "gnss":
            return ("%s：只有陈旧坐标（最近一次有效位置在 %s，已超过 %d 秒有效期），"
                    "**不代表当前位置**。" % (label, fmt_age(age_ms), _ttl_s(source)))
        return ("%s：最近一次数据在 %s，已超过 %d 秒有效期，不能代表当前状态。"
                % (label, fmt_age(age_ms), _ttl_s(source)))
    # success
    return "%s：当前有效（最近一次观测在 %s）。" % (label, fmt_age(age_ms))


def fmt_age(ms):
    if ms is None:
        return "未知"
    if ms < 0:
        return "0 秒前（时钟偏差）"
    s = ms / 1000.0
    if s < 60:
        return "%.1f 秒前" % s
    if s < 3600:
        return "%.1f 分钟前" % (s / 60.0)
    return "%.1f 小时前" % (s / 3600.0)


def _compute_one(conn, device_id, source, now):
    ttl = _ttl_s(source)
    d = SOURCE_DEFS[source]
    latest = conn.execute(
        "SELECT * FROM source_observations WHERE device_id=? AND source=? "
        "ORDER BY ts_utc DESC, rowid DESC LIMIT 1", (device_id, source)).fetchone()
    last_ok = conn.execute(
        "SELECT * FROM source_observations WHERE device_id=? AND source=? AND event IN (%s) "
        "ORDER BY ts_utc DESC, rowid DESC LIMIT 1"
        % ",".join("?" for _ in d["success_events"]),
        (device_id, source) + tuple(d["success_events"])).fetchone()
    cnt = conn.execute(
        "SELECT COUNT(*) AS n, "
        "SUM(CASE WHEN event IN (%s) THEN 1 ELSE 0 END) AS ok, "
        "SUM(CASE WHEN backfilled=1 THEN 1 ELSE 0 END) AS bf, "
        "SUM(CASE WHEN out_of_order=1 THEN 1 ELSE 0 END) AS oo "
        "FROM source_observations WHERE device_id=? AND source=?"
        % ",".join("?" for _ in d["success_events"]),
        tuple(d["success_events"]) + (device_id, source)).fetchone()

    base = {
        "source": source,
        "label": d["label"],
        "kind": d["kind"],
        "evidence_kind": d["evidence_kind"],
        "ttl_s": ttl,
        "observation_count": int(cnt["n"] or 0),
        "success_count": int(cnt["ok"] or 0),
        "backfilled_count": int(cnt["bf"] or 0),
        "out_of_order_count": int(cnt["oo"] or 0),
    }

    last_success = None
    last_success_age = None
    if last_ok is not None:
        lo = _row_out(last_ok)
        last_success_age = _age_ms(now, lo["ts_utc"])
        last_success = {
            "obs_id": lo["obs_id"],
            "value": lo["value"],
            "observed_at_utc": lo["observed_at_utc"],
            "received_at_utc": lo["received_at_utc"],
            "ts_basis": lo["ts_basis"],
            "age_ms": last_success_age,
            "is_stale": last_success_age is not None and last_success_age > ttl * 1000,
            "source_kind": lo["source_kind"],
            "counts_as_live": lo["counts_as_live"],
        }

    if latest is None:
        base.update({
            "status": "not_attempted", "is_current": False, "current_value": None,
            "latest_attempt": None, "last_success": last_success,
            "last_success_age_ms": last_success_age,
            "user_hint": _hint(source, "not_attempted", None, last_success_age, None),
        })
        return base

    lo = _row_out(latest)
    age = _age_ms(now, lo["ts_utc"])
    ev = lo["event"]
    is_failure = ev in d["failure_events"]
    if is_failure:
        status = "failed" if (age is not None and age <= ttl * 1000) else "stale"
        current_value = None
    else:
        status = "success" if (age is not None and age <= ttl * 1000) else "stale"
        current_value = lo["value"] if status == "success" else None

    latest_attempt = {
        "obs_id": lo["obs_id"],
        "event": ev,
        "ts_utc": lo["ts_utc"],
        "observed_at_utc": lo["observed_at_utc"],
        "received_at_utc": lo["received_at_utc"],
        "ts_basis": lo["ts_basis"],
        "age_ms": age,
        "outcome": "failed" if is_failure else "success",
        "backfilled": lo["backfilled"],
        "out_of_order": lo["out_of_order"],
        "value": lo["value"],
        "source_kind": lo["source_kind"],
        "counts_as_live": lo["counts_as_live"],
    }
    base.update({
        "status": status,
        "is_current": status == "success",
        "current_value": current_value,
        "age_ms": age,
        "data_age_ms": age,               # 数据年龄（前端直接用这个）
        "observed_at_utc": lo["observed_at_utc"],
        "received_at_utc": lo["received_at_utc"],
        "ts_basis": lo["ts_basis"],
        "latest_attempt": latest_attempt,
        "last_success": last_success,
        "last_success_age_ms": last_success_age,
        "failure_reason": (ev if is_failure else None),
        "user_hint": _hint(source, status, age, last_success_age, ev),
    })
    return base


def compute_state(device_id):
    """返回某设备所有来源的当前状态（每个来源独立）。"""
    if not device_id:
        return None
    now = _now_dt()
    with _lock:
        conn = _db()
        try:
            states = {src: _compute_one(conn, device_id, src, now) for src in SOURCE_ORDER}
        finally:
            conn.close()
    current = [s for s in SOURCE_ORDER if states[s]["status"] == "success"]
    stale = [s for s in SOURCE_ORDER if states[s]["status"] == "stale"]
    failed = [s for s in SOURCE_ORDER if states[s]["status"] == "failed"]
    missing = [s for s in SOURCE_ORDER if states[s]["status"] == "not_attempted"]
    return {
        "device_id": device_id,
        "as_of_utc": _iso(now),
        "sources": states,
        "order": list(SOURCE_ORDER),
        "overall": {
            "current": current, "stale": stale, "failed": failed, "missing": missing,
            "current_count": len(current), "total_sources": len(SOURCE_ORDER),
            "note": ("共 %d 个来源：当前可用 %d 个，陈旧 %d 个，本次失败 %d 个，未尝试 %d 个。"
                     % (len(SOURCE_ORDER), len(current), len(stale), len(failed), len(missing))),
        },
    }


def get_source(device_id, source):
    if not device_id:
        return 400, _error("MISSING_DEVICE", "缺少 device_id")
    if source not in SOURCE_DEFS:
        return 400, _error("SOURCE_UNKNOWN", "未知来源: %s" % source)
    st = compute_state(device_id)
    return 200, {"ok": True, "source": st["sources"][source], "as_of_utc": st["as_of_utc"]}


def state_endpoint(device_id):
    if not device_id:
        return 400, _error("MISSING_DEVICE", "缺少 device_id（必须按设备查询；不假定某台设备在线）")
    st = compute_state(device_id)
    return 200, {"ok": True, "state": st}


def summary(device_id):
    if not device_id:
        return 400, _error("MISSING_DEVICE", "缺少 device_id")
    st = compute_state(device_id)
    per_source = {}
    for src in SOURCE_ORDER:
        s = st["sources"][src]
        per_source[src] = {
            "label": s["label"], "status": s["status"], "is_current": s["is_current"],
            "data_age_ms": s.get("data_age_ms"), "observation_count": s["observation_count"],
            "success_count": s["success_count"], "backfilled_count": s["backfilled_count"],
            "out_of_order_count": s["out_of_order_count"], "ttl_s": s["ttl_s"],
        }
    return 200, {"ok": True, "device_id": device_id, "as_of_utc": st["as_of_utc"],
                 "per_source": per_source, "overall": st["overall"],
                 "note": "状态由最近一条观测 + 有效期规则推出；陈旧值不会被当作当前状态。"}
