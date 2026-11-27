# -*- coding: utf-8 -*-
"""vision_probe.py —— 第 8/9 周：视觉推理反馈 + 主动询问 端到端探针

分工（与 selftest_vision.py 互补）
---------------------------------------------------------------------------
  · selftest_vision.py：临时库 + 临时端口，逐条打**接口语义**（100+ 项）
  · 本文件：打一个**真在跑的后端**，走完整链路，并把过程打印成可贴进交付文档的形态

两种跑法
---------------------------------------------------------------------------
  # ① 打你正在用的后端（默认 127.0.0.1:8000）
  python tools/vision_probe.py --sim

  # ② 完全自包含：自己拉起一个临时后端（不碰常驻服务），跑完即关
  python tools/vision_probe.py --spawn --sim --log evidence/vision_probe_sim.log

没有硬件时（--sim / 没有真机帧流）
---------------------------------------------------------------------------
起一个**协议级模拟设备**：按设备协议持续上传预览帧（带 sim=1），让"重新采集/同意重拍"
这类需要设备在线的动作能真的走通；推理则用**合成 JPEG 直接上传**（也带 sim=1）。
★ 模拟来源**绝不会被记成真实推理证据**：后端把 simulated=1 / counts_as_evidence=0 落库，
  汇总里也单独计数。探针会打印一行醒目的【SIM】提示。
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(BASE, "tools"))
sys.path.insert(0, os.path.join(BASE, "backend"))
import jpeg_fixture as jf                       # noqa: E402
import vision_model as vm                       # noqa: E402

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
checks = [0]
fails = []


def check(name, cond, detail=""):
    checks[0] += 1
    print(("  OK   " if cond else "  FAIL ") + name + ((" | " + str(detail)) if detail else ""))
    if not cond:
        fails.append(name)


def api(method, path, body=None, token=False, ctype="application/json", timeout=30):
    url = ARGS.api.rstrip("/") + path
    headers = {"Content-Type": ctype, "User-Agent": "vision-probe/1.0"}
    if token:
        headers["X-Device-Token"] = TOKEN
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with OPENER.open(req, timeout=timeout) as r:
            return r.status, r.read(), dict(r.getheaders())
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers or {})


def japi(method, path, obj=None, token=False):
    body = None if obj is None else json.dumps(obj).encode()
    s, raw, _ = api(method, path, body, token=token)
    try:
        return s, json.loads(raw)
    except ValueError:
        return s, {"_raw": raw[:200].decode("utf-8", "ignore")}


def infer(dev, jpeg, task="image_usability", model_id=None, sim=True):
    q = "?device_id=%s&task=%s" % (dev, task)
    if model_id:
        q += "&model_id=" + model_id
    if sim:
        q += "&sim=1"
    s, raw, _ = api("POST", "/api/v1/vision/infer/upload" + q, jpeg, ctype="image/jpeg")
    try:
        return s, json.loads(raw)
    except ValueError:
        return s, {"_raw": raw[:200].decode("utf-8", "ignore")}


# ---------------------------------------------------------------------------
# 协议级模拟设备：只要不断上传预览帧，就能让"重新采集 / 同意重拍"真的走通
# ---------------------------------------------------------------------------
class SimDevice(threading.Thread):
    def __init__(self, device_id, api_base, fps=4.0):
        threading.Thread.__init__(self, daemon=True)
        self.device_id = device_id
        self.api_base = api_base
        self.period = 1.0 / max(0.5, fps)
        self.seq = 0
        self.stop_flag = False
        self.frames = 0
        self.errors = []

    def run(self):
        while not self.stop_flag:
            self.seq += 1
            try:
                s, raw, _ = api("POST", "/api/v1/cam/frame?device_id=%s&seq=%d&w=320&h=240&sim=1"
                                % (self.device_id, self.seq),
                                jf.make_scene_jpeg(320, 240), token=True, ctype="image/jpeg")
                if s == 200:
                    self.frames += 1
            except Exception as e:                          # noqa: BLE001
                self.errors.append(repr(e))
            time.sleep(self.period)


SCENE = jf.make_scene_jpeg()
FLAT = jf.make_flat_jpeg()


def borderline():
    def f(bx, by):
        return 8 if ((bx + by) % 2 == 0) else 32
    return jf.make_jpeg(320, 240, f)


# ---------------------------------------------------------------------------
# 可选：自起临时后端（--spawn）
# ---------------------------------------------------------------------------
_SPAWN = {"proc": None, "tmp": None, "logfp": None}


def spawn_backend():
    port = int(ARGS.port)
    tmp = tempfile.mkdtemp(prefix="visprobe_")
    env = dict(os.environ)
    env.update({
        "SENSOR_PORT": str(port), "SENSOR_HOST": "127.0.0.1",
        "SENSOR_DB": os.path.join(tmp, "t.db"),
        "SENSOR_CAM_DIR": os.path.join(tmp, "photos"),
        "SENSOR_SNAPSHOT_DIR": os.path.join(tmp, "snaps"),
        "SENSOR_VISION_INFER_DIR": os.path.join(tmp, "vinfer"),
        "SENSOR_VISION_ASK_COOLDOWN_S": "4",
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
            s, _, _ = api("GET", "/healthz", timeout=2)
            if s == 200:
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
    print("第 8/9 周 · 视觉推理反馈 + 主动询问 端到端探针")
    print("后端: %s%s" % (ARGS.api, "（自起临时实例）" if ARGS.spawn else ""))
    print("=" * 96)

    s, j = japi("GET", "/healthz")
    check("S0.1 后端在线", s == 200 and j.get("ok") is True, s)
    s, models = japi("GET", "/api/v1/vision/models")
    check("S0.2 视觉模型登记表可用", s == 200 and len(models.get("models", [])) >= 1, s)
    s, summ0 = japi("GET", "/api/v1/vision/summary")
    base_mis = ((summ0.get("comparison") or {}).get("high_score_misjudged") or 0)
    base_static = ((summ0.get("evidence") or {}).get("static_ui_only") or 0)
    base_asks = ((japi("GET", "/api/v1/proactive/summary")[1] or {}).get("total") or 0)

    sim = None
    dev = ARGS.device or ARGS.sim_device
    # 需要设备在线的动作（重新采集 / 同意重拍）靠这个模拟设备把帧流续上
    if ARGS.sim or not ARGS.device:
        print("\n★【SIM】起一个协议模拟设备：%s（持续上传预览帧，sim=1）" % dev)
        print("        模拟来源只证明『协议与状态机』成立，不是这台机器真的拍到的画面。")
        sim = SimDevice(dev, ARGS.api, fps=4.0)
        sim.start()
        for _ in range(50):
            if sim.frames > 0:
                break
            time.sleep(0.2)
        check("S0.3 模拟设备已开始上传预览帧", sim.frames > 0, sim.frames)

    # ---- S1 可用画面推理 ----
    print("\n【S1】可用画面 → 结构化推理结果（标签/分数/拒识/模型版本）")
    s, j = infer(dev, SCENE)
    check("S1.1 推理 201", s == 201, (s, str(j)[:120]))
    inf = j.get("inference") or {}
    s1_id = inf.get("inference_id")
    check("S1.2 判为可用", inf.get("label") == "usable", inf.get("label"))
    check("S1.3 分数是未校准自评分", inf.get("score_kind") == "uncalibrated_model_score",
          inf.get("score_kind"))
    check("S1.4 带模型版本", bool((inf.get("model") or {}).get("version")),
          (inf.get("model") or {}).get("version"))
    check("S1.5 ★ 模拟来源不算真实证据（counts_as_evidence=0）",
          inf.get("counts_as_evidence") is False, inf.get("counts_as_evidence"))
    print("      label=%s score=%s model=%s/%s"
          % (inf.get("label"), inf.get("score"),
             (inf.get("model") or {}).get("id"), (inf.get("model") or {}).get("version")))

    # ---- S2 遮挡 → 不可用 + 主动询问 ----
    print("\n【S2】遮挡画面 → 不可用 + 主动询问『要不要重拍』")
    s, j = infer(dev, FLAT)
    inf2 = j.get("inference") or {}
    ask = j.get("proactive_ask") or {}
    check("S2.1 判为不可用（遮挡）", inf2.get("label") == "occluded", inf2.get("label"))
    check("S2.2 ★ 触发主动询问（pending）", ask.get("status") == "pending", ask.get("status"))
    check("S2.3 问句包含『重拍』", "重拍" in (ask.get("question") or ""), ask.get("question"))

    # ---- S3 边界 → 拒识 ----
    print("\n【S3】边界画面 → 拒识（还不确定）")
    s, j = infer(dev, borderline())
    inf3 = j.get("inference") or {}
    check("S3.1 ★ 拒识 abstained=True", inf3.get("abstained") is True, inf3.get("abstained"))
    check("S3.2 拒识不给硬标签", inf3.get("label") is None, inf3.get("label"))
    check("S3.3 给出拒识原因", bool(inf3.get("abstain_reason")), inf3.get("abstain_reason"))

    # ---- S4 人工纠正 → 高分误判对照 ----
    print("\n【S4】人工纠正 → 进入『高分误判 vs 正常样例』对照")
    s, j = japi("POST", "/api/v1/vision/inference/%s/feedback" % s1_id,
                {"action": "correct", "corrected_label": "occluded", "actor": "probe",
                 "note": "探针：把可用判为错误"})
    check("S4.1 纠正 200", s == 200, (s, str(j)[:100]))
    check("S4.2 判为 misjudged", j.get("judgement") == "misjudged", j.get("judgement"))
    s, summ = japi("GET", "/api/v1/vision/summary")
    comp = summ.get("comparison") or {}
    check("S4.3 ★ 高分误判计数比探针前 +1",
          (comp.get("high_score_misjudged") or 0) >= base_mis + 1,
          (comp.get("high_score_misjudged"), base_mis))

    # ---- S5 重新采集 ----
    print("\n【S5】低分/误判后重新采集")
    s, j = japi("POST", "/api/v1/vision/inference/%s/recapture" % s1_id, {"device_id": dev})
    check("S5.1 重新采集 202（设备有帧流）", s == 202, (s, str(j)[:100]))
    check("S5.2 带回新的采集快照", bool((j.get("recapture_snapshot") or {}).get("snapshot_id")))

    # ---- S6 尊重用户选择 + 冷却 ----
    print("\n【S6】用户拒绝 → 冷却，冷却期内不再打扰")
    s, j = japi("GET", "/api/v1/proactive/asks?status=pending&device_id=" + dev)
    pend = (j.get("asks") or [])
    check("S6.1 存在待处理询问", len(pend) >= 1, len(pend))
    if pend:
        aid = pend[0]["ask_id"]
        s, j = japi("POST", "/api/v1/proactive/ask/%s/respond" % aid,
                    {"action": "decline", "by": "probe"})
        check("S6.2 拒绝 200", s == 200, (s, str(j)[:100]))
        check("S6.3 写入冷却时间", bool(j.get("cooldown_until_utc")), j.get("cooldown_until_utc"))
        s, j = infer(dev, FLAT)
        check("S6.4 ★ 冷却期内不再主动询问", not j.get("proactive_ask"), j.get("proactive_ask"))
        check("S6.5 决策原因=cooldown", "cooldown" in (j.get("ask_decision") or ""),
              j.get("ask_decision"))

    # ---- S7 静态标签不计入真实证据 ----
    print("\n【S7】静态标签只测界面，不计入真实推理证据")
    s, j = infer(dev, SCENE, model_id="static_labels_v1")
    st = j.get("inference") or {}
    check("S7.1 evidence_kind=static_ui_only", st.get("evidence_kind") == "static_ui_only",
          st.get("evidence_kind"))
    check("S7.2 counts_as_evidence=False", st.get("counts_as_evidence") is False)
    s, summ = japi("GET", "/api/v1/vision/summary")
    check("S7.3 汇总里静态标签单独计数 +1",
          ((summ.get("evidence") or {}).get("static_ui_only") or 0) >= base_static + 1,
          ((summ.get("evidence") or {}).get("static_ui_only"), base_static))

    # ---- S8 场景粗分类限制 ----
    print("\n【S8】场景粗分类：只给粗类别，不转位置/人身安全")
    s, j = infer(dev, SCENE, task="scene_coarse")
    sc = j.get("inference") or {}
    check("S8.1 场景推理 201", s == 201, s)
    check("S8.2 标签在粗类别集合内",
          sc.get("label") in vm.labels_for(vm.TASK_SCENE) or sc.get("abstained"),
          sc.get("label"))
    check("S8.3 ★ limits 明说不能判断精确位置或人身安全",
          "位置" in (sc.get("limits") or "") and "安全" in (sc.get("limits") or ""),
          sc.get("limits"))

    if sim:
        sim.stop_flag = True
        print("\n★【SIM】模拟设备共上传 %d 帧（errors=%d）" % (sim.frames, len(sim.errors)))
        print("   本次全部结论来自协议演练：证明『推理—反馈—重新采集—主动询问』链路成立，")
        print("   不证明这台机器的摄像头真的拍到了什么（要接板子、去掉 --sim 再跑一次）。")

    print("\n" + "=" * 96)
    print("探针%s：%d 项断言" % ("全部通过" if not fails else "有失败（%d 项）" % len(fails), checks[0]))
    if fails:
        print("失败项: " + " | ".join(fails))
    print("=" * 96)
    return 1 if fails else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", default="http://127.0.0.1:8000")
    ap.add_argument("--device", default=None, help="指定真机 device_id")
    ap.add_argument("--sim", action="store_true", help="启用协议模拟设备")
    ap.add_argument("--sim-device", default="simvision-lab-01")
    ap.add_argument("--spawn", action="store_true", help="自起一个临时后端（不碰常驻服务）")
    ap.add_argument("--port", default="8016", help="--spawn 时使用的端口")
    ap.add_argument("--log", default=None)
    TOKEN = os.environ.get("SENSOR_TOKEN", "esp32s3eye-demo-token-2026")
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
