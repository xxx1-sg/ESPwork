# -*- coding: utf-8 -*-
"""第 13 周「连接目标端推理与联网服务」接口自检

独立端口 + 临时库，跑**真实的 server.py**，并且**真的起一个目标端运行包**
（backend/edge_infer_service.py），逐条打接口语义与红线，跑完连进程带目录一起清。
不碰常驻后端、不需要开发板。

覆盖（对应 docs/21 第 13 周）：
  A 运行位置清单：五个运行位置、模型读取、目标端运行包在线与性能记录
  B 本地/联网能力表：本地基础 vs 联网增强、断网行为、本地替代、必须本地项
  C 目标端真实推理接入（route=edge_host）：落库 + 运行位置/传输/耗时/证据类型
  D 本地基础反馈 vs 联网语言增强：本地可用；联网未配置时给提示 + 本地替代
  E 当堂验证：切到 offline_simulated 后本地推理与本地反馈仍运行
  F 运行包不可用时如实回退（route=server_inprocess，不计入目标端证据）/ 禁止回退则 503
  G 参数校验与状态码
  H 红线：运行位置不混、分数不改正确率、目标设备验收恒 pending

用法：
    D:\\ESP\\.venv\\Scripts\\python.exe D:\\ESP\\tools\\selftest_runtime.py
"""
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

PORT = 8019
EDGE_PORT = 8021
TOKEN = "esp32s3eye-demo-token-2026"
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(BASE, "tools"))
sys.path.insert(0, os.path.join(BASE, "backend"))

import jpeg_fixture  # noqa: E402

REAL_PHOTO = os.path.join(BASE, "evidence", "photo_newboard_1C704C.jpg")


def real_or_scene_jpeg():
    """优先用一张真实的板载相机照片；没有就用合成图（两者都是真实 JPEG）。"""
    if os.path.isfile(REAL_PHOTO):
        with open(REAL_PHOTO, "rb") as f:
            b = f.read()
        if b[:2] == b"\xff\xd8":
            return b, "real_photo"
    return jpeg_fixture.make_scene_jpeg(), "synthetic_scene"


tmp = tempfile.mkdtemp(prefix="rttest_")
env = dict(os.environ)
env.update({
    "SENSOR_PORT": str(PORT),
    "SENSOR_HOST": "127.0.0.1",
    "SENSOR_DB": os.path.join(tmp, "t.db"),
    "SENSOR_CAM_DIR": os.path.join(tmp, "photos"),
    "SENSOR_SNAPSHOT_DIR": os.path.join(tmp, "snaps"),
    "SENSOR_VISION_INFER_DIR": os.path.join(tmp, "vinfer"),
    "SENSOR_RUNTIME_INFER_DIR": os.path.join(tmp, "rtinfer"),
    "SENSOR_VOICE_DIR": os.path.join(tmp, "voice"),
    "RUNTIME_EDGE_URL": "http://127.0.0.1:%d" % EDGE_PORT,
    "PYTHONIOENCODING": "utf-8",
})
edge_env = dict(os.environ)
edge_env.update({"EDGE_INFER_HOST": "127.0.0.1", "EDGE_INFER_PORT": str(EDGE_PORT),
                 "PYTHONIOENCODING": "utf-8"})

SERVER_LOG = os.path.join(tmp, "server.log")
EDGE_LOG = os.path.join(tmp, "edge.log")
_slog = open(SERVER_LOG, "wb")
_elog = open(EDGE_LOG, "wb")
edge_proc = subprocess.Popen([sys.executable, os.path.join(BASE, "backend", "edge_infer_service.py")],
                             env=edge_env, stdout=_elog, stderr=subprocess.STDOUT)
proc = subprocess.Popen([sys.executable, os.path.join(BASE, "backend", "server.py")],
                        env=env, stdout=_slog, stderr=subprocess.STDOUT)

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


def upload_jpeg(path, jpeg, query=""):
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=30)
    c.request("POST", path + (("?" + query) if query else ""), body=jpeg,
              headers={"Content-Type": "image/jpeg", "Content-Length": str(len(jpeg))})
    r = c.getresponse()
    d = r.read()
    c.close()
    try:
        return r.status, json.loads(d)
    except ValueError:
        return r.status, {"_raw": d[:200].decode("utf-8", "ignore")}


def wait_up(port, path="/healthz", tries=160):
    for _ in range(tries):
        try:
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
            c.request("GET", path)
            r = c.getresponse()
            r.read()
            c.close()
            if r.status in (200, 404):
                return True
        except Exception:
            pass
        time.sleep(0.25)
    return False


JPEG, JPEG_KIND = real_or_scene_jpeg()

try:
    if not wait_up(PORT):
        print("后端未启动")
    if not wait_up(EDGE_PORT, "/health"):
        print("目标端运行包未启动")

    # =====================================================================
    print("\n[A] 运行位置清单（设备 / 边缘主机 / 后端 / 浏览器 / 云）")
    # =====================================================================
    s, j = jreq("GET", "/api/v1/runtime/inventory")
    check("A1 inventory 200", s == 200, s)
    locs = {l["location"] for l in j.get("locations", [])}
    for loc in ("device", "near_end_edge_host", "server", "browser", "cloud"):
        check("A2 含运行位置 %s" % loc, loc in locs, sorted(locs))
    check("A3 五种运行位置齐全", len(locs) >= 5, sorted(locs))
    check("A4 目标端运行包在线", (j.get("edge_service") or {}).get("available") is True,
          j.get("edge_service"))
    models = j.get("models") or []
    check("A5 读取到目标端模型登记", any(m.get("id") == "teacher_baseline_v1" for m in models),
          [m.get("id") for m in models])
    check("A6 模型含 version 与 runtime_location",
          all("version" in m and "runtime_location" in m for m in models) and bool(models), models[:1])
    check("A7 汇总含本地可用/联网增强计数",
          isinstance((j.get("summary") or {}).get("local_available_count"), int)
          and isinstance((j.get("summary") or {}).get("network_enhanced_count"), int),
          j.get("summary"))

    # =====================================================================
    print("\n[B] 本地 / 联网能力表")
    # =====================================================================
    s, j = jreq("GET", "/api/v1/runtime/capability_table")
    check("B1 capability_table 200", s == 200, s)
    rows = j.get("rows") or []
    cats = {r.get("category") for r in rows}
    check("B2 同时含本地基础与联网增强", cats >= {"local_basic", "network_enhanced"}, cats)
    check("B3 每行都有断网行为", all(r.get("offline_behavior") for r in rows), len(rows))
    net = [r for r in rows if r.get("category") == "network_enhanced"]
    check("B4 联网增强都有本地替代与不可用提示",
          all(r.get("local_alternative") and r.get("unavailable_hint") for r in net),
          [(r["capability_id"], r.get("local_alternative"), r.get("unavailable_hint")) for r in net])
    check("B5 声明了「必须本地可用」的交互（按键本地反馈）",
          any(m.get("capability_id") == "device.help_local_feedback"
              for m in (j.get("must_be_local") or [])), j.get("must_be_local"))
    device_rows = [r for r in rows if r.get("location") == "device"]
    check("B6 设备端能力标注为本地且不依赖外网",
          device_rows and all((not r["requires_external_network"]) for r in device_rows),
          [(r["capability_id"], r["requires_external_network"]) for r in device_rows])

    # =====================================================================
    print("\n[C] 目标端真实推理接入（route=edge_host）")
    # =====================================================================
    s, j = upload_jpeg("/api/v1/runtime/target_infer/upload",
                       JPEG, "device_id=esp32s3eye-1C704C&source=selftest")
    check("C1 目标端推理 201", s == 201, (s, j.get("error")))
    integ = j.get("integration") or {}
    check("C2 route=edge_host", integ.get("route") == "edge_host", integ.get("route"))
    check("C3 runtime_location=near_end_edge_host",
          integ.get("runtime_location") == "near_end_edge_host", integ.get("runtime_location"))
    check("C4 evidence_kind=real_model", integ.get("evidence_kind") == "real_model",
          integ.get("evidence_kind"))
    check("C5 计入目标端证据 counts_as_evidence=True", integ.get("counts_as_evidence") is True,
          integ.get("counts_as_evidence"))
    check("C6 有真实耗时 latency_ms", isinstance(integ.get("latency_ms"), int)
          and integ.get("latency_ms") >= 0, integ.get("latency_ms"))
    check("C7 验证域=near_end_edge（近端边缘）",
          (j.get("verification") or {}).get("scope") == "near_end_edge", j.get("verification"))
    check("C8 目标设备验收恒 pending",
          (j.get("verification") or {}).get("target_device_status") == "pending",
          j.get("verification"))
    check("C9 输入指纹存在", bool(integ.get("input_sha256")), integ.get("input_sha256"))
    iid = integ.get("integration_id")
    s, j2 = jreq("GET", "/api/v1/runtime/integrations?device_id=esp32s3eye-1C704C&limit=10")
    check("C10 列表可查到该记录",
          any(x.get("integration_id") == iid for x in (j2.get("integrations") or [])),
          j2.get("count"))
    s, j3 = jreq("GET", "/api/v1/runtime/integration/" + str(iid))
    check("C11 单条可查", s == 200 and (j3.get("integration") or {}).get("integration_id") == iid, s)

    # =====================================================================
    print("\n[D] 本地基础反馈 vs 联网语言增强")
    # =====================================================================
    s, j = jreq("POST", "/api/v1/runtime/local_reply", {"question": "查看上次数据"})
    check("D1 本地基础反馈 200", s == 200, (s, j.get("error")))
    check("D2 本地反馈 enhanced=False 且来自本机",
          j.get("enhanced") is False and j.get("runtime_location") == "server",
          (j.get("enhanced"), j.get("runtime_location")))
    check("D3 本地反馈有回答或如实说明", bool(j.get("answer")) or j.get("claim"), j.get("answer"))
    s, j = jreq("POST", "/api/v1/runtime/enhanced_reply", {"question": "查看上次数据"})
    check("D4 联网增强请求返回 200", s == 200, s)
    check("D5 未配置时明确标记不可用", j.get("available") is False and j.get("enhanced") is False,
          (j.get("available"), j.get("reason")))
    check("D6 给出能力不可用提示 hint", bool(j.get("hint")), j.get("hint"))
    check("D7 同时给出本地基础反馈（本地操作）",
          bool((j.get("local_fallback") or {}).get("answer")) or
          (j.get("local_fallback") or {}).get("claim") is not None, j.get("local_fallback"))

    # =====================================================================
    print("\n[E] 当堂验证：切到 offline_simulated 后本地推理与本地反馈仍运行")
    # =====================================================================
    s, j = jreq("POST", "/api/v1/runtime/connectivity", {"mode": "offline_simulated"})
    check("E1 切换 offline_simulated 200", s == 200 and
          (j.get("connectivity") or {}).get("mode") == "offline_simulated", s)
    # 断外网后：目标端本地推理仍运行（回环，edge_host）
    s, j = upload_jpeg("/api/v1/runtime/target_infer/upload",
                       JPEG, "device_id=esp32s3eye-1C704C&source=selftest_offline")
    check("E2 断外网后目标端推理仍 201", s == 201, (s, j.get("error")))
    check("E3 断外网后仍为 edge_host 本地推理",
          (j.get("integration") or {}).get("route") == "edge_host",
          (j.get("integration") or {}).get("route"))
    check("E4 记录标注 connectivity_mode=offline_simulated",
          (j.get("integration") or {}).get("connectivity_mode") == "offline_simulated",
          (j.get("integration") or {}).get("connectivity_mode"))
    # 断外网后：本地基础反馈仍运行
    s, j = jreq("POST", "/api/v1/runtime/local_reply", {"question": "设备状态怎么样"})
    check("E5 断外网后本地基础反馈仍 200", s == 200, s)
    # 联网增强此时明确因外网断开不可用
    s, j = jreq("POST", "/api/v1/runtime/enhanced_reply", {"question": "查看上次数据"})
    check("E6 断外网后联网增强标记不可用且原因=external_network_off",
          j.get("available") is False and j.get("reason") == "external_network_off",
          (j.get("available"), j.get("reason")))
    check("E7 断外网后仍给出本地替代回答", bool((j.get("local_fallback") or {}).get("answer")) or
          (j.get("local_fallback") or {}).get("claim") is not None, j.get("local_fallback"))
    s, j = jreq("GET", "/api/v1/runtime/summary")
    off = j.get("offline_verification") or {}
    check("E8 汇总记录「断外网本地验证通过」", off.get("verified") is True, off)
    check("E9 目标设备验收仍 pending", (j.get("target_device") or {}).get("status") == "pending",
          j.get("target_device"))

    # =====================================================================
    print("\n[F] 运行包不可用时如实回退 / 禁止回退则 503")
    # =====================================================================
    edge_proc.terminate()
    try:
        edge_proc.wait(timeout=5)
    except Exception:
        edge_proc.kill()
    time.sleep(0.5)
    s, j = upload_jpeg("/api/v1/runtime/target_infer/upload",
                       JPEG, "device_id=esp32s3eye-1C704C&source=selftest_fallback")
    integ = j.get("integration") or {}
    check("F1 运行包不可用时允许回退 → 201", s == 201, (s, j.get("error")))
    check("F2 回退标为 server_inprocess（不冒充目标端）",
          integ.get("route") == "server_inprocess", integ.get("route"))
    check("F3 回退不计入目标端证据", integ.get("counts_as_evidence") is False,
          integ.get("counts_as_evidence"))
    check("F4 回退记录标注 used_fallback", integ.get("used_fallback") is True,
          integ.get("used_fallback"))
    check("F5 回退运行位置=server（不是边缘主机）",
          integ.get("runtime_location") == "server", integ.get("runtime_location"))
    s, j = upload_jpeg("/api/v1/runtime/target_infer/upload",
                       JPEG, "device_id=esp32s3eye-1C704C&allow_fallback=0")
    check("F6 禁止回退且运行包不可用 → 503", s == 503, (s, j.get("error")))
    check("F7 503 错误码=RUNTIME_EDGE_UNAVAILABLE",
          (j.get("error") or {}).get("code") == "RUNTIME_EDGE_UNAVAILABLE",
          (j.get("error") or {}).get("code"))

    s, j = jreq("GET", "/api/v1/runtime/summary")
    ti = j.get("target_inference") or {}
    check("F8 汇总至少一条真实目标端记录（edge_host）",
          ti.get("at_least_one_real_target_record") is True and ti.get("edge_host_records", 0) >= 2,
          ti.get("edge_host_records"))
    check("F9 汇总统计到回退记录", ti.get("server_inprocess_records", 0) >= 1,
          ti.get("server_inprocess_records"))

    # 恢复在线（收尾）
    jreq("POST", "/api/v1/runtime/connectivity", {"mode": "online"})

    # =====================================================================
    print("\n[G] 参数校验与状态码")
    # =====================================================================
    s, j = jreq("POST", "/api/v1/runtime/connectivity", {"mode": "maybe"})
    check("G1 非法 mode → 400", s == 400 and (j.get("error") or {}).get("code") == "RUNTIME_BAD_MODE",
          (s, j.get("error")))
    s, j = upload_jpeg("/api/v1/runtime/target_infer/upload", b"not-a-jpeg", "device_id=x")
    check("G2 非 JPEG → 400", s == 400, s)
    s, j = jreq("POST", "/api/v1/runtime/target_infer", {})
    check("G3 缺 device_id/snapshot_id → 400", s == 400, s)
    s, j = jreq("GET", "/api/v1/runtime/integration/rti_does_not_exist")
    check("G4 不存在的接入记录 → 404", s == 404, s)
    s, j = jreq("GET", "/api/v1/runtime/capabilities")
    check("G5 /capabilities 是 capability_table 的别名", s == 200 and bool(j.get("rows")), s)

    # =====================================================================
    print("\n[H] 红线核对")
    # =====================================================================
    s, j = jreq("GET", "/api/v1/runtime/inventory")
    teacher = [m for m in (j.get("models") or []) if m.get("id") == "teacher_baseline_v1"]
    check("H1 教师基线运行位置写清在模型登记里（不冒充设备端）",
          teacher and "runtime_location" in teacher[0] and
          "设备端" not in (teacher[0]["runtime_location"]), teacher[:1])
    s, j = jreq("GET", "/api/v1/runtime/integrations?device_id=esp32s3eye-1C704C&limit=20")
    scopes = {(x.get("verification_scope"), x.get("target_device_status"))
              for x in (j.get("integrations") or [])}
    check("H2 所有接入记录都不是 target_device 已验证（恒 pending）",
          all(scope != "target_device" for scope, _ in scopes) and
          all(st == "pending" for _, st in scopes), scopes)
    check("H3 没有把分数写成正确率（score_kind=uncalibrated_model_score）",
          all(x.get("score_kind") in ("uncalibrated_model_score", None)
              for x in (j.get("integrations") or [])),
          [x.get("score_kind") for x in (j.get("integrations") or [])][:3])
    s, j = jreq("GET", "/api/v1/runtime/capability_table")
    check("H4 能力表免责声明含「未校准」",
          "未校准" in (j.get("disclaimer") or ""), j.get("disclaimer"))

finally:
    for p in (proc, edge_proc):
        try:
            p.terminate()
        except Exception:
            pass
    for p in (proc, edge_proc):
        try:
            p.wait(timeout=5)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
    log = ""
    try:
        _slog.flush(); _slog.close()
        _elog.flush(); _elog.close()
        with open(SERVER_LOG, "rb") as f:
            log = f.read().decode("utf-8", "ignore")
    except Exception:
        pass
    shutil.rmtree(tmp, True)

tb = [ln for ln in log.splitlines() if "Traceback" in ln or "Error" in ln]
if tb:
    print("\n--- 服务端异常 ---")
    print("\n".join(tb[-12:]))

print("\n=== %s（%d 项断言，图片=%s）===" % (
    "全部通过" if not fails else "失败 %d 项: %s" % (len(fails), ", ".join(fails)),
    checks[0], JPEG_KIND))
sys.exit(1 if fails else 0)
