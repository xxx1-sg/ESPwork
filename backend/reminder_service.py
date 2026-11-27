# -*- coding: utf-8 -*-
"""reminder_service.py —— 第 12 周：让用户纠错影响后续提醒

一句话
-------------------------------------------------------------------------------
用户说「这次不用提醒」之后，系统要**记住这次的选择**，又要**能恢复默认**。
本模块把「主动提醒」从"每来一次就弹一次"升级成一条**受控的、可解释、可撤回**的
提醒治理链：

    事件（多源上下文 / 视觉 / 摇一摇…）
        │  ① 去重：同一事件（device+kind+event_key）只提醒一次，重放不再打扰
        │  ② 偏好：本轮偏好 > 默认配置；off 关掉、snooze 稍后再来
        │  ③ 冷却：刚被忽略/纠正过的类型，在一段时间内不再提醒
        ▼
    提醒（pending）── 用户反馈 ──▶ 确认 / 纠正 / 忽略 / 稍后 / 恢复默认
        │                              │
        │                              ├─ 写「本轮偏好」（短期上下文，可查看/清除）
        │                              └─ 或写「默认配置」（带版本历史，可回退）
        ▼
    结构化反馈 + 配置版本 + 前后对照（重复提醒次数 / 任务结果 / 多源交互增量）

设计纪律（对应当堂验证）
-------------------------------------------------------------------------------
1. **同一事件重放不重复触发**：`event_key` 是事件身份，同一 `(device,kind,event_key)`
   只在第一次进入决策，之后的重放一律 `duplicate_event_replay`，不会新建提醒。
2. **用户关闭后不继续打扰**：忽略 / 纠错会把该类型写成本轮 `off` 并进入冷却，
   后续新的同类事件在冷却期内不再提醒（由服务端记住，不依赖前端）。
3. **能查看并清除本轮偏好**：本轮偏好（短期上下文）单独存放，可查询、可一键清除，
   清除即"恢复默认"。
4. **保存反馈 ≠ 在线训练 / 自动学习成功**：这里全部是**显式规则**的调整，
   不训练模型、不做自动个性化；每条提示都附同一句免责说明。
5. **不硬编结论**：提醒只由明确的事件（kind + event_key）驱动；缺设备/缺 kind/
   缺事件标识一律 400，绝不替某台设备凭空造一条提醒。

它只通过 bind() 注入 db_path / utc_now；多源扫描时 import context_service（第 11 周）
读上下文，不 import server。
"""

import json
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone

import context_service

__all__ = [
    "bind", "db_init",
    "KINDS", "kinds_info",
    "ingest_event", "list_reminders", "get_reminder", "respond_reminder",
    "get_round", "clear_round",
    "get_config", "list_config_versions", "set_config", "rollback_config",
    "compare", "scan_context", "summary", "list_feedback",
]

# 冷却与稍后的默认时长（秒）；都是语义参数，可环境变量覆盖。
COOLDOWN_S = int(os.environ.get("SENSOR_REMINDER_COOLDOWN_S", "300"))
SNOOZE_S = int(os.environ.get("SENSOR_REMINDER_SNOOZE_S", "60"))

# 五类有限反馈规则（本周只认这五个动作，别的都拒收）
ACTIONS = ("confirm", "correct", "ignore", "later", "restore_default")
ACTION_LABELS = {
    "confirm": "确认",
    "correct": "纠正",
    "ignore": "忽略",
    "later": "稍后",
    "restore_default": "恢复默认",
}

SOURCES_KIND = ("live", "simulated", "replay", "context")

# 提醒类型登记表。每种 type 对应一类可被关掉/稍后的打扰。
KINDS = {
    "location_stale": {
        "label": "位置过期 / 未取得有效位置",
        "source": "gnss",
        "priority": 100,
        "multi_source": False,
        "trigger": "GNSS 最近一次 fix 超出有效期，或本次 no_fix（无有效解，不等于设备故障）。",
        "question": "最近没有可用的当前位置（过期或本次无解）。要不要现在重新定位一次？",
    },
    "motion_stale": {
        "label": "运动数据过期",
        "source": "motion",
        "priority": 60,
        "multi_source": False,
        "trigger": "IMU 最近一次样本超出有效期或从未上报。",
        "question": "运动数据已过期，无法确认是否在移动。要不要重新采集一次运动数据？",
    },
    "network_location_conflict": {
        "label": "网络在线但位置未更新",
        "source": "gnss+network",
        "priority": 120,
        "multi_source": True,
        "trigger": "网络在线事件在有效期内，但位置陈旧/无解（跨来源冲突）。",
        "question": "设备网络在线，但位置未更新。要不要检查定位来源 / 重新定位？",
    },
    "vision_unusable": {
        "label": "画面不可用（疑似遮挡·模型推断）",
        "source": "vision",
        "priority": 110,
        "multi_source": False,
        "trigger": "视觉可用性为 occluded / abstained（模型推断，不等于危险）。",
        "question": "这次没看清现场（画面疑似被遮挡，模型推断）。要不要重拍一张？（不等于危险）",
    },
}
KIND_ORDER = ("location_stale", "motion_stale", "network_location_conflict", "vision_unusable")

# 第 11 周上下文 pending/conflict → 本周提醒类型的映射（多源扫描用）。
_CONTEXT_PENDING_MAP = {
    "location": "location_stale",
    "moving": "motion_stale",
    "network_location": "network_location_conflict",
    "usability": "vision_unusable",
}

DISCLAIMER = ("保存用户反馈只是显式规则的调整（记住这次选择 / 可恢复默认），"
              "不等于在线训练，也不代表自动学习成功。")

_lock = threading.Lock()
_CFG = {"db_path": None, "utc_now": None}

# ===========================================================================
# 建表（全部 IF NOT EXISTS，旧库平滑升级；不动任何已有表）
# ===========================================================================
_DDL = """
CREATE TABLE IF NOT EXISTS reminder_reminders (
    reminder_id       TEXT PRIMARY KEY,
    device_id         TEXT NOT NULL,
    kind              TEXT NOT NULL,
    event_key         TEXT NOT NULL,
    title             TEXT,
    question          TEXT,
    status            TEXT NOT NULL,            -- pending/acknowledged/corrected/ignored/snoozed/restored/expired
    decision_reason   TEXT,
    priority          INTEGER NOT NULL DEFAULT 100,
    source_kind       TEXT NOT NULL DEFAULT 'live',   -- live/simulated/replay/context
    payload_json      TEXT,
    created_at_utc    TEXT NOT NULL,
    answered_at_utc   TEXT,
    answered_by       TEXT,
    feedback_action   TEXT,
    feedback_text     TEXT,
    cooldown_until_utc TEXT,
    pref_effect_json  TEXT,
    version           INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_rm_dev  ON reminder_reminders(device_id, created_at_utc DESC);
CREATE INDEX IF NOT EXISTS idx_rm_stat ON reminder_reminders(status);
CREATE UNIQUE INDEX IF NOT EXISTS idx_rm_dedup ON reminder_reminders(device_id, kind, event_key);

-- 每一个进入决策的事件都留痕（含被去重/被偏好拦下的），用于统计与"前后对照"
CREATE TABLE IF NOT EXISTS reminder_events (
    event_row_id   TEXT PRIMARY KEY,
    device_id      TEXT NOT NULL,
    kind           TEXT NOT NULL,
    event_key      TEXT NOT NULL,
    fired          INTEGER NOT NULL DEFAULT 0,
    reminder_id    TEXT,
    reason         TEXT,
    source_kind    TEXT,
    created_at_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rme_dev ON reminder_events(device_id, created_at_utc DESC);

-- 本轮偏好（短期上下文）：可查看、可清除；清除即恢复默认
CREATE TABLE IF NOT EXISTS reminder_round_prefs (
    device_id        TEXT NOT NULL,
    kind             TEXT NOT NULL,
    mode             TEXT NOT NULL,             -- off / snooze
    snooze_until_utc TEXT,
    set_at_utc       TEXT NOT NULL,
    set_by           TEXT,
    note             TEXT,
    PRIMARY KEY(device_id, kind)
);

-- 默认配置（持久、带版本）
CREATE TABLE IF NOT EXISTS reminder_configs (
    device_id      TEXT PRIMARY KEY,
    version        INTEGER NOT NULL DEFAULT 0,
    config_json    TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL,
    updated_by     TEXT,
    note           TEXT
);

-- 默认配置的版本历史（每次变更/回退都留一条，可回退到任一历史版本）
CREATE TABLE IF NOT EXISTS reminder_config_versions (
    change_id      TEXT PRIMARY KEY,
    device_id      TEXT NOT NULL,
    version        INTEGER NOT NULL,
    config_json    TEXT NOT NULL,
    action         TEXT NOT NULL,               -- set / rollback / reset
    reason         TEXT,
    actor          TEXT,
    created_at_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rmcv_dev ON reminder_config_versions(device_id, version DESC);

-- 结构化反馈（供后续课程/迁移直接使用）
CREATE TABLE IF NOT EXISTS reminder_feedback (
    feedback_id    TEXT PRIMARY KEY,
    reminder_id    TEXT,
    device_id      TEXT NOT NULL,
    kind           TEXT NOT NULL,
    action         TEXT NOT NULL,
    scope          TEXT,
    text           TEXT,
    actor          TEXT,
    created_at_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rmfb_dev ON reminder_feedback(device_id, created_at_utc DESC);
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
        raise RuntimeError("reminder_service 未 bind(db_path=...)")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _now_dt():
    fn = _CFG.get("utc_now")
    s = fn() if fn else datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    d = _parse_iso(s)
    return d or datetime.now(timezone.utc)


def _iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


_ISO_RE = None


def _parse_iso(s):
    if not s or not isinstance(s, str):
        return None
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


# ===========================================================================
# 登记表
# ===========================================================================
def kinds_info():
    items = []
    for k in KIND_ORDER:
        d = KINDS[k]
        items.append({
            "kind": k, "label": d["label"], "source": d["source"],
            "priority": d["priority"], "multi_source": d["multi_source"],
            "trigger": d["trigger"], "question": d["question"],
            "default_mode": "on",
            "actions": list(ACTIONS),
        })
    return 200, {
        "ok": True,
        "kinds": items,
        "actions": [{"action": a, "label": ACTION_LABELS[a]} for a in ACTIONS],
        "cooldown_s": COOLDOWN_S,
        "snooze_s": SNOOZE_S,
        "disclaimer": DISCLAIMER,
        "note": "五类有限反馈：确认/纠正/忽略/稍后/恢复默认；全部是显式规则，不做在线训练。",
    }


# ===========================================================================
# 偏好：默认配置（带版本）+ 本轮偏好（短期上下文）
# ===========================================================================
def _default_config():
    return {k: "on" for k in KIND_ORDER}


def _read_config_row(device_id):
    with _lock:
        conn = _db()
        try:
            return conn.execute("SELECT * FROM reminder_configs WHERE device_id=?",
                                (device_id,)).fetchone()
        finally:
            conn.close()


def _get_config_internal(device_id):
    """返回 (version, config_dict, updated_at)。无记录时返回 (0, 全 on, None)。"""
    row = _read_config_row(device_id)
    if row is None:
        return 0, _default_config(), None
    cfg = _default_config()
    cfg.update(_load(row["config_json"], {}) or {})
    return int(row["version"]), cfg, row["updated_at_utc"]


def _write_config(device_id, config, action, reason, actor):
    """写入一个新版本（version = 当前+1），并追加到版本历史。"""
    cur_v, _cur_cfg, _ = _get_config_internal(device_id)
    new_v = cur_v + 1
    now = _iso(_now_dt())
    cfg_json = _dump(config)
    with _lock:
        conn = _db()
        try:
            conn.execute(
                "INSERT INTO reminder_configs (device_id, version, config_json, updated_at_utc, updated_by, note) "
                "VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(device_id) DO UPDATE SET version=excluded.version, config_json=excluded.config_json, "
                "updated_at_utc=excluded.updated_at_utc, updated_by=excluded.updated_by, note=excluded.note",
                (device_id, new_v, cfg_json, now, actor or "user", reason))
            conn.execute(
                "INSERT INTO reminder_config_versions (change_id, device_id, version, config_json, action, reason, actor, created_at_utc) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (_new_id("rmcv_"), device_id, new_v, cfg_json, action, reason, actor or "user", now))
            conn.commit()
        finally:
            conn.close()
    return new_v


def _set_default_mode(device_id, kind, mode, actor, reason):
    _v, cfg, _ = _get_config_internal(device_id)
    cfg = dict(cfg)
    cfg[kind] = mode
    return _write_config(device_id, cfg, "set", reason or ("默认配置：%s=%s" % (kind, mode)), actor)


def _get_round_internal(device_id):
    with _lock:
        conn = _db()
        try:
            rows = conn.execute("SELECT * FROM reminder_round_prefs WHERE device_id=?",
                                (device_id,)).fetchall()
        finally:
            conn.close()
    out = {}
    for r in rows:
        out[r["kind"]] = {
            "mode": r["mode"], "snooze_until_utc": r["snooze_until_utc"],
            "set_at_utc": r["set_at_utc"], "set_by": r["set_by"], "note": r["note"],
        }
    return out


def _set_round(device_id, kind, mode, snooze_until, by, note):
    with _lock:
        conn = _db()
        try:
            conn.execute(
                "INSERT INTO reminder_round_prefs (device_id, kind, mode, snooze_until_utc, set_at_utc, set_by, note) "
                "VALUES (?,?,?,?,?,?,?) "
                "ON CONFLICT(device_id, kind) DO UPDATE SET mode=excluded.mode, "
                "snooze_until_utc=excluded.snooze_until_utc, set_at_utc=excluded.set_at_utc, "
                "set_by=excluded.set_by, note=excluded.note",
                (device_id, kind, mode, snooze_until, _iso(_now_dt()), by or "user", note))
            conn.commit()
        finally:
            conn.close()


def _clear_round(device_id, kind=None):
    with _lock:
        conn = _db()
        try:
            if kind:
                cur = conn.execute("DELETE FROM reminder_round_prefs WHERE device_id=? AND kind=?",
                                   (device_id, kind))
            else:
                cur = conn.execute("DELETE FROM reminder_round_prefs WHERE device_id=?", (device_id,))
            conn.commit()
            return cur.rowcount
        finally:
            conn.close()


def _clear_cooldown(device_id, kind=None):
    """清除冷却时间：用户主动"清除本轮偏好/恢复默认"时，应真的能重新收到提醒。"""
    with _lock:
        conn = _db()
        try:
            if kind:
                cur = conn.execute(
                    "UPDATE reminder_reminders SET cooldown_until_utc=NULL "
                    "WHERE device_id=? AND kind=? AND cooldown_until_utc IS NOT NULL",
                    (device_id, kind))
            else:
                cur = conn.execute(
                    "UPDATE reminder_reminders SET cooldown_until_utc=NULL "
                    "WHERE device_id=? AND cooldown_until_utc IS NOT NULL", (device_id,))
            conn.commit()
            return cur.rowcount
        finally:
            conn.close()


def _effective_modes(device_id, now=None):
    """本轮偏好 > 默认配置，合成每种提醒类型的"当前生效模式"。"""
    if now is None:
        now = _now_dt()
    version, cfg, updated = _get_config_internal(device_id)
    round_prefs = _get_round_internal(device_id)
    out = {}
    for k in KIND_ORDER:
        base = cfg.get(k, "on")
        r = round_prefs.get(k)
        if r:
            if r["mode"] == "snooze":
                su = _parse_iso(r.get("snooze_until_utc"))
                if su is not None and now < su:
                    out[k] = {"mode": "snooze", "scope": "round", "base_mode": base,
                              "snooze_until_utc": r.get("snooze_until_utc"),
                              "set_by": r.get("set_by"), "note": r.get("note")}
                    continue
                # 稍后已到期：回落到默认，但把"本轮曾稍后"如实标出
                out[k] = {"mode": base, "scope": "default", "base_mode": base,
                          "round_expired": "snooze", "snooze_until_utc": r.get("snooze_until_utc")}
                continue
            out[k] = {"mode": "off", "scope": "round", "base_mode": base,
                      "set_by": r.get("set_by"), "note": r.get("note")}
            continue
        out[k] = {"mode": base, "scope": "default", "base_mode": base, "config_version": version}
    return out, version, cfg, updated, round_prefs


def get_config(device_id):
    if not device_id:
        return 400, _error("MISSING_DEVICE", "缺少 device_id（提醒偏好必须绑定到一台设备）")
    eff, version, cfg, updated, round_prefs = _effective_modes(device_id)
    return 200, {
        "ok": True, "device_id": device_id,
        "config_version": version,
        "config": cfg,
        "round_prefs": {k: v for k, v in round_prefs.items()},
        "effective": eff,
        "updated_at_utc": updated,
        "disclaimer": DISCLAIMER,
        "note": "生效模式 = 本轮偏好 > 默认配置；本轮偏好可清除，默认配置可回退到历史版本。",
    }


def list_config_versions(device_id, limit=30):
    if not device_id:
        return 400, _error("MISSING_DEVICE", "缺少 device_id")
    try:
        limit = max(1, min(int(limit), 200))
    except (TypeError, ValueError):
        limit = 30
    with _lock:
        conn = _db()
        try:
            rows = conn.execute(
                "SELECT * FROM reminder_config_versions WHERE device_id=? "
                "ORDER BY version DESC, rowid DESC LIMIT ?", (device_id, limit)).fetchall()
        finally:
            conn.close()
    items = []
    for r in rows:
        items.append({
            "change_id": r["change_id"], "version": r["version"],
            "config": _load(r["config_json"], {}), "action": r["action"],
            "reason": r["reason"], "actor": r["actor"], "created_at_utc": r["created_at_utc"],
        })
    return 200, {"ok": True, "device_id": device_id, "count": len(items), "versions": items,
                 "note": "每次 set / rollback / reset 都会新增一个版本，可回退到任一历史版本。"}


def set_config(payload):
    payload = payload or {}
    device_id = (payload.get("device_id") or "").strip()
    kind = (payload.get("kind") or "").strip()
    mode = (payload.get("mode") or "").strip()
    if not device_id:
        return 400, _error("MISSING_DEVICE", "缺少 device_id")
    if kind not in KINDS:
        return 400, _error("REMINDER_UNKNOWN_KIND", "未知提醒类型: %s（合法：%s）"
                           % (kind, "/".join(KIND_ORDER)))
    if mode not in ("on", "off"):
        return 400, _error("REMINDER_BAD_MODE", "mode 只能是 on / off（收到 %r）" % mode)
    version = _set_default_mode(device_id, kind, mode,
                                payload.get("by") or "user",
                                payload.get("reason") or "显式设置默认偏好")
    return 200, {"ok": True, "device_id": device_id, "kind": kind, "mode": mode,
                 "config_version": version, "disclaimer": DISCLAIMER,
                 "note": "已写入默认配置并生成新版本（可回退）。"}


def rollback_config(payload):
    payload = payload or {}
    device_id = (payload.get("device_id") or "").strip()
    if not device_id:
        return 400, _error("MISSING_DEVICE", "缺少 device_id")
    try:
        target = int(payload.get("version"))
    except (TypeError, ValueError):
        return 400, _error("REMINDER_BAD_VERSION", "version 必须是整数（要回退到的历史版本号）")
    with _lock:
        conn = _db()
        try:
            row = conn.execute(
                "SELECT * FROM reminder_config_versions WHERE device_id=? AND version=? "
                "ORDER BY rowid DESC LIMIT 1", (device_id, target)).fetchone()
        finally:
            conn.close()
    if row is None:
        return 404, _error("REMINDER_VERSION_NOT_FOUND",
                           "该设备没有版本 %d 的历史配置，无法回退" % target)
    cfg = _load(row["config_json"], _default_config()) or _default_config()
    new_v = _write_config(device_id, cfg, "rollback",
                          payload.get("reason") or ("回退到版本 %d" % target),
                          payload.get("by") or "user")
    return 200, {"ok": True, "device_id": device_id, "rolled_back_to": target,
                 "new_version": new_v, "config": cfg, "disclaimer": DISCLAIMER,
                 "note": "回退是「再写一个新版本」：历史版本不会被删除，可继续追溯。"}


def get_round(device_id):
    if not device_id:
        return 400, _error("MISSING_DEVICE", "缺少 device_id")
    eff, version, cfg, updated, round_prefs = _effective_modes(device_id)
    items = []
    for k in KIND_ORDER:
        items.append({
            "kind": k, "label": KINDS[k]["label"],
            "round": round_prefs.get(k),
            "effective": eff[k],
        })
    return 200, {"ok": True, "device_id": device_id, "round_prefs": round_prefs,
                 "items": items, "config_version": version,
                 "note": "本轮偏好是短期上下文：可查看、可清除；清除后回到默认配置。"}


def clear_round(payload):
    payload = payload or {}
    device_id = (payload.get("device_id") or "").strip()
    kind = (payload.get("kind") or "").strip() or None
    if not device_id:
        return 400, _error("MISSING_DEVICE", "缺少 device_id")
    if kind and kind not in KINDS:
        return 400, _error("REMINDER_UNKNOWN_KIND", "未知提醒类型: %s" % kind)
    before = _get_round_internal(device_id)
    removed = _clear_round(device_id, kind)
    cd_cleared = _clear_cooldown(device_id, kind)
    after = _get_round_internal(device_id)
    eff, version, cfg, updated, _ = _effective_modes(device_id)
    return 200, {"ok": True, "device_id": device_id, "removed": removed,
                 "cooldown_cleared": cd_cleared,
                 "round_before": before, "round_after": after,
                 "effective": eff, "config_version": version,
                 "note": "已清除本轮偏好（%d 项）并解除冷却（%d 条），回到默认配置；这不影响默认配置的历史版本。"
                         % (removed, cd_cleared)}


# ===========================================================================
# 提醒决策：去重 → 偏好 → 冷却
# ===========================================================================
def _latest_cooldown(device_id, kind):
    with _lock:
        conn = _db()
        try:
            r = conn.execute(
                "SELECT cooldown_until_utc FROM reminder_reminders WHERE device_id=? AND kind=? "
                "AND cooldown_until_utc IS NOT NULL ORDER BY cooldown_until_utc DESC LIMIT 1",
                (device_id, kind)).fetchone()
        finally:
            conn.close()
    return _parse_iso(r["cooldown_until_utc"]) if r else None


def _seen_event(device_id, kind, event_key):
    with _lock:
        conn = _db()
        try:
            r = conn.execute(
                "SELECT * FROM reminder_events WHERE device_id=? AND kind=? AND event_key=? "
                "ORDER BY created_at_utc ASC, rowid ASC LIMIT 1",
                (device_id, kind, event_key)).fetchone()
        finally:
            conn.close()
    return r


def _decide(device_id, kind, event_key, now, eff):
    """纯判定（不落库）：返回是否应该提醒，以及为什么。"""
    prev = _seen_event(device_id, kind, event_key)
    if prev is not None:
        return {"fired": False, "reason": "duplicate_event_replay",
                "duplicate": True,
                "existing_reminder_id": prev["reminder_id"] if prev["fired"] else None,
                "detail": "同一事件（device+kind+event_key）已经进入过决策，重放不重复提醒。"}
    e = eff[kind]
    if e["mode"] == "off":
        return {"fired": False, "reason": "pref_off", "scope": e.get("scope"),
                "detail": "该类型提醒已被关闭（生效模式=off，来源=%s）。" % e.get("scope")}
    if e["mode"] == "snooze":
        return {"fired": False, "reason": "snoozed_until", "scope": "round",
                "snooze_until_utc": e.get("snooze_until_utc"),
                "detail": "该类型提醒被设为稍后（至 %s），期间不打扰。" % e.get("snooze_until_utc")}
    cd = _latest_cooldown(device_id, kind)
    if cd is not None and now < cd:
        return {"fired": False, "reason": "cooldown_until", "until_utc": _iso(cd),
                "detail": "该类型刚被忽略/纠正过，冷却期（到 %s）内不再提醒。" % _iso(cd)}
    return {"fired": True, "reason": "triggered", "scope": e.get("scope")}


def _row_reminder(r):
    if r is None:
        return None
    d = dict(r)
    d["payload"] = _load(d.pop("payload_json", None), None)
    d["pref_effect"] = _load(d.pop("pref_effect_json", None), None)
    return d


def _create_reminder(device_id, kind, event_key, payload, source_kind, now, reason):
    d = KINDS[kind]
    rid = _new_id("rmd_")
    title = d["label"]
    rec = {
        "reminder_id": rid,
        "device_id": device_id,
        "kind": kind,
        "event_key": event_key,
        "title": title,
        "question": (payload or {}).get("question") or d["question"],
        "status": "pending",
        "decision_reason": reason,
        "priority": d["priority"],
        "source_kind": source_kind,
        "payload_json": _dump(payload),
        "created_at_utc": _iso(now),
        "version": 0,
    }
    with _lock:
        conn = _db()
        try:
            conn.execute("INSERT INTO reminder_reminders (%s) VALUES (%s)"
                         % (", ".join(rec.keys()), ", ".join("?" for _ in rec)),
                         list(rec.values()))
            conn.commit()
        finally:
            conn.close()
    return rid


def _log_event(device_id, kind, event_key, fired, reminder_id, reason, source_kind, now):
    with _lock:
        conn = _db()
        try:
            conn.execute(
                "INSERT INTO reminder_events (event_row_id, device_id, kind, event_key, fired, "
                "reminder_id, reason, source_kind, created_at_utc) VALUES (?,?,?,?,?,?,?,?,?)",
                (_new_id("rev_"), device_id, kind, event_key, 1 if fired else 0,
                 reminder_id, reason, source_kind, _iso(now)))
            conn.commit()
        finally:
            conn.close()


def _ingest(device_id, kind, event_key, payload=None, source_kind="live"):
    now = _now_dt()
    eff, version, cfg, updated, _rp = _effective_modes(device_id, now)
    dec = _decide(device_id, kind, event_key, now, eff)
    reminder_id = None
    reminder = None
    if dec["fired"]:
        try:
            reminder_id = _create_reminder(device_id, kind, event_key, payload, source_kind, now,
                                           dec["reason"])
        except sqlite3.IntegrityError:
            # 并发下同一事件被重复创建：按去重处理，不重复提醒
            prev = _seen_event(device_id, kind, event_key)
            dec = {"fired": False, "reason": "duplicate_event_replay", "duplicate": True,
                   "existing_reminder_id": prev["reminder_id"] if prev else None}
            reminder_id = prev["reminder_id"] if prev else None
        else:
            reminder = get_reminder(reminder_id)[1].get("reminder")
    _log_event(device_id, kind, event_key, dec.get("fired", False), reminder_id,
               dec["reason"], source_kind, now)
    return {"decision": dec, "reminder": reminder, "reminder_id": reminder_id,
            "effective": eff[kind], "config_version": version}


def ingest_event(payload):
    """POST /api/v1/reminder/event —— 一个提醒事件进入治理链（去重→偏好→冷却）。"""
    if not isinstance(payload, dict):
        return 400, _error("BAD_REQUEST", "请求体必须是 JSON 对象")
    device_id = (payload.get("device_id") or "").strip()
    kind = (payload.get("kind") or "").strip()
    event_key = (payload.get("event_key") or "").strip()
    if not device_id:
        return 400, _error("MISSING_DEVICE", "缺少 device_id（不替任何设备凭空造提醒）")
    if kind not in KINDS:
        return 400, _error("REMINDER_UNKNOWN_KIND", "未知提醒类型: %s（合法：%s）"
                           % (kind, "/".join(KIND_ORDER)))
    if not event_key:
        return 400, _error("MISSING_EVENT_KEY",
                           "缺少 event_key（事件身份；同一标识重放不会重复提醒）")
    source_kind = (payload.get("source_kind") or ("simulated" if payload.get("simulated") else "live")).strip()
    if source_kind not in SOURCES_KIND:
        return 400, _error("REMINDER_BAD_SOURCE", "source_kind 必须是 %s" % "/".join(SOURCES_KIND))
    sub = {
        "question": payload.get("question"),
        "reason": payload.get("reason"),
        "pending_key": payload.get("pending_key"),
    }
    out = _ingest(device_id, kind, event_key, sub, source_kind)
    dec = out["decision"]
    return 200, {
        "ok": True,
        "device_id": device_id, "kind": kind, "event_key": event_key,
        "fired": bool(dec.get("fired")),
        "decision": dec,
        "reminder": out["reminder"],
        "reminder_id": out["reminder_id"],
        "effective": out["effective"],
        "source_kind": source_kind,
        "disclaimer": DISCLAIMER,
    }


def list_reminders(device_id=None, status=None, limit=20):
    conds, args = ["1=1"], []
    if device_id:
        conds.append("device_id=?")
        args.append(device_id)
    if status:
        conds.append("status=?")
        args.append(status)
    try:
        limit = max(1, min(int(limit), 200))
    except (TypeError, ValueError):
        limit = 20
    with _lock:
        conn = _db()
        try:
            rows = conn.execute("SELECT * FROM reminder_reminders WHERE " + " AND ".join(conds) +
                                " ORDER BY created_at_utc DESC, rowid DESC LIMIT ?",
                                args + [limit]).fetchall()
        finally:
            conn.close()
    items = [_row_reminder(r) for r in rows]
    return 200, {"ok": True, "count": len(items), "reminders": items}


def get_reminder(reminder_id):
    with _lock:
        conn = _db()
        try:
            r = conn.execute("SELECT * FROM reminder_reminders WHERE reminder_id=?",
                             (reminder_id,)).fetchone()
        finally:
            conn.close()
    if r is None:
        return 404, _error("REMINDER_NOT_FOUND", "没有这条提醒: %s" % reminder_id)
    return 200, {"ok": True, "reminder": _row_reminder(r)}


def respond_reminder(reminder_id, payload):
    """用户对一条提醒做出反馈（确认/纠正/忽略/稍后/恢复默认）。"""
    payload = payload or {}
    action = (payload.get("action") or "").strip()
    if action not in ACTIONS:
        return 400, _error("REMINDER_BAD_ACTION",
                           "action 只能是 %s（收到 %r）" % ("/".join(ACTIONS), action))
    scope = (payload.get("scope") or "round").strip()
    if scope not in ("round", "default"):
        return 400, _error("REMINDER_BAD_SCOPE", "scope 只能是 round（本轮）/ default（默认）")
    with _lock:
        conn = _db()
        try:
            r = conn.execute("SELECT * FROM reminder_reminders WHERE reminder_id=?",
                             (reminder_id,)).fetchone()
        finally:
            conn.close()
    if r is None:
        return 404, _error("REMINDER_NOT_FOUND", "没有这条提醒: %s" % reminder_id)
    if r["status"] != "pending":
        return 409, _error("REMINDER_ALREADY_ANSWERED",
                           "这条提醒已经处理过（%s），不再重复打扰" % r["status"],
                           reminder=_row_reminder(r))

    device_id, kind = r["device_id"], r["kind"]
    now = _now_dt()
    by = (payload.get("by") or "user")[:120]
    text = payload.get("text")
    status = {"confirm": "acknowledged", "correct": "corrected", "ignore": "ignored",
              "later": "snoozed", "restore_default": "restored"}[action]
    cooldown_until = None
    pref_effect = {}

    if action == "confirm":
        pref_effect = {"changed": False, "note": "确认只是确认这条提醒有效，不改变偏好。"}
    elif action in ("correct", "ignore"):
        reason = "用户纠正：提醒不适用" if action == "correct" else "用户忽略：不再打扰"
        if scope == "default":
            version = _set_default_mode(device_id, kind, "off", by, reason)
            pref_effect = {"changed": True, "kind": kind, "mode": "off",
                           "scope": "default", "config_version": version}
        else:
            _set_round(device_id, kind, "off", None, by, reason)
            pref_effect = {"changed": True, "kind": kind, "mode": "off", "scope": "round"}
        cooldown_until = _iso(now + timedelta(seconds=COOLDOWN_S))
    elif action == "later":
        try:
            snooze_s = int(payload.get("snooze_s") or SNOOZE_S)
        except (TypeError, ValueError):
            snooze_s = SNOOZE_S
        snooze_s = max(1, min(snooze_s, 24 * 3600))
        until = _iso(now + timedelta(seconds=snooze_s))
        _set_round(device_id, kind, "snooze", until, by, "用户选择稍后")
        pref_effect = {"changed": True, "kind": kind, "mode": "snooze", "scope": "round",
                       "snooze_until_utc": until, "snooze_s": snooze_s}
    elif action == "restore_default":
        # 恢复默认 = 清除全部本轮偏好 + 解除冷却（设备级）；scope=default 时还把默认配置重置为全 on
        _clear_round(device_id)
        _clear_cooldown(device_id)
        pref_effect = {"changed": True, "kind": kind, "mode": "on", "scope": scope,
                       "restored": True, "device_wide": True,
                       "note": "已清除本轮全部偏好；默认配置%s。" % ("已重置为全 on" if scope == "default" else "不变")}
        if scope == "default":
            version = _write_config(device_id, _default_config(), "reset",
                                    "用户恢复默认：默认配置重置为全 on", by)
            pref_effect["config_version"] = version

    with _lock:
        conn = _db()
        try:
            conn.execute(
                "UPDATE reminder_reminders SET status=?, answered_at_utc=?, answered_by=?, "
                "feedback_action=?, feedback_text=?, cooldown_until_utc=?, pref_effect_json=?, "
                "version=version+1 WHERE reminder_id=?",
                (status, _iso(now), by, action, text, cooldown_until, _dump(pref_effect), reminder_id))
            conn.execute(
                "INSERT INTO reminder_feedback (feedback_id, reminder_id, device_id, kind, action, scope, text, actor, created_at_utc) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (_new_id("rmfb_"), reminder_id, device_id, kind, action, scope, text, by, _iso(now)))
            conn.commit()
            r2 = conn.execute("SELECT * FROM reminder_reminders WHERE reminder_id=?",
                              (reminder_id,)).fetchone()
        finally:
            conn.close()

    eff, version, cfg, updated, _rp = _effective_modes(device_id)
    note_map = {
        "confirm": "已确认这条提醒有效。",
        "correct": "已记录纠正：%s。" % ("默认关闭该类型" if scope == "default" else "本轮不再提醒该类型"),
        "ignore": "已忽略：%s，冷却 %d 秒。" % ("默认关闭该类型" if scope == "default" else "本轮不再提醒该类型", COOLDOWN_S),
        "later": "已设为稍后，稍后再提醒。",
        "restore_default": "已恢复默认（清除本轮偏好）。",
    }
    return 200, {
        "ok": True,
        "reminder": _row_reminder(r2),
        "feedback": {"action": action, "label": ACTION_LABELS[action], "scope": scope, "text": text},
        "pref_effect": pref_effect,
        "effective": eff[kind],
        "config_version": version,
        "note": note_map[action] + " " + DISCLAIMER,
    }


def list_feedback(device_id=None, limit=30):
    conds, args = ["1=1"], []
    if device_id:
        conds.append("device_id=?")
        args.append(device_id)
    try:
        limit = max(1, min(int(limit), 200))
    except (TypeError, ValueError):
        limit = 30
    with _lock:
        conn = _db()
        try:
            rows = conn.execute("SELECT * FROM reminder_feedback WHERE " + " AND ".join(conds) +
                                " ORDER BY created_at_utc DESC, rowid DESC LIMIT ?",
                                args + [limit]).fetchall()
        finally:
            conn.close()
    return 200, {"ok": True, "count": len(rows), "feedback": [dict(r) for r in rows],
                 "note": "结构化反馈可追溯：谁、在哪个提醒上、选了哪个动作、作用到本轮还是默认。"}


# ===========================================================================
# 前后对照：同一情形重复出现，去重 + 偏好前后各提醒多少次
# ===========================================================================
def compare(device_id, kind, distinct=3, replays=3):
    if not device_id:
        return 400, _error("MISSING_DEVICE", "缺少 device_id")
    if kind not in KINDS:
        return 400, _error("REMINDER_UNKNOWN_KIND", "未知提醒类型: %s（合法：%s）"
                           % (kind, "/".join(KIND_ORDER)))
    try:
        distinct = max(1, min(int(distinct), 50))
        replays = max(1, min(int(replays), 50))
    except (TypeError, ValueError):
        return 400, _error("REMINDER_BAD_PLAN", "distinct / replays 必须是整数")
    now = _now_dt()
    eff, version, cfg, updated, _rp = _effective_modes(device_id, now)
    mode = eff[kind]["mode"]
    occurrences = distinct * replays

    # 修改前（朴素通知）：每发生一次就弹一次，重复事件也弹
    before_fired = occurrences
    before_duplicates = occurrences - distinct   # 同一事件的重复弹出

    # 修改后（本周治理链）：同一事件先去重；再看偏好/冷却
    snoozed = (mode == "snooze")
    if mode == "off" or snoozed:
        after_fired = 0
    else:
        after_fired = distinct            # 每个不同事件最多提醒一次
    after_duplicates = 0                 # 去重保证没有"同一事件的重复提醒"
    after_suppressed = occurrences - after_fired

    return 200, {
        "ok": True, "device_id": device_id, "kind": kind, "mode": mode,
        "plan": {"distinct_events": distinct, "replays_each": replays, "occurrences": occurrences},
        "before": {
            "fired": before_fired,
            "duplicate_reminders": before_duplicates,
            "task_result": "每发生一次就提醒一次：共 %d 次，其中同一事件重复弹出 %d 次（打扰）。"
                           % (before_fired, before_duplicates),
        },
        "after": {
            "fired": after_fired,
            "duplicate_reminders": after_duplicates,
            "suppressed": after_suppressed,
            "task_result": ("去重 + 偏好生效：不同事件共 %d 个，实际提醒 %d 次，抑制 %d 次，重复提醒 0 次。"
                            % (distinct, after_fired, after_suppressed)),
        },
        "duplicate_reminder_reduction": before_duplicates,
        "interaction_delta": before_fired - after_fired,
        "note": "『修改前』是朴素通知（无去重/无偏好）；『修改后』是本周治理链。差异即去重与偏好带来的降噪。",
        "disclaimer": DISCLAIMER,
    }


# ===========================================================================
# 多源扫描：把第 11 周的上下文 pending/conflict 变成受控提醒（多源交互增量）
# ===========================================================================
def scan_context(payload):
    payload = payload or {}
    device_id = (payload.get("device_id") or "").strip()
    if not device_id:
        return 400, _error("MISSING_DEVICE", "缺少 device_id")
    status, resp = context_service.compute_context(device_id)
    if status != 200:
        return status, resp
    ctx = resp.get("context") or {}
    pending = ctx.get("pending") or []
    conflicts = ctx.get("conflicts") or []
    source_kind = (payload.get("source_kind") or "context").strip()
    if source_kind not in SOURCES_KIND:
        source_kind = "context"

    events = []
    seen = set()
    for p in pending:
        k = _CONTEXT_PENDING_MAP.get(p.get("key"))
        if not k or k in seen:
            continue
        seen.add(k)
        events.append({
            "kind": k,
            "event_key": "ctx:%s:%s" % (k, p.get("key")),
            "payload": {"pending_key": p.get("key"), "reason": p.get("reason"),
                        "question": p.get("question")},
        })
    for c in conflicts:
        if c.get("key") == "network_online_location_stale" and "network_location_conflict" not in seen:
            seen.add("network_location_conflict")
            events.append({
                "kind": "network_location_conflict",
                "event_key": "ctx:network_location_conflict:conflict",
                "payload": {"conflict_key": c.get("key"), "description": c.get("description")},
            })

    results = []
    fired = 0
    suppressed = 0
    for ev in events:
        out = _ingest(device_id, ev["kind"], ev["event_key"], ev["payload"], source_kind)
        dec = out["decision"]
        if dec.get("fired"):
            fired += 1
        else:
            suppressed += 1
        results.append({
            "kind": ev["kind"], "event_key": ev["event_key"],
            "fired": bool(dec.get("fired")), "reason": dec.get("reason"),
            "reminder_id": out["reminder_id"],
        })
    sources = sorted({KINDS[k]["source"] for k in seen}) if seen else []
    multi_source = [k for k in seen if KINDS[k]["multi_source"]]
    return 200, {
        "ok": True, "device_id": device_id,
        "context_pending": [p.get("key") for p in pending],
        "context_conflicts": [c.get("key") for c in conflicts],
        "events_generated": len(events),
        "fired": fired, "suppressed": suppressed,
        "results": results,
        "multi_source_increment": {
            "kinds": sorted(seen),
            "sources": sources,
            "multi_source_kinds": multi_source,
            "reminders_fired": fired,
            "note": "多源上下文 → 受控提醒：跨来源冲突也会被同一套偏好/去重治理。",
        },
        "disclaimer": DISCLAIMER,
        "note": "提醒由多源上下文派生；再次扫描同一上下文会因 event_key 相同而被去重（不重复提醒）。",
    }


# ===========================================================================
# 汇总
# ===========================================================================
def summary(device_id=None):
    conds, args = ["1=1"], []
    if device_id:
        conds.append("device_id=?")
        args.append(device_id)
    where = " AND ".join(conds)
    with _lock:
        conn = _db()
        try:
            rem_rows = conn.execute("SELECT * FROM reminder_reminders WHERE " + where,
                                    args).fetchall()
            ev_rows = conn.execute("SELECT * FROM reminder_events WHERE " + where,
                                   args).fetchall()
            fb_rows = conn.execute("SELECT COUNT(*) AS n FROM reminder_feedback WHERE " + where,
                                   args).fetchone()
        finally:
            conn.close()
    by_status, by_kind = {}, {}
    for r in rem_rows:
        by_status[r["status"]] = by_status.get(r["status"], 0) + 1
        by_kind[r["kind"]] = by_kind.get(r["kind"], 0) + 1
    ev_total = len(ev_rows)
    ev_fired = sum(1 for r in ev_rows if r["fired"])
    ev_suppressed = ev_total - ev_fired
    by_reason = {}
    for r in ev_rows:
        if not r["fired"]:
            by_reason[r["reason"]] = by_reason.get(r["reason"], 0) + 1
    pend = [_row_reminder(r) for r in rem_rows if r["status"] == "pending"]
    out = {
        "ok": True, "device_id": device_id,
        "total_reminders": len(rem_rows),
        "by_status": by_status,
        "by_kind": by_kind,
        "events_total": ev_total,
        "events_fired": ev_fired,
        "events_suppressed": ev_suppressed,
        "suppressed_by_reason": by_reason,
        "pending": sorted(pend, key=lambda x: x["created_at_utc"], reverse=True)[:10],
        "feedback_count": int(fb_rows["n"] or 0),
        "interaction_delta": ev_suppressed,
        "cooldown_s": COOLDOWN_S, "snooze_s": SNOOZE_S,
        "disclaimer": DISCLAIMER,
        "note": ("interaction_delta = 因去重/偏好/冷却而**没有发出**的打扰次数；"
                 "它越大，说明「记住了用户选择」带来的降噪越多。"),
    }
    if device_id:
        eff, version, cfg, updated, round_prefs = _effective_modes(device_id)
        out["config_version"] = version
        out["effective"] = eff
        out["round_prefs"] = round_prefs
    return 200, out
