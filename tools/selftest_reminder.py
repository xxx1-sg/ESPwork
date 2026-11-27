# -*- coding: utf-8 -*-
"""第 12 周「让用户纠错影响后续提醒」接口自检

独立端口 + 临时库，跑**真实的 server.py**（不是桩），逐条打接口语义与红线，
跑完连库带目录一起删。不碰常驻后端、不需要开发板。

覆盖（对应 docs/20 第 12 周）：
  A 提醒类型登记与入参校验（未知类型 / 缺设备 / 缺事件标识 / 非法来源）
  B 去重：同一事件（device+kind+event_key）重放不重复提醒
  C 五类反馈之「确认 / 忽略」+ 本轮偏好：关闭后不继续打扰、可查看、可清除（恢复默认）
  D 「稍后」：snooze 期间不提醒，到期后恢复
  E 「纠正」：记录纠正 + 本轮不再提醒该类型 + 结构化反馈可查
  F 「恢复默认」：清除本轮偏好、回到默认后能重新提醒
  G 默认配置版本化 + 回退（rollback）
  H 前后对照：修改前后重复提醒次数 / 任务结果 / 交互增量
  I 多源扫描：第 11 周上下文的 pending/冲突 → 受控提醒（多源交互增量、二次扫描去重）
  J 免责红线：保存反馈 ≠ 在线训练 / 自动学习成功
  K 其它参数校验与状态码

用法：
    D:\\ESP\\.venv\\Scripts\\python.exe D:\\ESP\\tools\\selftest_reminder.py
"""
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

PORT = 8018
TOKEN = "esp32s3eye-demo-token-2026"
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(BASE, "tools"))
sys.path.insert(0, os.path.join(BASE, "backend"))

tmp = tempfile.mkdtemp(prefix="rmtest_")
env = dict(os.environ)
env.update({
    "SENSOR_PORT": str(PORT),
    "SENSOR_HOST": "127.0.0.1",
    "SENSOR_DB": os.path.join(tmp, "t.db"),
    "SENSOR_CAM_DIR": os.path.join(tmp, "photos"),
    "SENSOR_SNAPSHOT_DIR": os.path.join(tmp, "snaps"),
    "SENSOR_VISION_INFER_DIR": os.path.join(tmp, "vinfer"),
    "SENSOR_VOICE_DIR": os.path.join(tmp, "voice"),
    # 冷却保持较大（忽略后靠本轮 off 拦住）；稍后为了等它到期把默认设成 1 秒
    "SENSOR_REMINDER_COOLDOWN_S": "300",
    "SENSOR_REMINDER_SNOOZE_S": "1",
    "PYTHONIOENCODING": "utf-8",
})
LOGFILE = os.path.join(tmp, "server.log")
_logfp = open(LOGFILE, "wb")
proc = subprocess.Popen([sys.executable, os.path.join(BASE, "backend", "server.py")],
                        env=env, stdout=_logfp, stderr=subprocess.STDOUT)

fails = []
checks = [0]


def check(name, cond, detail=""):
    checks[0] += 1
    print(("  OK   " if cond else "  FAIL ") + name + ((" | " + str(detail)) if detail else ""))
    if not cond:
        fails.append(name)


def req(method, path, body=None, token=False, ctype="application/json"):
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=25)
    headers = {"Content-Type": ctype}
    if token:
        headers["X-Device-Token"] = TOKEN
    c.request(method, path, body=body, headers=headers)
    r = c.getresponse()
    data = r.read()
    c.close()
    return r.status, data


def jreq(method, path, obj=None, token=False):
    body = None if obj is None else json.dumps(obj).encode()
    s, d = req(method, path, body, token=token)
    try:
        return s, json.loads(d)
    except ValueError:
        return s, {"_raw": d[:200].decode("utf-8", "ignore")}


def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def now():
    return datetime.now(timezone.utc)


def replay_obs(dev, source, event, value=None, ago_s=0.0):
    o = {"device_id": dev, "source": source, "event": event,
         "observed_at": iso(now() - timedelta(seconds=ago_s)),
         "value": value if value is not None else {}, "source_kind": "replay"}
    return jreq("POST", "/api/v1/sources/observation", o, token=True)


def ingest(dev, kind, key, simulated=True):
    return jreq("POST", "/api/v1/reminder/event",
                {"device_id": dev, "kind": kind, "event_key": key, "simulated": simulated})


def respond(rid, action, **kw):
    p = {"action": action}
    p.update(kw)
    return jreq("POST", "/api/v1/reminder/reminder/%s/respond" % rid, p)


def round_get(dev):
    return jreq("GET", "/api/v1/reminder/round?device_id=" + dev)


def conf_get(dev):
    return jreq("GET", "/api/v1/reminder/config?device_id=" + dev)


def reminders(dev, status=None):
    url = "/api/v1/reminder/reminders?device_id=" + dev
    if status:
        url += "&status=" + status
    return jreq("GET", url)


for _ in range(120):
    try:
        if req("GET", "/healthz")[0] == 200:
            break
    except Exception:
        pass
    time.sleep(0.25)
else:
    print("后端未启动")
    proc.kill()
    _logfp.flush()
    print(open(LOGFILE, "rb").read().decode("utf-8", "ignore")[:3000])
    shutil.rmtree(tmp, True)
    sys.exit(1)

try:
    # =====================================================================
    print("\n[A] 提醒类型登记与入参校验")
    # =====================================================================
    s, j = jreq("GET", "/api/v1/reminder/kinds")
    check("A1 类型登记 200", s == 200 and j.get("ok"), s)
    kinds = [x["kind"] for x in j.get("kinds", [])]
    check("A2 登记 4 类提醒（位置/运动/跨源冲突/画面）",
          set(kinds) == {"location_stale", "motion_stale", "network_location_conflict", "vision_unusable"},
          kinds)
    acts = [a["action"] for a in j.get("actions", [])]
    check("A3 五类有限反馈规则齐全",
          set(acts) == {"confirm", "correct", "ignore", "later", "restore_default"}, acts)
    s, j = ingest("devA", "not_a_kind", "e1")
    check("A4 未知提醒类型 → 400", s == 400 and j.get("error", {}).get("code") == "REMINDER_UNKNOWN_KIND", (s, j))
    s, j = jreq("POST", "/api/v1/reminder/event", {"kind": "location_stale", "event_key": "e1"})
    check("A5 缺 device_id → 400（不替设备凭空造提醒）", s == 400, s)
    s, j = jreq("POST", "/api/v1/reminder/event", {"device_id": "devA", "kind": "location_stale"})
    check("A6 缺 event_key → 400", s == 400 and j.get("error", {}).get("code") == "MISSING_EVENT_KEY", (s, j))
    s, j = jreq("POST", "/api/v1/reminder/event",
                {"device_id": "devA", "kind": "location_stale", "event_key": "e1", "source_kind": "guess"})
    check("A7 source_kind 越界 → 400", s == 400 and j.get("error", {}).get("code") == "REMINDER_BAD_SOURCE", (s, j))

    # =====================================================================
    print("\n[B] 去重：同一事件重放不重复提醒")
    # =====================================================================
    dev = "devB"
    s, j = ingest(dev, "location_stale", "e1")
    check("B1 首次事件 → 触发 reminder pending", s == 200 and j.get("fired") is True
          and (j.get("reminder") or {}).get("status") == "pending", (s, j.get("fired")))
    s, j = ingest(dev, "location_stale", "e1")
    check("B2 ★ 同一事件重放 → 不重复提醒（duplicate_event_replay）",
          j.get("fired") is False and j.get("decision", {}).get("reason") == "duplicate_event_replay", (j.get("fired"), j.get("decision", {}).get("reason")))
    s, j = reminders(dev)
    check("B3 同一事件只产生 1 条提醒", j.get("count") == 1, j.get("count"))
    s, j = ingest(dev, "location_stale", "e2")
    check("B4 不同事件标识 → 可再次提醒", j.get("fired") is True, j.get("fired"))

    # =====================================================================
    print("\n[C] 确认 / 忽略 + 本轮偏好：关闭后不继续打扰，可查看可清除")
    # =====================================================================
    dev = "devC"
    s, j = ingest(dev, "vision_unusable", "c1")
    r1 = j["reminder_id"]
    check("C1 首次画面不可用事件 → pending", j.get("fired") is True and r1, j.get("fired"))
    s, j = respond(r1, "confirm")
    check("C2 确认 → acknowledged（不改变偏好）", s == 200 and j["reminder"]["status"] == "acknowledged", (s, (j.get("reminder") or {}).get("status")))
    check("C3 确认后生效模式仍为 on", (j.get("effective") or {}).get("mode") == "on", j.get("effective"))
    s, j = ingest(dev, "vision_unusable", "c2")
    check("C4 ★ 确认没有关掉提醒：新事件仍会提醒", j.get("fired") is True, j.get("fired"))
    s, j = ingest(dev, "vision_unusable", "c3")
    r3 = j["reminder_id"]
    s, j = respond(r3, "ignore")
    check("C5 忽略 → ignored，本轮 off", s == 200 and j["reminder"]["status"] == "ignored"
          and (j.get("pref_effect") or {}).get("mode") == "off"
          and (j.get("pref_effect") or {}).get("scope") == "round", j.get("pref_effect"))
    s, j = round_get(dev)
    check("C6 本轮偏好可查：该类型 off / 来源 round",
          (j.get("round_prefs") or {}).get("vision_unusable", {}).get("mode") == "off", j.get("round_prefs"))
    s, j = ingest(dev, "vision_unusable", "c4")
    check("C7 ★ 忽略后新事件不继续打扰（pref_off）",
          j.get("fired") is False and j.get("decision", {}).get("reason") == "pref_off", j.get("decision", {}).get("reason"))
    s, j = jreq("POST", "/api/v1/reminder/round/clear", {"device_id": dev})
    check("C8 清除本轮偏好（恢复默认）成功", s == 200 and j.get("removed") >= 1, (s, j.get("removed")))
    s, j = ingest(dev, "vision_unusable", "c5")
    check("C9 ★ 清除本轮偏好后重新提醒", j.get("fired") is True, j.get("fired"))

    # =====================================================================
    print("\n[D] 稍后：snooze 期间不提醒，到期恢复")
    # =====================================================================
    dev = "devD"
    s, j = ingest(dev, "motion_stale", "d1")
    rd = j["reminder_id"]
    s, j = respond(rd, "later", snooze_s=1)
    check("D1 稍后 → snoozed，本轮 snooze", s == 200 and j["reminder"]["status"] == "snoozed"
          and (j.get("pref_effect") or {}).get("mode") == "snooze", j.get("pref_effect"))
    s, j = ingest(dev, "motion_stale", "d2")
    check("D2 ★ snooze 期间不提醒", j.get("fired") is False
          and j.get("decision", {}).get("reason") == "snoozed_until", j.get("decision", {}).get("reason"))
    time.sleep(1.3)
    s, j = ingest(dev, "motion_stale", "d3")
    check("D3 ★ snooze 到期后重新提醒", j.get("fired") is True, j.get("fired"))
    jreq("POST", "/api/v1/reminder/round/clear", {"device_id": dev})

    # =====================================================================
    print("\n[E] 纠正：记录纠正 + 本轮关闭该类型 + 结构化反馈")
    # =====================================================================
    dev = "devE"
    s, j = ingest(dev, "vision_unusable", "ec1")
    re_ = j["reminder_id"]
    s, j = respond(re_, "correct", text="其实没有遮挡，是模型误判")
    check("E1 纠正 → corrected", s == 200 and j["reminder"]["status"] == "corrected", (s, (j.get("reminder") or {}).get("status")))
    check("E2 纠正写入本轮 off（该类型本轮不再提醒）",
          (j.get("pref_effect") or {}).get("mode") == "off", j.get("pref_effect"))
    s, j = ingest(dev, "vision_unusable", "ec2")
    check("E3 ★ 纠正后同类新事件不提醒", j.get("fired") is False, j.get("fired"))
    s, j = jreq("GET", "/api/v1/reminder/feedback?device_id=" + dev)
    fb = j.get("feedback") or []
    check("E4 结构化反馈可查（含 correct 与原文）",
          any(f["action"] == "correct" and "遮挡" in (f.get("text") or "") for f in fb), fb[:1])

    # =====================================================================
    print("\n[F] 恢复默认：清除本轮偏好、回到默认后能重新提醒")
    # =====================================================================
    dev = "devF"
    s, j = ingest(dev, "location_stale", "fl1")
    rl = j["reminder_id"]
    respond(rl, "ignore")                        # 把 location 本轮关掉
    s, j = ingest(dev, "motion_stale", "fm1")    # 另一类型仍可提醒，作为“恢复默认”的落点
    rm = j["reminder_id"]
    check("F0 关掉 location 后 motion 仍可提醒", j.get("fired") is True, j.get("fired"))
    s, j = respond(rm, "restore_default")        # 设备级恢复默认
    check("F1 恢复默认 → 清除本轮全部偏好", s == 200
          and (j.get("pref_effect") or {}).get("restored") is True
          and (j.get("pref_effect") or {}).get("device_wide") is True, j.get("pref_effect"))
    s, j = round_get(dev)
    check("F2 本轮偏好已清空", not (j.get("round_prefs") or {}), j.get("round_prefs"))
    s, j = ingest(dev, "location_stale", "fl2")
    check("F3 ★ 恢复默认后 location 重新提醒", j.get("fired") is True, j.get("fired"))

    # =====================================================================
    print("\n[G] 默认配置版本化 + 回退")
    # =====================================================================
    dev = "devG"
    s, j = conf_get(dev)
    check("G1 初始默认配置 version=0 且全 on",
          j.get("config_version") == 0 and (j.get("config") or {}).get("location_stale") == "on", j.get("config"))
    s, j = jreq("POST", "/api/v1/reminder/config/set", {"device_id": dev, "kind": "location_stale", "mode": "off"})
    check("G2 设置默认关闭 → version=1", s == 200 and j.get("config_version") == 1, j.get("config_version"))
    s, j = ingest(dev, "location_stale", "g1")
    check("G3 ★ 默认关闭后新事件不提醒（pref_off / default）",
          j.get("fired") is False and j.get("decision", {}).get("reason") == "pref_off", j.get("decision"))
    s, j = jreq("POST", "/api/v1/reminder/config/set", {"device_id": dev, "kind": "location_stale", "mode": "on"})
    check("G4 再设回开启 → version=2", j.get("config_version") == 2, j.get("config_version"))
    s, j = jreq("GET", "/api/v1/reminder/config/versions?device_id=" + dev)
    vs = [v["version"] for v in j.get("versions", [])]
    check("G5 版本历史含 v1/v2", 1 in vs and 2 in vs, vs)
    s, j = jreq("POST", "/api/v1/reminder/config/rollback", {"device_id": dev, "version": 1, "reason": "回到关闭"})
    check("G6 回退到 v1 → 新版本 3，配置为 off", s == 200 and j.get("new_version") == 3
          and (j.get("config") or {}).get("location_stale") == "off", (j.get("new_version"), j.get("config")))
    s, j = ingest(dev, "location_stale", "g2")
    check("G7 ★ 回退后按 v1（off）生效，新事件不提醒", j.get("fired") is False, j.get("fired"))
    s, j = jreq("POST", "/api/v1/reminder/config/rollback", {"device_id": dev, "version": 999})
    check("G8 回退到不存在版本 → 404", s == 404, s)

    # =====================================================================
    print("\n[H] 前后对照：重复提醒次数 / 任务结果 / 交互增量")
    # =====================================================================
    dev = "devH"
    s, j = jreq("GET", "/api/v1/reminder/compare?device_id=%s&kind=location_stale&distinct=3&replays=3" % dev)
    check("H1 前后对照 200", s == 200 and j.get("ok"), s)
    check("H2 ★ 修改前：提醒 9 次、其中重复 6 次",
          j["before"]["fired"] == 9 and j["before"]["duplicate_reminders"] == 6, j.get("before"))
    check("H3 ★ 修改后：提醒 3 次、重复 0 次、抑制 6 次",
          j["after"]["fired"] == 3 and j["after"]["duplicate_reminders"] == 0
          and j["after"]["suppressed"] == 6, j.get("after"))
    check("H4 ★ 交互增量（少打扰）=6", j.get("interaction_delta") == 6, j.get("interaction_delta"))
    jreq("POST", "/api/v1/reminder/config/set", {"device_id": dev, "kind": "location_stale", "mode": "off"})
    s, j = jreq("GET", "/api/v1/reminder/compare?device_id=%s&kind=location_stale&distinct=3&replays=3" % dev)
    check("H5 关闭该类型后：修改后提醒 0 次、交互增量 9", j["after"]["fired"] == 0
          and j.get("interaction_delta") == 9, j.get("interaction_delta"))
    s, j = jreq("GET", "/api/v1/reminder/compare?device_id=%s&kind=bad&distinct=3&replays=3" % dev)
    check("H6 前后对照未知类型 → 400", s == 400, s)

    # =====================================================================
    print("\n[I] 多源扫描：上下文 → 受控提醒（多源交互增量、二次扫描去重）")
    # =====================================================================
    dev = "devI"
    replay_obs(dev, "gnss", "fix", {"lat": 22.0, "lon": 114.0, "fix_quality": 1, "satellites": 6}, ago_s=65)
    replay_obs(dev, "network", "heartbeat", {"online": True})
    replay_obs(dev, "vision", "occluded", {})
    s, j = jreq("POST", "/api/v1/reminder/context_scan", {"device_id": dev})
    check("I1 多源扫描 200 且生成多个事件", s == 200 and j.get("events_generated", 0) >= 2,
          (s, j.get("events_generated")))
    kinds_fired = {r["kind"] for r in (j.get("results") or []) if r.get("fired")}
    check("I2 ★ 跨源冲突被识别为提醒（network_location_conflict）",
          "network_location_conflict" in kinds_fired, kinds_fired)
    check("I3 多源交互增量展示来源集合", bool((j.get("multi_source_increment") or {}).get("sources")),
          j.get("multi_source_increment"))
    first_fired = j.get("fired", 0)
    s, j = jreq("POST", "/api/v1/reminder/context_scan", {"device_id": dev})
    check("I4 ★ 再次扫描同一上下文 → 全部去重，不重复提醒",
          j.get("fired") == 0 and j.get("suppressed", 0) >= 1, (j.get("fired"), j.get("suppressed")))
    s, j = jreq("GET", "/api/v1/reminder/summary?device_id=" + dev)
    check("I5 汇总含事件/抑制/交互增量", s == 200 and j.get("events_total", 0) >= 2
          and j.get("interaction_delta", 0) >= 1, (j.get("events_total"), j.get("interaction_delta")))
    s, j = reminders(dev, "pending")
    check("I6 待处理提醒可查", s == 200 and j.get("count", 0) >= 1, j.get("count"))

    # =====================================================================
    print("\n[J] 免责红线：保存反馈 ≠ 在线训练 / 自动学习成功")
    # =====================================================================
    s, j = jreq("GET", "/api/v1/reminder/kinds")
    check("J1 类型登记含免责说明（不等于在线训练）", "在线训练" in (j.get("disclaimer") or ""), j.get("disclaimer"))
    s, j = ingest("devJ", "motion_stale", "j1")
    check("J2 事件响应含免责说明", "在线训练" in (j.get("disclaimer") or ""), j.get("disclaimer"))
    s, j = respond(j["reminder_id"], "confirm")
    check("J3 反馈响应说明是显式规则、非在线训练", "在线训练" in (j.get("note") or ""), j.get("note"))
    s, j = jreq("GET", "/api/v1/reminder/summary?device_id=devJ")
    check("J4 汇总含免责说明", "在线训练" in (j.get("disclaimer") or ""), j.get("disclaimer"))

    # =====================================================================
    print("\n[K] 其它参数校验与状态码")
    # =====================================================================
    s, j = respond("rmd_not_exist", "confirm")
    check("K1 回应不存在的提醒 → 404", s == 404, s)
    s, j = ingest("devK", "motion_stale", "k1")
    rk = j["reminder_id"]
    s, j = respond(rk, "not_an_action")
    check("K2 非法 action → 400", s == 400 and j.get("error", {}).get("code") == "REMINDER_BAD_ACTION", (s, j))
    s, j = respond(rk, "confirm")
    check("K3 首次回应成功", s == 200, s)
    s, j = respond(rk, "confirm")
    check("K4 重复回应已处理提醒 → 409", s == 409, s)
    s, j = jreq("POST", "/api/v1/reminder/config/set", {"device_id": "devK", "kind": "motion_stale", "mode": "maybe"})
    check("K5 配置 mode 越界 → 400", s == 400, s)
    s, j = jreq("POST", "/api/v1/reminder/round/clear", {"device_id": "devK", "kind": "bad"})
    check("K6 清除本轮偏好未知类型 → 400", s == 400, s)
    s, j = jreq("GET", "/api/v1/reminder/round")
    check("K7 查看本轮偏好缺 device_id → 400", s == 400, s)

finally:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except Exception:
        proc.kill()
    log = ""
    try:
        _logfp.flush()
        _logfp.close()
        with open(LOGFILE, "rb") as f:
            log = f.read().decode("utf-8", "ignore")
    except Exception:
        pass
    shutil.rmtree(tmp, True)

tb = [ln for ln in log.splitlines() if "Traceback" in ln or "Error" in ln]
if tb:
    print("\n--- 服务端异常 ---")
    print("\n".join(tb[-12:]))

print("\n=== %s（%d 项断言）===" % ("全部通过" if not fails else
                                 "失败 %d 项: %s" % (len(fails), ", ".join(fails)), checks[0]))
sys.exit(1 if fails else 0)
