# -*- coding: utf-8 -*-
"""reminder_probe.py —— 第 12 周：让用户纠错影响后续提醒 端到端探针

分工（与 selftest_reminder.py 互补）
---------------------------------------------------------------------------
  · selftest_reminder.py：临时库 + 临时端口，逐条打**接口语义**（60+ 项）
  · 本文件：打一个**真在跑的后端**，走完整链路，把过程打印成可贴进交付文档的形态

两种跑法
---------------------------------------------------------------------------
  # ① 打你正在用的后端（默认 127.0.0.1:8000）
  python tools/reminder_probe.py

  # ② 完全自包含：自己拉起一个临时后端（不碰常驻服务），跑完即关
  python tools/reminder_probe.py --spawn --log evidence/reminder_probe_sim.log

没有硬件时
---------------------------------------------------------------------------
用**明确来源的回放**（source_kind=replay）构造多源上下文，再让上下文派生提醒：
  · 位置陈旧 + 网络在线 + 画面遮挡 → 多源 pending/冲突 → 受控提醒
  · 同一事件重放 → 去重不重复提醒
  · 忽略后不继续打扰；清除本轮偏好 → 恢复默认
真正触发提醒的“事件”用 source_kind=simulated 明确标注，不冒充真实证据。
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
checks = [0]
fails = []
TOKEN = os.environ.get("SENSOR_TOKEN", "esp32s3eye-demo-token-2026")
ARGS = None
_SPAWN = {"proc": None, "tmp": None, "logfp": None}


def check(name, cond, detail=""):
    checks[0] += 1
    print(("  OK   " if cond else "  FAIL ") + name + ((" | " + str(detail)) if detail else ""))
    if not cond:
        fails.append(name)


def api(method, path, body=None, token=False, ctype="application/json", timeout=30):
    url = ARGS.api.rstrip("/") + path
    headers = {"Content-Type": ctype, "User-Agent": "reminder-probe/1.0"}
    if token:
        headers["X-Device-Token"] = TOKEN
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with OPENER.open(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def japi(method, path, obj=None, token=False):
    body = None if obj is None else json.dumps(obj).encode()
    s, raw = api(method, path, body, token=token)
    try:
        return s, json.loads(raw)
    except ValueError:
        return s, {"_raw": raw[:200].decode("utf-8", "ignore")}


def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def ago(sec):
    return iso(datetime.now(timezone.utc) - timedelta(seconds=sec))


def now_iso():
    return iso(datetime.now(timezone.utc))


def replay(dev, items):
    return japi("POST", "/api/v1/sources/replay",
                {"device_id": dev, "source_kind": "replay", "items": items})


def ingest(dev, kind, key):
    return japi("POST", "/api/v1/reminder/event",
                {"device_id": dev, "kind": kind, "event_key": key, "simulated": True})


def respond(rid, action, **kw):
    p = {"action": action}
    p.update(kw)
    return japi("POST", "/api/v1/reminder/reminder/%s/respond" % rid, p)


def spawn_backend():
    port = int(ARGS.port)
    tmp = tempfile.mkdtemp(prefix="rmprobe_")
    env = dict(os.environ)
    env.update({
        "SENSOR_PORT": str(port), "SENSOR_HOST": "127.0.0.1",
        "SENSOR_DB": os.path.join(tmp, "t.db"),
        "SENSOR_CAM_DIR": os.path.join(tmp, "photos"),
        "SENSOR_SNAPSHOT_DIR": os.path.join(tmp, "snaps"),
        "SENSOR_VISION_INFER_DIR": os.path.join(tmp, "vinfer"),
        "SENSOR_VOICE_DIR": os.path.join(tmp, "voice"),
        "SENSOR_REMINDER_SNOOZE_S": "1",
        "PYTHONIOENCODING": "utf-8",
    })
    logpath = os.path.join(tmp, "server.log")
    logfp = open(logpath, "wb")
    proc = subprocess.Popen([sys.executable, os.path.join(BASE, "backend", "server.py")],
                            env=env, stdout=logfp, stderr=subprocess.STDOUT)
    _SPAWN.update({"proc": proc, "tmp": tmp, "logfp": logfp})
    ARGS.api = "http://127.0.0.1:%d" % port
    for _ in range(120):
        try:
            if api("GET", "/healthz", timeout=2)[0] == 200:
                return True
        except Exception:
            pass
        time.sleep(0.25)
    return False


def shutdown_spawn():
    if _SPAWN["proc"]:
        _SPAWN["proc"].terminate()
        try:
            _SPAWN["proc"].wait(timeout=5)
        except Exception:
            _SPAWN["proc"].kill()
    if _SPAWN["logfp"]:
        try:
            _SPAWN["logfp"].close()
        except Exception:
            pass
    if _SPAWN["tmp"]:
        import shutil
        shutil.rmtree(_SPAWN["tmp"], True)


def main():
    print("=" * 96)
    print("第 12 周 · 让用户纠错影响后续提醒 端到端探针")
    print("后端: %s%s" % (ARGS.api, "（自起临时实例）" if ARGS.spawn else ""))
    print("=" * 96)
    print("★提醒事件用 source_kind=simulated 明确标注；多源上下文用『明确来源的回放』构造，")
    print("  两者都不冒充真实硬件证据。")

    s, j = japi("GET", "/healthz")
    check("S0.1 后端在线", s == 200 and j.get("ok") is True, s)
    s, j = japi("GET", "/api/v1/reminder/kinds")
    check("S0.2 登记 4 类提醒 + 5 个动作", s == 200 and len(j.get("kinds", [])) == 4
          and len(j.get("actions", [])) == 5, (s, len(j.get("kinds", []))))

    # ---- S1 去重：同一事件重放不重复提醒 ----
    dev = "probe-rm-dedup"
    print("\n【S1】同一事件重放不重复提醒")
    s, j = ingest(dev, "location_stale", "evt-1")
    check("S1.1 首次事件触发提醒", s == 200 and j.get("fired") is True, (s, j.get("fired")))
    s, j = ingest(dev, "location_stale", "evt-1")
    check("S1.2 ★ 重放同一事件不重复（duplicate_event_replay）",
          j.get("fired") is False and j.get("decision", {}).get("reason") == "duplicate_event_replay",
          j.get("decision", {}).get("reason"))
    s, j = japi("GET", "/api/v1/reminder/reminders?device_id=" + dev)
    check("S1.3 只产生 1 条提醒", j.get("count") == 1, j.get("count"))

    # ---- S2 忽略 → 不继续打扰 → 清除本轮偏好恢复 ----
    dev = "probe-rm-ignore"
    print("\n【S2】忽略后不继续打扰；清除本轮偏好恢复默认")
    s, j = ingest(dev, "vision_unusable", "v1")
    rid = j["reminder_id"]
    s, j = respond(rid, "ignore")
    check("S2.1 忽略 → ignored + 本轮 off", s == 200 and j["reminder"]["status"] == "ignored"
          and (j.get("pref_effect") or {}).get("mode") == "off", (s, j["reminder"]["status"]))
    s, j = ingest(dev, "vision_unusable", "v2")
    check("S2.2 ★ 关闭后同类新事件不提醒（pref_off）", j.get("fired") is False
          and j.get("decision", {}).get("reason") == "pref_off", j.get("decision", {}).get("reason"))
    s, j = japi("POST", "/api/v1/reminder/round/clear", {"device_id": dev})
    check("S2.3 清除本轮偏好（恢复默认）", s == 200 and j.get("removed") >= 1, (s, j.get("removed")))
    s, j = ingest(dev, "vision_unusable", "v3")
    check("S2.4 ★ 清除后重新提醒", j.get("fired") is True, j.get("fired"))

    # ---- S3 稍后 ----
    dev = "probe-rm-later"
    print("\n【S3】稍后：snooze 期间不提醒，到期恢复")
    s, j = ingest(dev, "motion_stale", "m1")
    rid = j["reminder_id"]
    s, j = respond(rid, "later", snooze_s=1)
    check("S3.1 稍后 → snoozed", s == 200 and j["reminder"]["status"] == "snoozed", s)
    s, j = ingest(dev, "motion_stale", "m2")
    check("S3.2 ★ snooze 期间不提醒", j.get("fired") is False
          and j.get("decision", {}).get("reason") == "snoozed_until", j.get("decision", {}).get("reason"))
    time.sleep(1.3)
    s, j = ingest(dev, "motion_stale", "m3")
    check("S3.3 ★ snooze 到期后恢复提醒", j.get("fired") is True, j.get("fired"))
    japi("POST", "/api/v1/reminder/round/clear", {"device_id": dev})

    # ---- S4 配置版本 + 回退 ----
    dev = "probe-rm-config"
    print("\n【S4】默认配置版本化 + 回退")
    japi("POST", "/api/v1/reminder/config/set", {"device_id": dev, "kind": "location_stale", "mode": "off"})
    s, j = japi("POST", "/api/v1/reminder/config/set", {"device_id": dev, "kind": "location_stale", "mode": "on"})
    check("S4.1 两次设置得到 version=2", j.get("config_version") == 2, j.get("config_version"))
    s, j = japi("POST", "/api/v1/reminder/config/rollback", {"device_id": dev, "version": 1, "reason": "回到关闭"})
    check("S4.2 ★ 回退到 v1 → 新版本、配置 off", s == 200
          and (j.get("config") or {}).get("location_stale") == "off", (s, j.get("new_version")))
    s, j = ingest(dev, "location_stale", "c1")
    check("S4.3 回退后按 off 生效（不提醒）", j.get("fired") is False, j.get("fired"))

    # ---- S5 前后对照 ----
    dev = "probe-rm-compare"
    print("\n【S5】前后对照：重复提醒次数 / 任务结果 / 交互增量")
    s, j = japi("GET", "/api/v1/reminder/compare?device_id=%s&kind=location_stale&distinct=3&replays=3" % dev)
    check("S5.1 修改前 9 次、重复 6 次", j["before"]["fired"] == 9
          and j["before"]["duplicate_reminders"] == 6, j.get("before"))
    check("S5.2 ★ 修改后 3 次、重复 0 次、抑制 6 次", j["after"]["fired"] == 3
          and j["after"]["duplicate_reminders"] == 0 and j["after"]["suppressed"] == 6, j.get("after"))
    check("S5.3 ★ 交互增量 6（少打扰）", j.get("interaction_delta") == 6, j.get("interaction_delta"))

    # ---- S6 多源扫描 ----
    dev = "probe-rm-context"
    print("\n【S6】多源上下文 → 受控提醒（多源交互增量、二次扫描去重）")
    replay(dev, [
        {"source": "gnss", "event": "fix", "observed_at": ago(65),
         "value": {"lat": 22.0, "lon": 114.0, "fix_quality": 1, "satellites": 6}},
        {"source": "network", "event": "heartbeat", "observed_at": now_iso(), "value": {"online": True}},
        {"source": "vision", "event": "occluded", "observed_at": now_iso(), "value": {}},
    ])
    s, j = japi("POST", "/api/v1/reminder/context_scan", {"device_id": dev})
    check("S6.1 扫描生成多个提醒事件", s == 200 and j.get("events_generated", 0) >= 2, j.get("events_generated"))
    kinds = {r["kind"] for r in (j.get("results") or []) if r.get("fired")}
    check("S6.2 ★ 跨源冲突成为提醒（network_location_conflict）",
          "network_location_conflict" in kinds, kinds)
    check("S6.3 多源交互增量展示来源集合", bool((j.get("multi_source_increment") or {}).get("sources")),
          (j.get("multi_source_increment") or {}).get("sources"))
    s, j = japi("POST", "/api/v1/reminder/context_scan", {"device_id": dev})
    check("S6.4 ★ 再次扫描全部去重（不重复提醒）", j.get("fired") == 0
          and j.get("suppressed", 0) >= 1, (j.get("fired"), j.get("suppressed")))

    # ---- S7 汇总 ----
    s, j = japi("GET", "/api/v1/reminder/summary?device_id=" + dev)
    print("\n【S7】汇总")
    check("S7.1 汇总含事件数 / 抑制数 / 交互增量", s == 200 and j.get("events_total", 0) >= 2
          and j.get("interaction_delta", 0) >= 1, (j.get("events_total"), j.get("interaction_delta")))
    check("S7.2 汇总含免责说明（不等于在线训练）", "在线训练" in (j.get("disclaimer") or ""),
          j.get("disclaimer"))

    print("\n" + "=" * 96)
    print("探针%s：%d 项断言" % ("全部通过" if not fails else "有失败（%d 项）" % len(fails), checks[0]))
    if fails:
        print("失败项: " + " | ".join(fails))
    print("=" * 96)
    return 1 if fails else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", default="http://127.0.0.1:8000")
    ap.add_argument("--spawn", action="store_true", help="自起一个临时后端（不碰常驻服务）")
    ap.add_argument("--port", default="8019", help="--spawn 时使用的端口")
    ap.add_argument("--log", default=None)
    ARGS = ap.parse_args()

    if ARGS.log:
        class _Tee(object):
            def __init__(self, *files):
                self.files = files

            def write(self, data):
                for f in self.files:
                    f.write(data)
                    f.flush()

            def flush(self):
                for f in self.files:
                    f.flush()

        _fp = open(ARGS.log, "w", encoding="utf-8")
        sys.stdout = _Tee(sys.__stdout__, _fp)

    rc = 1
    try:
        if ARGS.spawn:
            if not spawn_backend():
                print("临时后端未启动（--spawn 失败）")
                sys.exit(1)
        rc = main()
    finally:
        if ARGS.spawn:
            shutdown_spawn()
    sys.exit(rc)
