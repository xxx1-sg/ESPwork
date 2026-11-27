# -*- coding: utf-8 -*-
"""state_probe.py —— 第 10/11 周：多源状态 + 交互上下文 端到端探针

分工（与 selftest_state.py 互补）
---------------------------------------------------------------------------
  · selftest_state.py：临时库 + 临时端口，逐条打**接口语义**（70+ 项）
  · 本文件：打一个**真在跑的后端**，走完整链路，把过程打印成可贴进交付文档的形态

两种跑法
---------------------------------------------------------------------------
  # ① 打你正在用的后端（默认 127.0.0.1:8000）
  python tools/state_probe.py

  # ② 完全自包含：自己拉起一个临时后端（不碰常驻服务），跑完即关
  python tools/state_probe.py --spawn --log evidence/state_probe_sim.log

没有硬件时
---------------------------------------------------------------------------
用**明确来源的回放**（source_kind=replay，counts_as_live=0）构造时序样例：
  · 旧定位 + 本次 no_fix + 网络在线  → 演示「网络在线但位置未更新」「no_fix≠设备故障」
  · 陈旧坐标                        → 演示「陈旧坐标≠当前位置」
  · 画面遮挡                        → 演示「遮挡≠危险、模型推断≠观测」
★ 回放数据绝不会被记成真实证据；探针会打印一行醒目的【REPLAY】提示。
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
    headers = {"Content-Type": ctype, "User-Agent": "state-probe/1.0"}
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
                {"device_id": dev, "source_kind": "replay", "items": items}, token=False)


def get_state(dev):
    s, j = japi("GET", "/api/v1/sources/state?device_id=" + dev)
    return j.get("state") if isinstance(j, dict) else None


def get_ctx(dev, q=None):
    from urllib.parse import quote
    url = "/api/v1/context?device_id=" + dev
    if q:
        url += "&question=" + quote(q)
    return japi("GET", url)


def spawn_backend():
    port = int(ARGS.port)
    tmp = tempfile.mkdtemp(prefix="stateprobe_")
    env = dict(os.environ)
    env.update({
        "SENSOR_PORT": str(port), "SENSOR_HOST": "127.0.0.1",
        "SENSOR_DB": os.path.join(tmp, "t.db"),
        "SENSOR_CAM_DIR": os.path.join(tmp, "photos"),
        "SENSOR_SNAPSHOT_DIR": os.path.join(tmp, "snaps"),
        "SENSOR_VISION_INFER_DIR": os.path.join(tmp, "vinfer"),
        "SENSOR_VOICE_DIR": os.path.join(tmp, "voice"),
        "PYTHONIOENCODING": "utf-8",
    })
    logpath = os.path.join(tmp, "server.log")
    logfp = open(logpath, "wb")
    proc = subprocess.Popen([sys.executable, os.path.join(BASE, "backend", "server.py")],
                            env=env, stdout=logfp, stderr=subprocess.STDOUT)
    _SPAWN.update({"proc": proc, "tmp": tmp, "logfp": logfp})
    ARGS.api = "http://127.0.0.1:%d" % port
    for _ in range(90):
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
    print("第 10/11 周 · 多源状态 + 交互上下文 端到端探针")
    print("后端: %s%s" % (ARGS.api, "（自起临时实例）" if ARGS.spawn else ""))
    print("=" * 96)
    print("★【REPLAY】以下全部用『明确来源的回放』构造时序（source_kind=replay, counts_as_live=0），")
    print("            用于证明『观测—状态—决策』链路与红线成立，不证明真实硬件已接入。")

    s, j = japi("GET", "/healthz")
    check("S0.1 后端在线", s == 200 and j.get("ok") is True, s)
    s, j = japi("GET", "/api/v1/sources/defs")
    check("S0.2 来源登记表 4 类", s == 200 and len(j.get("sources", [])) == 4, s)

    # ---- S1 各源正常 ----
    dev = "probe-state-normal"
    print("\n【S1】各源正常 → 全部为『当前有效』")
    s, j = replay(dev, [
        {"source": "gnss", "event": "fix", "observed_at": now_iso(),
         "value": {"lat": 31.230416, "lon": 121.473701, "fix_quality": 1, "satellites": 9}},
        {"source": "motion", "event": "sample", "observed_at": now_iso(),
         "value": {"magnitude_mps2": 9.81, "moving": False}},
        {"source": "network", "event": "heartbeat", "observed_at": now_iso(), "value": {"online": True}},
        {"source": "vision", "event": "usable", "observed_at": now_iso(), "value": {}},
    ])
    check("S1.1 回放入库 4 条", s == 201 and j.get("count") == 4, (s, j.get("count")))
    st = get_state(dev)
    check("S1.2 四来源均 success",
          all(st["sources"][x]["status"] == "success" for x in st["order"]),
          {x: st["sources"][x]["status"] for x in st["order"]})
    s, j = get_ctx(dev, "现在在哪？")
    check("S1.3 位置问题给出坐标", "lat=" in (j.get("reply") or {}).get("text", ""),
          (j.get("reply") or {}).get("text"))

    # ---- S2 旧定位 + 本次 no_fix + 网络在线 ----
    dev = "probe-state-nofix"
    print("\n【S2】旧定位 + 本次 no_fix + 网络在线 → no_fix≠故障 / 网络在线但位置未更新")
    replay(dev, [
        {"source": "gnss", "event": "fix", "observed_at": ago(65),
         "value": {"lat": 22.0, "lon": 114.0, "fix_quality": 1, "satellites": 7}},
        {"source": "gnss", "event": "no_fix", "observed_at": now_iso(), "value": {}},
        {"source": "network", "event": "heartbeat", "observed_at": now_iso(), "value": {"online": True}},
        {"source": "motion", "event": "sample", "observed_at": now_iso(),
         "value": {"magnitude_mps2": 13.6, "moving": True}},
    ])
    st = get_state(dev)
    g = st["sources"]["gnss"]
    check("S2.1 gnss 状态=failed（本次无解）", g["status"] == "failed", g["status"])
    check("S2.2 ★ 无当前位置（current_value=null）", g["current_value"] is None, g["current_value"])
    check("S2.3 ★ no_fix 提示不等于设备故障", "设备故障" in (g.get("user_hint") or ""), g.get("user_hint"))
    s, j = jreq_build(dev, "现在在哪？")
    cfl = [c["key"] for c in (j.get("context") or {}).get("conflicts", [])]
    check("S2.4 ★ 识别冲突：网络在线但位置未更新", "network_online_location_stale" in cfl, cfl)
    check("S2.5 位置回答不给当前位置", ("没有位置" in (j.get("reply") or {}).get("text", "")
          or "不代表当前位置" in (j.get("reply") or {}).get("text", "")),
          (j.get("reply") or {}).get("text"))

    # ---- S3 陈旧坐标 ----
    dev = "probe-state-stale"
    print("\n【S3】只有 65 秒前的旧坐标 → 陈旧坐标≠当前位置")
    replay(dev, [{"source": "gnss", "event": "fix", "observed_at": ago(65),
                  "value": {"lat": 30.0, "lon": 120.0}}])
    st = get_state(dev)
    check("S3.1 gnss 状态=stale", st["sources"]["gnss"]["status"] == "stale", st["sources"]["gnss"]["status"])
    s, j = get_ctx(dev, "现在在哪？")
    txt = (j.get("reply") or {}).get("text", "")
    check("S3.2 ★ 回答明说陈旧、不代表当前位置",
          ("不代表当前位置" in txt or "历史参考" in txt), txt)
    known = (j.get("context") or {}).get("known_facts", [])
    check("S3.3 ★ 陈旧坐标不进入已知事实（不包装成当前位置）",
          not any(f["key"] == "location" and f["status"] == "known" for f in known),
          [(f["key"], f["status"]) for f in known])

    # ---- S4 画面遮挡 → 不等于危险 ----
    dev = "probe-state-occluded"
    print("\n【S4】画面遮挡 → 遮挡≠危险、模型推断≠观测")
    replay(dev, [
        {"source": "vision", "event": "occluded", "observed_at": now_iso(), "value": {}},
        {"source": "network", "event": "heartbeat", "observed_at": now_iso(), "value": {"online": True}},
    ])
    s, j = get_ctx(dev, "现在危险吗？")
    txt = (j.get("reply") or {}).get("text", "")
    check("S4.1 危险意图", (j.get("reply") or {}).get("intent") == "danger", (j.get("reply") or {}).get("intent"))
    check("S4.2 ★ 明确不能判断是否危险", ("不能" in txt or "无法" in txt) and "危险" in txt, txt)
    check("S4.3 ★ 明说遮挡不等于存在危险", "不等于" in txt and "危险" in txt, txt)
    check("S4.4 ★ 明说是模型推断、不是观测", ("模型推断" in txt), txt)

    # ---- S5 上下文快照 / 冲突 / 追问回答 ----
    print("\n【S5】上下文落库 / 冲突样例 / 追问回答")
    dev = "probe-state-nofix"
    s, j = jreq_build(dev, "在移动吗？")
    check("S5.1 上下文构建并落库", s in (200, 201) and j.get("ctx_id"), (s, j.get("ctx_id")))
    s, j = japi("GET", "/api/v1/context/snapshots?device_id=" + dev)
    check("S5.2 快照可查", s == 200 and j.get("count", 0) >= 1, s)
    s, j = japi("GET", "/api/v1/context/conflicts?device_id=" + dev)
    check("S5.3 冲突样例可查", s == 200 and j.get("count", 0) >= 1, s)
    s, j = japi("POST", "/api/v1/context/answer",
                {"device_id": dev, "pending_key": "location", "action": "ack", "text": "probe"})
    check("S5.4 追问回答可记录", s == 200 and j.get("ok"), s)

    # ---- S6 缺失来源 ----
    dev = "probe-state-missing"
    print("\n【S6】只有网络、无定位源 → 未尝试≠已上线，不补造位置")
    replay(dev, [{"source": "network", "event": "heartbeat", "observed_at": now_iso(), "value": {"online": True}}])
    st = get_state(dev)
    check("S6.1 定位来源=not_attempted", st["sources"]["gnss"]["status"] == "not_attempted",
          st["sources"]["gnss"]["status"])
    s, j = get_ctx(dev, "现在在哪？")
    check("S6.2 ★ 缺位置源时回答'没有可用定位来源'（不补造）",
          "定位来源" in (j.get("reply") or {}).get("text", "")
          or "无法回答位置" in (j.get("reply") or {}).get("text", ""),
          (j.get("reply") or {}).get("text"))

    print("\n" + "=" * 96)
    print("探针%s：%d 项断言" % ("全部通过" if not fails else "有失败（%d 项）" % len(fails), checks[0]))
    if fails:
        print("失败项: " + " | ".join(fails))
    print("=" * 96)
    return 1 if fails else 0


def jreq_build(dev, q):
    return japi("POST", "/api/v1/context/build", {"device_id": dev, "question": q})


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", default="http://127.0.0.1:8000")
    ap.add_argument("--spawn", action="store_true", help="自起一个临时后端（不碰常驻服务）")
    ap.add_argument("--port", default="8017", help="--spawn 时使用的端口")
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
