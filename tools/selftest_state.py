# -*- coding: utf-8 -*-
"""第 10-11 周「区分传感器观测与当前状态 + 根据多源证据组织交互上下文」接口自检

独立端口 + 临时库，跑**真实的 server.py**（不是桩），逐条打接口语义与红线，
跑完连库带目录一起删。不碰常驻后端、不需要开发板、不需要任何真实传感源。

覆盖（对应 docs/18 第 10 周、docs/19 第 11 周）：
  A 来源登记与入参校验：未知来源/非法事件/GNSS 无经纬度/时间格式/来源类型
  B 各来源独立状态 + 数据年龄：四类来源各自 success 与 age_ms
  C 失败 / 陈旧 / 未尝试区分：no_fix≠成功、陈旧≠当前、缺源=未尝试
  D 补传按原观测时间解释 + 乱序不覆盖当前 + 回放明确来源
  E 汇总与原始观测保留
  F 上下文三层对照 + 已知事实带证据来源/规则版本 + 按证据回答
  G 陈旧坐标≠当前位置 + 网络在线但位置未更新（冲突）
  H 遮挡≠危险 + 模型推断≠观测
  I 上下文快照/冲突样例/追问回答持久化 + 缺设备 400
  J 规则与红线

用法：
    D:\\ESP\\.venv\\Scripts\\python.exe D:\\ESP\\tools\\selftest_state.py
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

PORT = 8016
TOKEN = "esp32s3eye-demo-token-2026"
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(BASE, "tools"))
sys.path.insert(0, os.path.join(BASE, "backend"))

tmp = tempfile.mkdtemp(prefix="statetest_")
env = dict(os.environ)
env.update({
    "SENSOR_PORT": str(PORT),
    "SENSOR_HOST": "127.0.0.1",
    "SENSOR_DB": os.path.join(tmp, "t.db"),
    "SENSOR_CAM_DIR": os.path.join(tmp, "photos"),
    "SENSOR_SNAPSHOT_DIR": os.path.join(tmp, "snaps"),
    "SENSOR_VISION_INFER_DIR": os.path.join(tmp, "vinfer"),
    "SENSOR_VOICE_DIR": os.path.join(tmp, "voice"),
    # 把有效期调小，让"陈旧"可稳定复现（不依赖真实等待）
    "SENSOR_STATE_GNSS_TTL_S": "60",
    "SENSOR_STATE_MOTION_TTL_S": "6",
    "SENSOR_STATE_NETWORK_TTL_S": "90",
    "SENSOR_STATE_VISION_TTL_S": "120",
    "SENSOR_STATE_BACKFILL_S": "5",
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


def obs(dev, source, event, value=None, ago_s=0.0, kind="live"):
    o = {"device_id": dev, "source": source, "event": event,
         "observed_at": iso(now() - timedelta(seconds=ago_s)),
         "value": value if value is not None else {}, "source_kind": kind}
    return jreq("POST", "/api/v1/sources/observation", o, token=True)


def state(dev):
    s, j = jreq("GET", "/api/v1/sources/state?device_id=" + dev)
    return s, j.get("state") if isinstance(j, dict) else None


def ctx(dev, q=None):
    url = "/api/v1/context?device_id=" + dev
    if q:
        from urllib.parse import quote
        url += "&question=" + quote(q)
    return jreq("GET", url)


for _ in range(90):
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
    print("\n[A] 来源登记与入参校验")
    # =====================================================================
    s, j = jreq("GET", "/api/v1/sources/defs")
    check("A1 来源登记表 200", s == 200 and j.get("ok"), s)
    srcs = [x["source"] for x in j.get("sources", [])]
    check("A2 登记 4 类来源 gnss/motion/network/vision",
          set(srcs) == {"gnss", "motion", "network", "vision"}, srcs)

    s, j = obs("devA", "lidar", "fix")
    check("A3 未知来源 → 400", s == 400 and j.get("error", {}).get("code") == "SOURCE_UNKNOWN", (s, j))
    s, j = obs("devA", "gnss", "sample")
    check("A4 来源不接受该事件 → 400", s == 400, (s, j))
    s, j = obs("devA", "gnss", "fix", {"fix_quality": 1})
    check("A5 ★ GNSS fix 缺经纬度 → 400（无证据不补造位置）",
          s == 400 and j.get("error", {}).get("code") == "GNSS_FIX_NEEDS_LATLON", (s, j))
    s, j = jreq("POST", "/api/v1/sources/observation",
                {"device_id": "devA", "source": "gnss", "event": "fix",
                 "observed_at": "not-a-time", "value": {"lat": 1, "lon": 2}}, token=True)
    check("A6 observed_at 格式非法 → 400", s == 400, (s, j))
    s, j = jreq("POST", "/api/v1/sources/observation",
                {"device_id": "devA", "source": "gnss", "event": "fix",
                 "value": {"lat": 1, "lon": 2}, "source_kind": "guess"}, token=True)
    check("A7 source_kind 越界 → 400", s == 400, (s, j))

    # =====================================================================
    print("\n[B] 各来源独立状态 + 数据年龄")
    # =====================================================================
    dev = "devB"
    check("B0 gnss fix 入库 201", obs(dev, "gnss", "fix",
          {"lat": 31.23, "lon": 121.47, "fix_quality": 1, "satellites": 9})[0] == 201)
    check("B0b motion sample 入库", obs(dev, "motion", "sample", {"magnitude_mps2": 9.81})[0] == 201)
    check("B0c network heartbeat 入库", obs(dev, "network", "heartbeat", {"online": True})[0] == 201)
    check("B0d vision usable 入库", obs(dev, "vision", "usable", {})[0] == 201)
    s, st = state(dev)
    check("B1 状态接口 200", s == 200 and st is not None, s)
    for src in ("gnss", "motion", "network", "vision"):
        one = st["sources"][src]
        check("B2.%s 来源成功且为当前状态" % src,
              one["status"] == "success" and one["is_current"] is True, one["status"])
        check("B3.%s 数据年龄是数值且≥0" % src,
              isinstance(one.get("data_age_ms"), int) and one["data_age_ms"] >= 0, one.get("data_age_ms"))
    check("B4 四个来源各自独立（overall.current_count=4）",
          st["overall"]["current_count"] == 4, st["overall"])

    # =====================================================================
    print("\n[C] 失败 / 陈旧 / 未尝试 区分")
    # =====================================================================
    dev = "devC"
    s, st = state(dev)
    check("C1 从未上报 → 四来源均 not_attempted",
          all(st["sources"][x]["status"] == "not_attempted" for x in st["order"]),
          {x: st["sources"][x]["status"] for x in st["order"]})

    obs(dev, "gnss", "fix", {"lat": 30.0, "lon": 120.0})
    obs(dev, "gnss", "no_fix", {})
    s, st = state(dev)
    g = st["sources"]["gnss"]
    check("C2 ★ no_fix → status=failed（不是成功）", g["status"] == "failed", g["status"])
    check("C3 no_fix 时 is_current=false 且 current_value=null（无当前位置）",
          g["is_current"] is False and g["current_value"] is None, (g["is_current"], g["current_value"]))
    check("C4 ★ 仍保留 last_success（旧的有效解）", g.get("last_success") is not None)
    check("C5 ★ 用户提示明说 no_fix 不等于设备故障",
          "设备故障" in (g.get("user_hint") or "") and "no_fix" in (g.get("user_hint") or ""),
          g.get("user_hint"))

    dev = "devC2"
    obs(dev, "gnss", "fix", {"lat": 29.0, "lon": 119.0}, ago_s=65)
    s, st = state(dev)
    g = st["sources"]["gnss"]
    check("C6 65 秒前的位置 → status=stale（超过 60s 有效期）", g["status"] == "stale", g["status"])
    check("C7 ★ 陈旧位置 is_current=false、current_value=null", g["is_current"] is False and g["current_value"] is None)
    check("C8 ★ 陈旧提示明说'不代表当前位置'", "不代表当前位置" in (g.get("user_hint") or ""), g.get("user_hint"))
    check("C9 陈旧值仍保留在 last_success 里（历史参考）", g.get("last_success") is not None)

    dev = "devC3"
    obs(dev, "motion", "sample", {"magnitude_mps2": 9.8}, ago_s=10)
    s, st = state(dev)
    check("C10 10 秒前的运动数据（>6s）→ stale",
          st["sources"]["motion"]["status"] == "stale", st["sources"]["motion"]["status"])

    dev = "devC4"
    obs(dev, "network", "heartbeat", {"online": True})
    s, st = state(dev)
    check("C11 只上报网络 → 其它来源仍是 not_attempted（不假定已上线）",
          st["sources"]["gnss"]["status"] == "not_attempted"
          and st["sources"]["motion"]["status"] == "not_attempted"
          and st["sources"]["network"]["status"] == "success",
          {x: st["sources"][x]["status"] for x in st["order"]})

    # =====================================================================
    print("\n[D] 补传按原观测时间解释 + 乱序不覆盖当前 + 回放明确来源")
    # =====================================================================
    dev = "devD"
    obs(dev, "gnss", "fix", {"lat": 31.11, "lon": 121.11})
    time.sleep(0.05)
    s, j = obs(dev, "gnss", "fix", {"lat": 20.00, "lon": 100.00}, ago_s=30)
    o = j.get("observation") or {}
    check("D1 ★ 迟到 30 秒的补传被标记 backfilled", o.get("backfilled") is True, o)
    check("D2 ★ 比现有更旧的观测被标记 out_of_order（不覆盖当前）",
          o.get("out_of_order") is True, o)
    check("D3 ★ 补传按原观测时间：age_at_insert≈30s",
          isinstance(o.get("age_at_insert_ms"), int) and 28000 <= o["age_at_insert_ms"] <= 40000,
          o.get("age_at_insert_ms"))
    s, st = state(dev)
    cur = st["sources"]["gnss"]["current_value"] or {}
    check("D4 ★ 当前仍是较新的那条（lat≈31.11，未被旧补传顶掉）",
          abs(float(cur.get("lat", 0)) - 31.11) < 0.01, cur)
    s, j = jreq("GET", "/api/v1/sources/observations?device_id=%s&source=gnss" % dev)
    lst = j.get("observations") or []
    check("D5 原始观测两条都保留", len(lst) == 2, len(lst))
    check("D6 原始观测保留 raw 字段（可复核）", all("raw" in x for x in lst), [list(x.keys()) for x in lst])

    dev = "devD2"
    s, j = jreq("POST", "/api/v1/sources/replay", {
        "device_id": dev, "source_kind": "replay",
        "items": [
            {"source": "gnss", "event": "fix", "observed_at": iso(now()), "value": {"lat": 1, "lon": 2}},
            {"source": "network", "event": "heartbeat", "observed_at": iso(now()), "value": {"online": True}},
        ]})
    check("D7 回放批量入库 201", s == 201 and j.get("count") == 2, (s, j))
    check("D8 ★ 回放明确来源、counts_as_live=false",
          all(o["source_kind"] == "replay" and o["counts_as_live"] is False for o in j["observations"]),
          [(o["source_kind"], o["counts_as_live"]) for o in j["observations"]])

    # =====================================================================
    print("\n[E] 汇总与原始观测保留")
    # =====================================================================
    s, j = jreq("GET", "/api/v1/sources/summary?device_id=devB")
    check("E1 汇总 200 且含 per_source", s == 200 and "per_source" in j, s)
    check("E2 汇总带各来源 ttl_s 与状态",
          all("ttl_s" in v and "status" in v for v in j["per_source"].values()))
    s, j = jreq("GET", "/api/v1/sources/observations?device_id=devB&limit=10")
    check("E3 原始观测列表含 value 与 observed_at",
          bool(j.get("observations")) and "value" in j["observations"][0]
          and "observed_at_utc" in j["observations"][0], j.get("observations", [])[:1])

    # =====================================================================
    print("\n[F] 上下文：三层对照 + 已知事实带证据 + 按证据回答")
    # =====================================================================
    dev = "devF"
    obs(dev, "gnss", "fix", {"lat": 31.230416, "lon": 121.473701, "fix_quality": 1, "satellites": 9})
    obs(dev, "motion", "sample", {"magnitude_mps2": 9.81, "moving": False})
    obs(dev, "network", "heartbeat", {"online": True})
    obs(dev, "vision", "usable", {})
    s, j = ctx(dev)
    check("F1 上下文 200 且带 rules_version", s == 200 and j.get("rules_version") == "ctx_rules_v1", (s, j.get("rules_version")))
    layer = j.get("layers") or {}
    check("F2 三层对照：observations/derived/decisions 都在",
          all(k in layer for k in ("observations", "derived", "decisions")), list(layer.keys()))
    known = (j.get("context") or {}).get("known_facts") or []
    keys = {f["key"] for f in known}
    check("F3 已知事实覆盖 位置/运动/网络/画面", {"location", "moving", "online", "usability"} <= keys, keys)
    ev_ok = all(all(k in (f.get("evidence") or {}) for k in ("source", "rule_id", "rule_version"))
                for f in known)
    check("F4 ★ 每条已知事实都带 证据来源/规则ID/规则版本", ev_ok,
          [f.get("evidence") for f in known][:1])

    s, j = ctx(dev, "现在在哪？")
    rep = j.get("reply") or {}
    check("F5 问位置 → intent=location", rep.get("intent") == "location", rep.get("intent"))
    check("F6 位置当前有效 → 回答含坐标（lat/lon）",
          ("lat=" in rep.get("text", "") and "lon=" in rep.get("text", "")), rep.get("text"))

    s, j = ctx(dev, "现在在移动吗？")
    rep = j.get("reply") or {}
    check("F7 问移动 → intent=moving", rep.get("intent") == "moving", rep.get("intent"))
    check("F8 回答给出 静止/移动 判断", ("静止" in rep.get("text", "") or "移动" in rep.get("text", "")), rep.get("text"))

    s, j = ctx(dev, "在线吗？")
    rep = j.get("reply") or {}
    check("F9 问网络 → intent=network", rep.get("intent") == "network", rep.get("intent"))

    # =====================================================================
    print("\n[G] 陈旧坐标≠当前位置 + 网络在线但位置未更新（冲突）")
    # =====================================================================
    dev = "devG"
    obs(dev, "gnss", "fix", {"lat": 22.0, "lon": 114.0}, ago_s=65)  # 陈旧位置
    obs(dev, "network", "heartbeat", {"online": True})              # 网络在线
    s, st = state(dev)
    check("G1 位置 stale、网络 success",
          st["sources"]["gnss"]["status"] == "stale" and st["sources"]["network"]["status"] == "success",
          (st["sources"]["gnss"]["status"], st["sources"]["network"]["status"]))
    s, j = jreq("POST", "/api/v1/context/build", {"device_id": dev, "question": "现在在哪？"})
    check("G2 构建上下文并落库 201/200", s in (200, 201), s)
    cfl = (j.get("context") or {}).get("conflicts") or []
    check("G3 ★ 识别冲突：网络在线但位置未更新",
          any(c["key"] == "network_online_location_stale" for c in cfl), [c["key"] for c in cfl])
    known = (j.get("context") or {}).get("known_facts") or []
    check("G4 ★ 陈旧坐标不进入已知事实（不包装成当前位置）",
          not any(f["key"] == "location" and f["status"] == "known" for f in known),
          [(f["key"], f["status"]) for f in known])
    rep = j.get("reply") or {}
    check("G5 ★ 回答明说'不代表当前位置'/历史参考，不给当前位置",
          ("不代表当前位置" in rep.get("text", "") or "历史参考" in rep.get("text", "")),
          rep.get("text"))
    pend = (j.get("context") or {}).get("pending") or []
    check("G6 位置进入待确认（要重新定位）", any(p["key"] == "location" for p in pend),
          [p["key"] for p in pend])

    # =====================================================================
    print("\n[H] 遮挡≠危险 + 模型推断≠观测")
    # =====================================================================
    dev = "devH"
    obs(dev, "vision", "occluded", {})
    obs(dev, "network", "heartbeat", {"online": True})
    s, j = ctx(dev, "现在危险吗？")
    known = (j.get("context") or {}).get("known_facts") or []
    vis = next((f for f in known if f["key"] == "usability"), None)
    check("H1 画面可用性作为已知事实（模型推断）",
          vis is not None and (vis.get("evidence") or {}).get("evidence_kind") == "model_inference",
          vis and vis.get("evidence"))
    rep = j.get("reply") or {}
    check("H2 问危险 → intent=danger", rep.get("intent") == "danger", rep.get("intent"))
    text = rep.get("text", "")
    check("H3 ★ 明确'不能判断是否危险'", ("不能" in text or "无法" in text) and "危险" in text, text)
    check("H4 ★ 明说遮挡不等于危险（不等于存在危险）",
          "不等于" in text and "危险" in text, text)
    check("H5 ★ 明说这是模型推断、不是对危险的观测",
          ("模型推断" in text) or ("不是对危险的观测" in text), text)

    # =====================================================================
    print("\n[I] 上下文快照/冲突样例/追问回答持久化 + 缺设备 400")
    # =====================================================================
    s, j = jreq("GET", "/api/v1/context/snapshots?device_id=devG")
    check("I1 上下文快照可查（含已知/待确认/冲突）",
          s == 200 and j.get("count", 0) >= 1 and "conflicts" in j["snapshots"][0], s)
    s, j = jreq("GET", "/api/v1/context/conflicts?device_id=devG")
    check("I2 冲突样例可查", s == 200 and j.get("count", 0) >= 1, s)
    s, j = jreq("POST", "/api/v1/context/answer",
                {"device_id": "devG", "pending_key": "location", "action": "ack", "text": "稍后重定位"})
    check("I3 记录对追问的回答 200", s == 200 and j.get("ok") and j.get("recorded"), (s, j))
    s, j = ctx("")
    check("I4 上下文缺 device_id → 400（不假定某设备）", s == 400, s)
    s, j = jreq("GET", "/api/v1/sources/state")
    check("I5 状态接口缺 device_id → 400", s == 400, s)

    # =====================================================================
    print("\n[J] 规则与红线")
    # =====================================================================
    s, j = jreq("GET", "/api/v1/context/rules")
    check("J1 规则清单 200 且带规则版本", s == 200 and j.get("rules_version") == "ctx_rules_v1", s)
    check("J2 规则里含 遮挡≠危险 的说明",
          any("occluded" in r.get("desc", "") and "危险" in r.get("desc", "") for r in j.get("rules", [])),
          [r.get("desc") for r in j.get("rules", [])])
    # GNSS no_fix 不应写成设备故障：确认没有写设备故障事件（devices 表里该设备不存在或非 sensor_error）
    s, j = jreq("GET", "/api/v1/devices")
    dev_row = next((d for d in j.get("devices", []) if d.get("device_id") == "devC"), None)
    check("J3 ★ GNSS no_fix 未写成设备故障（不出现 sensor_error/设备离线断言）",
          dev_row is None or dev_row.get("last_status") != "sensor_error", dev_row)
    s, j = jreq("GET", "/api/v1/sources/observations?device_id=devC&source=gnss")
    evs = [o["event"] for o in j.get("observations", [])]
    check("J4 no_fix 作为来源级事件如实保留", "no_fix" in evs, evs)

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
