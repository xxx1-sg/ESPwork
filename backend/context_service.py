# -*- coding: utf-8 -*-
"""context_service.py —— 第 11 周：根据多源证据组织交互上下文

一句话
-------------------------------------------------------------------------------
系统已经知道「最近报告的位置」和「当前是否移动」（第 10 周的多源状态）。
本周回答：**它应该说什么、还应该问什么？**
把证据组织成三层，用**有限规则 + 有效时间窗**把不同时刻到达的数据关联起来：

    原始观测（observation） → 派生状态（derived state） → 交互决策（decision）
    - 原始观测：某来源某时刻看到的值（可原样复核，带观测时间/接收时间）
    - 派生状态：按固定规则（带规则版本）从观测推出「位置是否当前 / 是否在动 / 是否在线」
    - 交互决策：「已知事实 + 待确认信息」+ 追问；冲突与缺失如实呈现

设计纪律（对应当堂验证）
-------------------------------------------------------------------------------
1. **摄像头遮挡 ≠ 危险**：视觉可用性是**模型推断**，`occluded` 只表示画面看不清，
   绝不派生"危险/人身安全"结论。回答"是否危险"时只承认"无法判断"。
2. **陈旧坐标 ≠ 当前位置**：位置派生严格带有效时间窗；过期即 `stale`，
   `current_value=None`，回答里只说"历史参考，不代表当前位置"。
3. **模型推断 vs 观测明确区分**：每条派生状态都带 `evidence_kind`
   （`observation` / `model_inference`），交互回答里也点明哪句是推断。
4. **不要求端侧同时采样**：各来源独立，用"有效时间窗"关联，不假定同一刻。
5. **冲突/缺失如实记录**：网络在线但位置未更新、运动在动但位置不动等，都进 conflicts；
   无法确认的保持在 pending/unknown，不硬编一个结论。

它 import sensor_state_service（第 10 周）取多源状态，不 import server。
"""

import json
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timezone

import sensor_state_service as ss

__all__ = [
    "bind", "db_init",
    "build_context", "compute_context", "list_snapshots", "list_conflicts",
    "answer_pending", "rules_info",
]

RULES_VERSION = "ctx_rules_v1"

# 各派生规则的有效时间窗（秒）。与来源 TTL 一致，可按需覆盖。
RULE_WINDOWS = {
    "location_current": ("SENSOR_CTX_LOCATION_WINDOW_S", 60),
    "moving": ("SENSOR_CTX_MOVING_WINDOW_S", 6),
    "network_online": ("SENSOR_CTX_NETWORK_WINDOW_S", 90),
    "vision_usability": ("SENSOR_CTX_VISION_WINDOW_S", 120),
}

_lock = threading.Lock()
_CFG = {"db_path": None, "utc_now": None}


def _window_s(key):
    env, default = RULE_WINDOWS[key]
    try:
        return int(os.environ.get(env, str(default)))
    except (TypeError, ValueError):
        return default


# ===========================================================================
# 建表
# ===========================================================================
_DDL = """
CREATE TABLE IF NOT EXISTS context_snapshots (
    ctx_id            TEXT PRIMARY KEY,
    device_id         TEXT NOT NULL,
    question          TEXT,
    intent            TEXT,
    reply_text        TEXT,
    follow_up_question TEXT,
    known_json        TEXT,
    pending_json      TEXT,
    conflicts_json    TEXT,
    unknown_json      TEXT,
    summary_text      TEXT,
    rules_version     TEXT NOT NULL,
    has_conflict      INTEGER NOT NULL DEFAULT 0,
    created_at_utc    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ctx_dev ON context_snapshots(device_id, created_at_utc DESC);

CREATE TABLE IF NOT EXISTS context_answers (
    answer_id      TEXT PRIMARY KEY,
    device_id      TEXT NOT NULL,
    pending_key    TEXT,
    action         TEXT,
    text           TEXT,
    created_at_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cans_dev ON context_answers(device_id, created_at_utc DESC);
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
        raise RuntimeError("context_service 未 bind(db_path=...)")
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


def _new_id(prefix):
    return prefix + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + \
        "-" + uuid.uuid4().hex[:6]


def _dump(obj):
    return json.dumps(obj, ensure_ascii=False) if obj is not None else None


def _error(code, message, retryable=False, **extra):
    e = {"code": code, "message": message, "retryable": bool(retryable)}
    e.update(extra)
    return {"ok": False, "error": e}


def rules_info():
    return 200, {
        "ok": True, "rules_version": RULES_VERSION,
        "rules": [
            {"rule_id": "R10.location_current", "window_s": _window_s("location_current"),
             "desc": "GNSS 最近一次 fix 在有效时间窗内 → 作为当前位置（观测）。"},
            {"rule_id": "R11.location_stale", "window_s": _window_s("location_current"),
             "desc": "最近一次 fix 超出时间窗 → 只作历史参考，不代表当前位置。"},
            {"rule_id": "R12.location_no_fix", "window_s": None,
             "desc": "最近一次尝试为 no_fix → 本次无有效解，不等于设备故障。"},
            {"rule_id": "R20.moving", "window_s": _window_s("moving"),
             "desc": "IMU 最近一次样本在时间窗内 → 派生「是否在移动」（观测）。"},
            {"rule_id": "R30.network_online", "window_s": _window_s("network_online"),
             "desc": "网络最近一次在线事件在时间窗内 → 当前在线（观测）。"},
            {"rule_id": "R40.vision_usability", "window_s": _window_s("vision_usability"),
             "desc": "视觉可用性为模型推断；occluded 不等于危险。"},
            {"rule_id": "R50.cross_source_conflict", "window_s": None,
             "desc": "网络在线但位置未更新 / 运动在动但位置长时间不动 → 冲突，进待确认。"},
        ],
        "note": "规则版本固定；位置融合算法与情感推断不在本周基础任务内。",
    }


# ===========================================================================
# 派生：从第 10 周的多源状态生成「派生状态」
# ===========================================================================
def _ev(source, d, rule_id, extra=None):
    """从某来源状态里取证据引用。"""
    e = {"source": source, "rule_id": rule_id, "rule_version": RULES_VERSION,
         "evidence_kind": d.get("evidence_kind") if d else None}
    if d:
        latest = d.get("latest_attempt") or {}
        ls = d.get("last_success") or {}
        if latest:
            e["obs_id"] = latest.get("obs_id")
            e["observed_at_utc"] = latest.get("observed_at_utc")
            e["received_at_utc"] = latest.get("received_at_utc")
            e["data_age_ms"] = latest.get("age_ms")
            e["ts_basis"] = latest.get("ts_basis")
        elif ls:
            e["obs_id"] = ls.get("obs_id")
            e["observed_at_utc"] = ls.get("observed_at_utc")
            e["received_at_utc"] = ls.get("received_at_utc")
            e["data_age_ms"] = ls.get("age_ms")
    if extra:
        e.update(extra)
    return e


def _moving_from_value(value):
    """从 IMU 取值派生是否在移动；判不了返回 None。"""
    if not isinstance(value, dict):
        return None
    if isinstance(value.get("moving"), bool):
        return value["moving"]
    mag = value.get("magnitude_mps2")
    if mag is None and all(isinstance(value.get(k), (int, float)) for k in ("ax", "ay", "az")):
        ax, ay, az = value["ax"], value["ay"], value["az"]
        mag = (ax * ax + ay * ay + az * az) ** 0.5
    if isinstance(mag, (int, float)):
        # 静止时合矢量≈1g；偏离超过 2 m/s² 视为有明显运动
        return abs(float(mag) - 9.80665) > 2.0
    return None


def derive_state(state):
    """把 compute_state 的结果整理成「派生状态 + 已知事实 + 待确认 + 冲突 + 未知」。"""
    S = state["sources"]
    derived, known, pending, conflicts, unknown = [], [], [], [], []

    # ---------------- 位置（GNSS，观测） ----------------
    g = S["gnss"]
    g_win = _window_s("location_current")
    loc_ok = False
    if g["status"] == "success" and g.get("current_value"):
        loc_ok = True
        v = g["current_value"]
        derived.append({
            "key": "location", "label": "当前位置", "status": "known", "unit": "deg",
            "value": {"lat": v.get("lat"), "lon": v.get("lon"),
                      "fix_quality": v.get("fix_quality"), "satellites": v.get("satellites")},
            "note": "GNSS 最近一次有效解在 %d 秒有效期内（%s）。这是直接观测，不是推断。"
                    % (g_win, ss.fmt_age(g.get("data_age_ms"))),
            "evidence": _ev("gnss", g, "R10.location_current"),
        })
        known.append(derived[-1])
    elif g["status"] == "stale" and g.get("last_success"):
        ls = g["last_success"]
        v = ls.get("value") or {}
        derived.append({
            "key": "location", "label": "位置（陈旧）", "status": "stale", "unit": "deg",
            "value": {"lat": v.get("lat"), "lon": v.get("lon"), "not_current": True},
            "note": ("最近一次有效位置在 %s，已超过 %d 秒有效期：**只能作历史参考，不代表当前位置**。"
                     % (ss.fmt_age(ls.get("age_ms")), g_win)),
            "evidence": _ev("gnss", g, "R11.location_stale"),
        })
        pending.append({
            "key": "location", "severity": "high", "kind": "stale",
            "question": "当前位置已过期（最近有效位置在 %s）。要不要现在重新定位一次？"
                        % ss.fmt_age(ls.get("age_ms")),
            "reason": "stale_position_not_current",
            "evidence": derived[-1]["evidence"],
        })
        unknown.append({"key": "location", "reason": "stale", "label": "当前位置"})
    elif g["status"] == "failed":
        ev = (g.get("latest_attempt") or {}).get("event")
        derived.append({
            "key": "location_attempt", "label": "定位尝试结果",
            "status": "known", "value": {"outcome": "failed", "event": ev or "no_fix"},
            "note": ("最近一次定位尝试为 %s：本次没有有效解。这只表示当时没有位置，"
                     "**不是设备故障**。" % (ev or "no_fix")),
            "evidence": _ev("gnss", g, "R12.location_no_fix"),
        })
        known.append(derived[-1])
        pending.append({
            "key": "location", "severity": "high", "kind": "no_fix",
            "question": "本次未取得有效定位（无有效解，不是设备故障）。要不要现在重新定位一次？",
            "reason": "no_fix_not_fault",
            "evidence": derived[-1]["evidence"],
        })
        unknown.append({"key": "location", "reason": "no_fix", "label": "当前位置"})
    else:
        derived.append({
            "key": "location", "label": "当前位置", "status": "unknown", "value": None,
            "note": "没有任何定位上报：该来源可能未接入或未尝试（不假定已上线）。",
            "evidence": _ev("gnss", g, "R10.location_current"),
        })
        pending.append({
            "key": "location", "severity": "medium", "kind": "missing",
            "question": "没有可用的定位来源（未接入/未上报），无法回答位置。要不要接入或重试定位？",
            "reason": "location_source_missing",
            "evidence": derived[-1]["evidence"],
        })
        unknown.append({"key": "location", "reason": "not_attempted", "label": "当前位置"})

    # ---------------- 运动（IMU，观测） ----------------
    m = S["motion"]
    m_win = _window_s("moving")
    moving_ok = False
    if m["status"] == "success" and m.get("current_value") is not None:
        mv = _moving_from_value(m["current_value"])
        if mv is not None:
            moving_ok = True
            derived.append({
                "key": "moving", "label": "当前是否移动", "status": "known",
                "value": {"moving": mv}, "unit": "bool",
                "note": "根据最近 %s 的加速度样本派生（IMU 观测）。"
                        % ss.fmt_age(m.get("data_age_ms")),
                "evidence": _ev("motion", m, "R20.moving"),
            })
            known.append(derived[-1])
    if not moving_ok:
        reason = ("not_attempted" if m["status"] == "not_attempted"
                  else ("stale" if m["status"] == "stale" else "unavailable"))
        derived.append({
            "key": "moving", "label": "当前是否移动", "status": "unknown", "value": None,
            "note": "无法确认是否移动：运动数据%s。" % (
                "缺失" if reason == "not_attempted" else "已过期或不可用"),
            "evidence": _ev("motion", m, "R20.moving"),
        })
        pending.append({
            "key": "moving", "severity": "low", "kind": "missing",
            "question": "无法确认当前是否移动（运动数据%s）。要不要重新采集一次运动数据？"
                        % ("缺失" if reason == "not_attempted" else "已过期"),
            "reason": "motion_" + reason,
            "evidence": derived[-1]["evidence"],
        })
        unknown.append({"key": "moving", "reason": reason, "label": "当前是否移动"})

    # ---------------- 网络（观测） ----------------
    n = S["network"]
    n_win = _window_s("network_online")
    net_ok = False
    if n["status"] == "success" and n.get("current_value") is not None:
        online = bool((n["current_value"] or {}).get("online", True))
        net_ok = True
        derived.append({
            "key": "online", "label": "网络在线", "status": "known", "value": {"online": online},
            "note": "网络最近一次事件在 %d 秒有效期内（%s）。" % (n_win, ss.fmt_age(n.get("data_age_ms"))),
            "evidence": _ev("network", n, "R30.network_online"),
        })
        known.append(derived[-1])
    elif n["status"] == "failed":
        derived.append({
            "key": "online", "label": "网络在线", "status": "known", "value": {"online": False},
            "note": "最近一次网络事件为离线。",
            "evidence": _ev("network", n, "R30.network_online"),
        })
        known.append(derived[-1])
        net_ok = True
    else:
        derived.append({
            "key": "online", "label": "网络在线", "status": "unknown", "value": None,
            "note": "没有可用的网络事件，无法判断是否在线。",
            "evidence": _ev("network", n, "R30.network_online"),
        })
        unknown.append({"key": "online", "reason": n["status"], "label": "网络在线"})

    # ---------------- 画面可用性（视觉，模型推断） ----------------
    vis = S["vision"]
    vis_win = _window_s("vision_usability")
    vis_usable = None
    if vis["status"] == "success" and vis.get("current_value") is not None:
        usability = (vis["current_value"] or {}).get("usability")
        vis_usable = usability
        note = "视觉可用性 = %s（模型推断，不是直接观测）。" % (usability or "unknown")
        if usability == "occluded":
            note += "画面不可用只表示这张图看不清/被遮挡，**不等于存在危险**。"
        elif usability == "abstained":
            note += "模型未能给出确定结论，更不能用它判断危险。"
        derived.append({
            "key": "usability", "label": "画面可用性（模型推断）", "status": "known",
            "value": {"usability": usability, "evidence_kind": "model_inference"},
            "note": note,
            "evidence": _ev("vision", vis, "R40.vision_usability"),
        })
        known.append(derived[-1])
        if usability in ("occluded", "abstained"):
            pending.append({
                "key": "usability", "severity": "low", "kind": "model_inference",
                "question": "画面%s。要不要重新采集一张画面？（提示：画面不可用不等于危险）"
                            % ("疑似被遮挡" if usability == "occluded" else "看不清"),
                "reason": "vision_" + str(usability),
                "evidence": derived[-1]["evidence"],
            })
    else:
        derived.append({
            "key": "usability", "label": "画面可用性（模型推断）", "status": "unknown", "value": None,
            "note": "没有可用的视觉推理结果。",
            "evidence": _ev("vision", vis, "R40.vision_usability"),
        })
        unknown.append({"key": "usability", "reason": vis["status"], "label": "画面可用性"})

    # ---------------- 跨来源冲突 ----------------
    # ① 网络在线，但位置未更新（陈旧/失败/缺失）
    if (n["status"] == "success" and (g["status"] in ("stale", "failed", "not_attempted"))):
        conflicts.append({
            "key": "network_online_location_stale",
            "description": "网络在线，但位置未更新（%s）。" % {
                "stale": "最近位置已超出有效期",
                "failed": "最近一次定位无有效解",
                "not_attempted": "从未收到定位",
            }.get(g["status"], "无当前位置"),
            "severity": "high",
            "evidence": [_ev("network", n, "R50.cross_source_conflict"),
                         _ev("gnss", g, "R50.cross_source_conflict")],
        })
        pending.append({
            "key": "network_location", "severity": "high", "kind": "conflict",
            "question": "设备网络在线，但位置未更新；可能是定位模块未上报或未取得有效解。要不要检查定位来源 / 重新定位？",
            "reason": "network_online_but_location_stale",
            "evidence": conflicts[-1]["evidence"],
        })
    # ② 运动显示在动，但位置长时间未更新
    moving_fact = next((x for x in derived if x["key"] == "moving" and x["status"] == "known"), None)
    if moving_fact and moving_fact["value"].get("moving") and g["status"] in ("stale", "not_attempted"):
        conflicts.append({
            "key": "moving_but_location_stale",
            "description": "运动显示在移动，但位置长时间未更新（位置%s）。"
                           % ("已过期" if g["status"] == "stale" else "缺失"),
            "severity": "medium",
            "evidence": [moving_fact["evidence"], _ev("gnss", g, "R50.cross_source_conflict")],
        })

    return derived, known, pending, conflicts, unknown


# ===========================================================================
# 交互决策：把「已知事实 + 待确认信息」组织成回答与追问
# ===========================================================================
_DANGER_KW = ("危险", "安全", "出事", "异常", "报警", "有没有事", "危险吗")
_MOVING_KW = ("移动", "运动", "在动", "静止", "动没动", "还在动", "走动")
_LOCATION_KW = ("位置", "在哪", "哪里", "坐标", "定位", "去哪儿")
_NETWORK_KW = ("在线", "联网", "网络", "连着", "离线", "断网", "连不上")


def _intent(question):
    q = (question or "").strip()
    if not q:
        return "summary"
    if any(k in q for k in _DANGER_KW):
        return "danger"
    if any(k in q for k in _MOVING_KW):
        return "moving"
    if any(k in q for k in _LOCATION_KW):
        return "location"
    if any(k in q for k in _NETWORK_KW):
        return "network"
    return "summary"


def _fact(known, key):
    return next((x for x in known if x["key"] == key), None)


def _pending_for(pending, key):
    return next((p for p in pending if p["key"] == key), None)


def _reply(question, state, known, pending, conflicts, derived):
    intent = _intent(question)
    S = state["sources"]
    g, m, n, vis = S["gnss"], S["motion"], S["network"], S["vision"]
    ev = []
    follow = None

    if intent == "danger":
        text = "不能用现有证据判断是否危险。"
        usable = _fact(known, "usability")
        if usable:
            u = usable["value"].get("usability")
            if u == "occluded":
                text += "画面不可用（疑似遮挡）只表示这张图看不清，**不等于存在危险**。"
            elif u == "abstained":
                text += "视觉模型未能给出确定结论，不能据此判断危险。"
            text += "而且画面可用性只是**模型推断**，不是对危险的观测。"
            ev.append(usable["evidence"])
        else:
            text += "当前也没有可用的画面信息。"
        text += "如需确认，请现场查看或重新采集画面。"
        follow = "要不要重新采集一张画面，或请现场人员确认？"
        kind = "unknown"

    elif intent == "moving":
        mv = _fact(known, "moving")
        if mv and mv["value"].get("moving"):
            text = "根据最近的运动数据判断：**在移动**（IMU 观测，%s）。" % ss.fmt_age(m.get("data_age_ms"))
            ev.append(mv["evidence"])
        elif mv:
            text = "根据最近的运动数据判断：**基本静止**（IMU 观测，%s）。" % ss.fmt_age(m.get("data_age_ms"))
            ev.append(mv["evidence"])
        else:
            text = "无法确认当前是否移动：运动数据%s。" % (
                "缺失（IMU 未接入/未上报）" if m["status"] == "not_attempted" else "已过期或不可用")
            ev.append(_ev("motion", m, "R20.moving"))
        kind = "observation" if mv else "unknown"
        pf = _pending_for(pending, "moving")
        follow = pf["question"] if (pf and not mv) else None

    elif intent == "network":
        online = _fact(known, "online")
        if online and online["value"].get("online"):
            text = "网络：**当前在线**（最近 %s 有在线事件，观测）。" % ss.fmt_age(n.get("data_age_ms"))
        elif online:
            text = "网络：最近一次事件为**离线**。"
        else:
            text = "网络：无法确认是否在线（没有可用网络事件）。"
        ev.append((online or _ev("network", n, "R30.network_online"))["evidence"]
                  if isinstance(online, dict) else _ev("network", n, "R30.network_online"))
        # 位置冲突提示
        cf = next((c for c in conflicts if c["key"] == "network_online_location_stale"), None)
        if cf:
            text += " 注意：网络在线，但位置未更新（%s）。" % cf["description"]
        kind = "observation" if online else "unknown"
        pf = _pending_for(pending, "network_location")
        follow = pf["question"] if pf else None

    elif intent == "location":
        loc = _fact(known, "location")
        if loc and loc["status"] == "known":
            v = loc["value"]
            text = ("最近一次有效位置：lat=%.6f, lon=%.6f（观测于 %s，来源 GNSS 观测，在 %d 秒有效期内）。"
                    % (v.get("lat"), v.get("lon"),
                       ss.fmt_age(g.get("data_age_ms")), _window_s("location_current")))
            ev.append(loc["evidence"])
            kind = "observation"
        elif g["status"] == "stale" and _pending_for(pending, "location"):
            ls = g["last_success"] or {}
            text = ("无法给出当前位置：最近一次有效位置在 %s（已超过有效期），"
                    "只是**历史参考，不代表当前位置**。" % ss.fmt_age(ls.get("age_ms")))
            ev.append(_ev("gnss", g, "R11.location_stale"))
            follow = _pending_for(pending, "location")["question"]
            kind = "unknown"
        elif g["status"] == "failed":
            text = ("本次定位尝试没有取得有效解（no_fix）。这只表示当时没有位置，**不是设备故障**；"
                    "当前没有位置。")
            ev.append(_ev("gnss", g, "R12.location_no_fix"))
            follow = _pending_for(pending, "location")["question"] if _pending_for(pending, "location") else None
            kind = "unknown"
        else:
            text = "没有可用的定位来源（未接入或未上报），无法回答位置。"
            ev.append(_ev("gnss", g, "R10.location_current"))
            follow = _pending_for(pending, "location")["question"] if _pending_for(pending, "location") else None
            kind = "unknown"
        cf = next((c for c in conflicts if c["key"] == "network_online_location_stale"), None)
        if cf:
            text += " 另外：%s" % cf["description"]

    else:  # summary
        parts = []
        loc = _fact(known, "location")
        if loc and loc["status"] == "known":
            v = loc["value"]
            parts.append("位置：当前有效（%.5f, %.5f，%s）" % (v["lat"], v["lon"], ss.fmt_age(g.get("data_age_ms"))))
        elif g["status"] == "stale":
            parts.append("位置：陈旧（%s，非当前位置）" % ss.fmt_age((g.get("last_success") or {}).get("age_ms")))
        elif g["status"] == "failed":
            parts.append("位置：本次无有效解（非设备故障）")
        else:
            parts.append("位置：无数据")
        mv = _fact(known, "moving")
        parts.append("运动：%s" % ("在移动" if (mv and mv["value"].get("moving")) else
                                  ("静止" if mv else "未知")))
        online = _fact(known, "online")
        parts.append("网络：%s" % ("在线" if (online and online["value"].get("online")) else
                                  ("离线" if online else "未知")))
        usable = _fact(known, "usability")
        parts.append("画面：%s" % ((usable["value"].get("usability") if usable else "未知") + "（模型推断）"))
        text = "当前多源状态 —— " + "；".join(parts) + "。"
        ev = [x["evidence"] for x in known]
        kind = "derived"
        if pending:
            follow = pending[0]["question"]

    if not follow and pending:
        follow = pending[0]["question"]

    return {
        "intent": intent,
        "text": text,
        "kind": kind,
        "evidence": ev,
        "follow_up_question": follow,
        "pending_count": len(pending),
        "conflict_count": len(conflicts),
    }


def _summary_text(known, pending, conflicts):
    bits = []
    for f in known:
        if f["key"] == "location":
            v = f["value"]
            bits.append("位置 %.5f,%.5f（观测）" % (v.get("lat"), v.get("lon")))
        elif f["key"] == "moving":
            bits.append("运动 %s" % ("在动" if f["value"].get("moving") else "静止"))
        elif f["key"] == "online":
            bits.append("网络 %s" % ("在线" if f["value"].get("online") else "离线"))
        elif f["key"] == "usability":
            bits.append("画面 %s（模型推断）" % f["value"].get("usability"))
        elif f["key"] == "location_attempt":
            bits.append("定位尝试失败(no_fix)")
    s = "已知：" + ("；".join(bits) if bits else "（无确定事实）")
    s += "。待确认 %d 项，冲突 %d 项。" % (len(pending), len(conflicts))
    return s


# ===========================================================================
# 上下文构建
# ===========================================================================
def _layers_observations(device_id):
    status, resp = ss.list_observations(device_id, None, 12)
    if status != 200:
        return []
    return resp.get("observations", [])


def compute_context(device_id, question=None):
    if not device_id:
        return 400, _error("MISSING_DEVICE", "缺少 device_id（上下文必须绑定到一台设备）")
    state = ss.compute_state(device_id)
    if state is None:
        return 404, _error("DEVICE_NOT_FOUND", "没有该设备的状态: %s" % device_id)
    derived, known, pending, conflicts, unknown = derive_state(state)
    reply = _reply(question, state, known, pending, conflicts, derived)
    summary = _summary_text(known, pending, conflicts)
    ctx = {
        "device_id": device_id,
        "as_of_utc": state["as_of_utc"],
        "rules_version": RULES_VERSION,
        "known_facts": known,
        "pending": pending,
        "conflicts": conflicts,
        "unknown": unknown,
        "derived": derived,
        "summary_text": summary,
        "reply": reply,
        "follow_up_question": reply["follow_up_question"],
    }
    layers = {
        "observations": _layers_observations(device_id),
        "derived": derived,
        "decisions": {
            "known_facts": known, "pending": pending, "conflicts": conflicts,
            "reply": reply, "follow_up_question": reply["follow_up_question"],
        },
    }
    return 200, {"ok": True, "context": ctx, "layers": layers,
                 "reply": reply, "follow_up_question": reply["follow_up_question"],
                 "summary_text": summary, "as_of_utc": state["as_of_utc"],
                 "rules_version": RULES_VERSION}


def build_context(device_id, question=None, persist=True):
    status, resp = compute_context(device_id, question)
    if status != 200:
        return status, resp
    if persist:
        ctx = resp["context"]
        rec = {
            "ctx_id": _new_id("ctx_"),
            "device_id": device_id,
            "question": question,
            "intent": ctx["reply"]["intent"],
            "reply_text": ctx["reply"]["text"],
            "follow_up_question": ctx["follow_up_question"],
            "known_json": _dump(ctx["known_facts"]),
            "pending_json": _dump(ctx["pending"]),
            "conflicts_json": _dump(ctx["conflicts"]),
            "unknown_json": _dump(ctx["unknown"]),
            "summary_text": ctx["summary_text"],
            "rules_version": RULES_VERSION,
            "has_conflict": 1 if ctx["conflicts"] else 0,
            "created_at_utc": _now_iso(),
        }
        with _lock:
            conn = _db()
            try:
                conn.execute("INSERT INTO context_snapshots (%s) VALUES (%s)"
                             % (", ".join(rec.keys()), ", ".join("?" for _ in rec)),
                             list(rec.values()))
                conn.commit()
            finally:
                conn.close()
        resp["ctx_id"] = rec["ctx_id"]
    return 200, resp


# ===========================================================================
# 持久化查询
# ===========================================================================
def _snap_row(r):
    d = dict(r)
    d["known_facts"] = json.loads(d.pop("known_json") or "[]")
    d["pending"] = json.loads(d.pop("pending_json") or "[]")
    d["conflicts"] = json.loads(d.pop("conflicts_json") or "[]")
    d["unknown"] = json.loads(d.pop("unknown_json") or "[]")
    d["has_conflict"] = bool(d.get("has_conflict"))
    return d


def list_snapshots(device_id=None, limit=20):
    conds, args = ["1=1"], []
    if device_id:
        conds.append("device_id=?")
        args.append(device_id)
    try:
        limit = max(1, min(int(limit), 200))
    except (TypeError, ValueError):
        limit = 20
    with _lock:
        conn = _db()
        try:
            rows = conn.execute("SELECT * FROM context_snapshots WHERE " + " AND ".join(conds) +
                                " ORDER BY created_at_utc DESC, rowid DESC LIMIT ?",
                                args + [limit]).fetchall()
        finally:
            conn.close()
    return 200, {"ok": True, "count": len(rows), "snapshots": [_snap_row(r) for r in rows]}


def list_conflicts(device_id=None, limit=20):
    conds, args = ["has_conflict=1"], []
    if device_id:
        conds.append("device_id=?")
        args.append(device_id)
    try:
        limit = max(1, min(int(limit), 200))
    except (TypeError, ValueError):
        limit = 20
    with _lock:
        conn = _db()
        try:
            rows = conn.execute("SELECT * FROM context_snapshots WHERE " + " AND ".join(conds) +
                                " ORDER BY created_at_utc DESC, rowid DESC LIMIT ?",
                                args + [limit]).fetchall()
        finally:
            conn.close()
    items = []
    for r in rows:
        d = _snap_row(r)
        items.append({
            "ctx_id": d["ctx_id"], "device_id": d["device_id"],
            "created_at_utc": d["created_at_utc"], "conflicts": d["conflicts"],
            "pending": d["pending"], "summary_text": d["summary_text"],
        })
    return 200, {"ok": True, "count": len(items), "conflict_samples": items,
                 "note": "冲突样例：网络在线但位置未更新 / 运动在动但位置不动等；如实记录，不硬编结论。"}


def answer_pending(payload):
    if not isinstance(payload, dict):
        return 400, _error("BAD_REQUEST", "请求体必须是 JSON 对象")
    device_id = (payload.get("device_id") or "").strip()
    key = (payload.get("pending_key") or "").strip()
    action = (payload.get("action") or "").strip() or "ack"
    text = payload.get("text")
    if not device_id:
        return 400, _error("MISSING_DEVICE", "缺少 device_id")
    if not key:
        return 400, _error("MISSING_PENDING_KEY", "缺少 pending_key（要回答哪一项待确认）")
    rec = {
        "answer_id": _new_id("cans_"),
        "device_id": device_id,
        "pending_key": key,
        "action": action,
        "text": text,
        "created_at_utc": _now_iso(),
    }
    with _lock:
        conn = _db()
        try:
            conn.execute("INSERT INTO context_answers (%s) VALUES (%s)"
                         % (", ".join(rec.keys()), ", ".join("?" for _ in rec)),
                         list(rec.values()))
            conn.commit()
        finally:
            conn.close()
    note = ("已记录你的回答（%s / %s）。系统不会因为一次回答就补造证据；"
            "刷新上下文后，仍以最新观测为准。" % (key, action))
    return 200, {"ok": True, "recorded": rec, "note": note}
