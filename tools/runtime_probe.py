# -*- coding: utf-8 -*-
"""第 13 周「连接目标端推理与联网服务」端到端探针

跑一条**真实**的主链，并产出一条可复核的「目标端真实推理接入记录」：
    运行位置清单 → 本地/联网能力表 → 断开外网（模拟）
    → 目标端真实推理接入（近端边缘主机运行包）→ 本地基础反馈
    → 联网增强不可用的提示 + 本地替代 → 汇总（断网本地验证通过 / 目标设备验收待补）

用法：
    # 自起临时后端 + 目标端运行包（推荐，不碰常驻后端/不碰真实库）
    D:\\ESP\\.venv\\Scripts\\python.exe D:\\ESP\\tools\\runtime_probe.py --spawn

    # 连已在跑的后端（需另起 edge_infer_service.py）
    D:\\ESP\\.venv\\Scripts\\python.exe D:\\ESP\\tools\\runtime_probe.py --api http://127.0.0.1:8000
"""
import argparse
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlparse

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOKEN = "esp32s3eye-demo-token-2026"
REAL_PHOTO = os.path.join(BASE, "evidence", "photo_newboard_1C704C.jpg")
RECORD_OUT = os.path.join(BASE, "evidence", "runtime_target_infer_record.json")


def _jpeg():
    if os.path.isfile(REAL_PHOTO):
        with open(REAL_PHOTO, "rb") as f:
            b = f.read()
        if b[:2] == b"\xff\xd8":
            return b, "real_photo"
    sys.path.insert(0, os.path.join(BASE, "tools"))
    import jpeg_fixture
    return jpeg_fixture.make_scene_jpeg(), "synthetic"


class Client:
    def __init__(self, base):
        u = urlparse(base)
        self.host = u.hostname or "127.0.0.1"
        self.port = u.port or 80

    def json(self, method, path, obj=None, raw=None, ctype="application/json"):
        c = http.client.HTTPConnection(self.host, self.port, timeout=30)
        headers = {"Content-Type": ctype}
        body = raw if raw is not None else (None if obj is None else json.dumps(obj).encode())
        c.request(method, path, body=body, headers=headers)
        r = c.getresponse()
        d = r.read()
        c.close()
        try:
            return r.status, json.loads(d or b"{}")
        except ValueError:
            return r.status, {"_raw": d[:200].decode("utf-8", "ignore")}

    def wait(self, tries=160, path="/healthz"):
        for _ in range(tries):
            try:
                c = http.client.HTTPConnection(self.host, self.port, timeout=2)
                c.request("GET", path)
                r = c.getresponse(); r.read(); c.close()
                if r.status in (200, 404):
                    return True
            except Exception:
                pass
            time.sleep(0.25)
        return False


def banner(t):
    print("\n" + "=" * 70)
    print(t)
    print("=" * 70)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--spawn", action="store_true", help="自起临时后端 + 目标端运行包")
    ap.add_argument("--api", default=None, help="已在跑的后端地址")
    ap.add_argument("--record-out", default=RECORD_OUT)
    args = ap.parse_args()

    procs = []
    tmp = None
    api_base = args.api or "http://127.0.0.1:8000"
    try:
        if args.spawn or not args.api:
            tmp = tempfile.mkdtemp(prefix="rtprobe_")
            env = dict(os.environ)
            env.update({
                "SENSOR_PORT": "8023", "SENSOR_HOST": "127.0.0.1",
                "SENSOR_DB": os.path.join(tmp, "t.db"),
                "SENSOR_CAM_DIR": os.path.join(tmp, "photos"),
                "SENSOR_SNAPSHOT_DIR": os.path.join(tmp, "snaps"),
                "SENSOR_VISION_INFER_DIR": os.path.join(tmp, "vinfer"),
                "SENSOR_RUNTIME_INFER_DIR": os.path.join(tmp, "rtinfer"),
                "SENSOR_VOICE_DIR": os.path.join(tmp, "voice"),
                "RUNTIME_EDGE_URL": "http://127.0.0.1:8022",
                "PYTHONIOENCODING": "utf-8",
            })
            eenv = dict(os.environ)
            eenv.update({"EDGE_INFER_HOST": "127.0.0.1", "EDGE_INFER_PORT": "8022",
                         "PYTHONIOENCODING": "utf-8"})
            log = open(os.path.join(tmp, "probe.log"), "wb")
            procs.append(subprocess.Popen([sys.executable, os.path.join(BASE, "backend", "edge_infer_service.py")],
                                          env=eenv, stdout=log, stderr=subprocess.STDOUT))
            procs.append(subprocess.Popen([sys.executable, os.path.join(BASE, "backend", "server.py")],
                                          env=env, stdout=log, stderr=subprocess.STDOUT))
            api_base = "http://127.0.0.1:8023"

        cli = Client(api_base)
        if not cli.wait():
            print("后端未就绪: %s" % api_base)
            return 2

        jpeg, jkind = _jpeg()
        problems = []

        banner("① 运行位置清单（读取目标端模型 / 运行接口 / 性能）")
        s, inv = cli.json("GET", "/api/v1/runtime/inventory")
        locs = inv.get("locations") or []
        print("  运行位置 %d 个：%s" % (len(locs), [l["location"] for l in locs]))
        edge = inv.get("edge_service") or {}
        print("  目标端运行包：available=%s url=%s" % (edge.get("available"), edge.get("url")))
        perf = edge.get("perf") or {}
        print("  性能记录：%s" % {k: perf.get(k) for k in ("count", "avg_ms", "max_ms")})
        print("  模型登记：%s" % [(m.get("id"), m.get("version")) for m in (inv.get("models") or [])])
        if not edge.get("available"):
            problems.append("目标端运行包不在线")

        banner("② 本地 / 联网能力表")
        s, cap = cli.json("GET", "/api/v1/runtime/capability_table")
        rows = cap.get("rows") or []
        for r in rows:
            print("  [%s] %-26s 断网=%s 需外网=%s" % (
                r["category_label"], r["name"][:26], r["offline_label"],
                "是" if r["requires_external_network"] else "否"))
        print("  必须本地可用：%s" % [(m["name"]) for m in (cap.get("must_be_local") or [])])

        banner("③ 断开外网（模拟）：只关外部网络，回环/本地不受影响")
        s, j = cli.json("POST", "/api/v1/runtime/connectivity", {"mode": "offline_simulated"})
        print("  connectivity.mode = %s" % (j.get("connectivity") or {}).get("mode"))

        banner("④ 目标端真实推理接入（近端边缘主机运行包，route=edge_host）")
        s, j = cli.json("POST", "/api/v1/runtime/target_infer/upload?device_id=esp32s3eye-1C704C&source=probe_real_photo",
                        raw=jpeg, ctype="image/jpeg",
                        obj=None)
        integ = j.get("integration") or {}
        print("  HTTP %s · route=%s · runtime_location=%s · evidence_kind=%s"
              % (s, integ.get("route"), integ.get("runtime_location"), integ.get("evidence_kind")))
        print("  label=%s score=%s（未校准）latency=%sms verification=%s target_device=%s"
              % (integ.get("label_text"), integ.get("score"), integ.get("latency_ms"),
                 (j.get("verification") or {}).get("scope"),
                 (j.get("verification") or {}).get("target_device_status")))
        if not (s == 201 and integ.get("route") == "edge_host"):
            problems.append("未取得目标端(edge_host)真实推理接入记录")
        else:
            rec = {
                "note": "第13周：一条真实的目标端推理接入记录（近端边缘主机运行包）",
                "captured_at_utc": integ.get("created_at_utc"),
                "input_image": jkind,
                "integration": integ,
                "verification": j.get("verification"),
            }
            os.makedirs(os.path.dirname(args.record_out), exist_ok=True)
            with open(args.record_out, "w", encoding="utf-8") as f:
                json.dump(rec, f, ensure_ascii=False, indent=2)
            print("  已保存接入记录：%s" % args.record_out)

        banner("⑤ 本地基础反馈（不联网）")
        s, j = cli.json("POST", "/api/v1/runtime/local_reply", {"question": "查看上次数据"})
        print("  runtime_location=%s answer=%s" % (j.get("runtime_location"), (j.get("answer") or "")[:80]))
        if s != 200:
            problems.append("本地基础反馈失败")

        banner("⑥ 联网增强不可用 → 提示 + 本地替代")
        s, j = cli.json("POST", "/api/v1/runtime/enhanced_reply", {"question": "查看上次数据"})
        print("  available=%s reason=%s" % (j.get("available"), j.get("reason")))
        print("  hint=%s" % j.get("hint"))
        print("  本地替代=%s" % ((j.get("local_fallback") or {}).get("answer") or "")[:80])
        if j.get("available") is not False:
            problems.append("断外网时联网增强未如实标记不可用")

        banner("⑦ 汇总（当堂验证）")
        s, j = cli.json("GET", "/api/v1/runtime/summary")
        off = j.get("offline_verification") or {}
        ti = j.get("target_inference") or {}
        td = j.get("target_device") or {}
        print("  目标端证据记录=%s（≥1=%s）回退记录=%s"
              % (ti.get("edge_host_records"), ti.get("at_least_one_real_target_record"),
                 ti.get("server_inprocess_records")))
        print("  断网本地验证：verified=%s（推理 %s 次 / 本地反馈 %s 次）"
              % (off.get("verified"), off.get("offline_infer_events"), off.get("offline_local_reply_events")))
        print("  目标设备验收：%s（%s）" % (td.get("status"), td.get("note")))
        if not off.get("verified"):
            problems.append("断网本地验证未通过")
        if td.get("status") != "pending":
            problems.append("目标设备状态异常（应为 pending）")

        # 收尾恢复在线
        cli.json("POST", "/api/v1/runtime/connectivity", {"mode": "online"})

        banner("结果")
        if problems:
            print("  失败：%s" % "；".join(problems))
            return 1
        print("  全部通过：本地推理与本地反馈在断外网后仍运行；目标端接入记录已落库；目标设备验收待补。")
        return 0
    finally:
        for p in procs:
            try:
                p.terminate()
            except Exception:
                pass
        for p in procs:
            try:
                p.wait(timeout=5)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
        if tmp:
            shutil.rmtree(tmp, True)


if __name__ == "__main__":
    sys.exit(main())
