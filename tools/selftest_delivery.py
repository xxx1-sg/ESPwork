# -*- coding: utf-8 -*-
"""第 14 周「断网时明确告知，恢复后正确补传」接口自检

独立端口 + 临时库，跑真实 server.py，覆盖三条当堂验证：
  A 在线/待发送/已接收/失败四状态 + 双重状态（本地已保存·远端待接收）
  B 本地缓存不显示为远端已收（received_confirmed 只数 received）
  C 队列满 / 丢弃不静默隐藏（state.anomalies 显式返回）
  D 断网→恢复；补传旧数据 freshness=backfilled，不冒充实时；未标 backfilled 的旧数据判 suspect + 记异常
  E 受控重试（failed/pending_send → pending_send，attempt+1）
  F 参数校验

用法：
    D:\\ESP\\.venv\\Scripts\\python.exe D:\\ESP\\tools\\selftest_delivery.py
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

PORT = 8031
TOKEN = "esp32s3eye-demo-token-2026"
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

tmp = tempfile.mkdtemp(prefix="dltest_")
env = dict(os.environ)
env.update({
    "SENSOR_PORT": str(PORT), "SENSOR_HOST": "127.0.0.1",
    "SENSOR_DB": os.path.join(tmp, "t.db"),
    "SENSOR_CAM_DIR": os.path.join(tmp, "photos"),
    "SENSOR_SNAPSHOT_DIR": os.path.join(tmp, "snaps"),
    "SENSOR_VISION_INFER_DIR": os.path.join(tmp, "vinfer"),
    "SENSOR_RUNTIME_INFER_DIR": os.path.join(tmp, "rtinfer"),
    "SENSOR_VOICE_DIR": os.path.join(tmp, "voice"),
    "RUNTIME_EDGE_URL": "http://127.0.0.1:9",
    "DELIVERY_BACKFILL_MS": "5000",
    "PYTHONIOENCODING": "utf-8",
})
LOGFILE = os.path.join(tmp, "server.log")
_lf = open(LOGFILE, "wb")
proc = subprocess.Popen([sys.executable, os.path.join(BASE, "backend", "server.py")],
                        env=env, stdout=_lf, stderr=subprocess.STDOUT)

fails, checks = [], [0]


def check(name, cond, detail=""):
    checks[0] += 1
    print(("  OK   " if cond else "  FAIL ") + name + ((" | " + str(detail)) if detail else ""))
    if not cond:
        fails.append(name)


def req(method, path, obj=None):
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=20)
    body = None if obj is None else json.dumps(obj).encode()
    c.request(method, path, body=body, headers={"Content-Type": "application/json"})
    r = c.getresponse()
    d = r.read()
    c.close()
    try:
        return r.status, json.loads(d or b"{}")
    except ValueError:
        return r.status, {"_raw": d[:200].decode("utf-8", "ignore")}


def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def now():
    return datetime.now(timezone.utc)


def link(dev, online, depth=0, cap=12, dropped=0):
    return req("POST", "/api/v1/delivery/link",
               {"device_id": dev, "online": online, "queue_depth": depth,
                "queue_capacity": cap, "dropped": dropped, "source": "state_injection"})


def units(dev, lst):
    return req("POST", "/api/v1/delivery/units", {"device_id": dev, "units": lst})


DEV = "esp32s3eye-DLVTST"
try:
    for _ in range(120):
        try:
            if req("GET", "/healthz")[0] == 200:
                break
        except Exception:
            pass
        time.sleep(0.25)

    # A / B ---------------------------------------------------------------
    print("\n[A/B] 四状态 + 双重状态 + 本地缓存不算远端已收")
    s, j = link(DEV, True, depth=2)
    check("A1 链路在线 200", s == 200 and (j.get("state") or {}).get("link", {}).get("online") is True, s)
    n = now()
    lst = [
        {"unit_key": "u1", "status": "local_saved", "observed_at": iso(n)},
        {"unit_key": "u2", "status": "pending_send", "observed_at": iso(n)},
        {"unit_key": "u3", "status": "received", "observed_at": iso(n)},
        {"unit_key": "u4", "status": "failed", "observed_at": iso(n), "last_error": "WIFI_DOWN"},
    ]
    s, j = units(DEV, lst)
    check("A2 上报 4 单元 201", s == 201 and j.get("accepted") == 4, (s, j.get("rejected")))
    st = (j.get("state") or {})
    c = st.get("counts", {})
    check("A3 四状态各 1 条", c.get("local_saved") == 1 and c.get("pending_send") == 1
          and c.get("received") == 1 and c.get("failed") == 1, c)
    check("B1 ★ 只有 received 算远端已收 received_confirmed=1", st.get("received_confirmed") == 1,
          st.get("received_confirmed"))
    check("B2 ★ 本地缓存(3 条)不计入远端已收", st.get("not_received") == 3, st.get("not_received"))
    check("B3 ★ 双重状态文案含「本地已保存」与「远端已接收」",
          "本地已保存" in (st.get("dual_state_text") or "")
          and "远端已接收" in (st.get("dual_state_text") or ""), st.get("dual_state_text"))

    # C -------------------------------------------------------------------
    print("\n[C] 队列满 / 丢弃不静默隐藏")
    s, j = link(DEV, True, depth=12, cap=12, dropped=3)
    st = (j.get("state") or {})
    check("C1 队列满被识别", st.get("queue", {}).get("full") is True, st.get("queue"))
    check("C2 丢弃累计 dropped_total>=3", (st.get("queue", {}).get("dropped_total") or 0) >= 3,
          st.get("queue"))
    kinds = [a.get("kind") for a in (st.get("anomalies") or [])]
    check("C3 ★ 队列满/丢弃生成异常事件（不隐藏）",
          ("queue_full" in kinds and "dropped" in kinds), kinds)
    check("C4 异常计数>0", (st.get("anomaly_count") or 0) >= 2, st.get("anomaly_count"))

    # D -------------------------------------------------------------------
    print("\n[D] 断网→恢复；补传旧数据不冒充实时")
    link(DEV, False)
    s, j = link(DEV, True)
    evs = [e.get("kind") for e in ((req("GET", "/api/v1/delivery/events?device_id=" + DEV)[1] or {}).get("events") or [])]
    check("D1 记录 link_offline 与 link_online", "link_offline" in evs and "link_online" in evs, evs[:6])
    old = iso(now() - timedelta(seconds=60))
    lst2 = [
        {"unit_key": "u5", "status": "received", "observed_at": old, "backfilled": True},
        {"unit_key": "u6", "status": "received", "observed_at": old, "backfilled": False},
    ]
    units(DEV, lst2)
    s, j = req("GET", "/api/v1/delivery/state?device_id=" + DEV)
    fr = (j.get("state") or {}).get("freshness", {})
    check("D2 ★ 补传旧数据 freshness=backfilled（>=1）", fr.get("backfilled_received", 0) >= 1, fr)
    check("D3 ★ 旧数据未标 backfilled → suspect（不冒充实时）", fr.get("suspect_received", 0) >= 1, fr)
    kinds = [a.get("kind") for a in ((j.get("state") or {}).get("anomalies") or [])]
    check("D4 记 old_marked_realtime 异常", "old_marked_realtime" in kinds, kinds)
    check("D5 实时接收只数 realtime 单元", fr.get("realtime_received", 0) == 1, fr)

    # E -------------------------------------------------------------------
    print("\n[E] 受控重试")
    s, j = req("POST", "/api/v1/delivery/retry", {"device_id": DEV, "limit": 10})
    check("E1 重试 200 且有重试数", s == 200 and j.get("retried", 0) >= 1, (s, j.get("retried")))
    s, j = req("GET", "/api/v1/delivery/units?device_id=" + DEV + "&status=pending_send")
    keys = [u.get("unit_key") for u in (j.get("units") or [])]
    check("E2 ★ failed 单元被放回待发送", "u4" in keys, keys)
    u4 = [u for u in (j.get("units") or []) if u.get("unit_key") == "u4"]
    check("E3 重试后 attempt 增加", u4 and u4[0].get("attempt", 0) >= 1, u4[:1])

    # F -------------------------------------------------------------------
    print("\n[F] 参数校验")
    s, j = req("GET", "/api/v1/delivery/state")
    check("F1 缺 device_id → 400", s == 400, s)
    s, j = units(DEV, [{"unit_key": "x", "status": "bogus"}])
    check("F2 非法 status → 拒收", s == 201 and (j.get("rejected") or []), (s, j.get("rejected")))
    s, j = req("POST", "/api/v1/delivery/link", {"device_id": DEV, "queue_depth": "abc"})
    check("F3 非法队列参数 → 400", s == 400, s)
    s, j = req("GET", "/api/v1/delivery/summary?device_id=" + DEV)
    check("F4 汇总含免责说明", "本地缓存不显示为远端已收" in (j.get("disclaimer") or ""), j.get("disclaimer"))

finally:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except Exception:
        proc.kill()
    log = ""
    try:
        _lf.flush(); _lf.close()
        with open(LOGFILE, "rb") as f:
            log = f.read().decode("utf-8", "ignore")
    except Exception:
        pass
    shutil.rmtree(tmp, True)

tb = [ln for ln in log.splitlines() if "Traceback" in ln or "Error" in ln]
if tb:
    print("\n--- 服务端异常 ---")
    print("\n".join(tb[-10:]))
print("\n=== %s（%d 项断言）===" % (
    "全部通过" if not fails else "失败 %d 项: %s" % (len(fails), ", ".join(fails)), checks[0]))
sys.exit(1 if fails else 0)
