# -*- coding: utf-8 -*-
"""edge_infer_service.py —— 第 13 周：目标端（近端边缘主机）推理运行包与运行接口

本周要回答的问题
---------------------------------------------------------------------------
    哪些功能在设备端运行，哪些依赖网络，断开外网后还能完成什么？

本文件是"目标端推理"的**运行包**：把一节已验证的目标端模型（教师基线
`vision_model`）封装成**独立的本地进程**，通过最小的 HTTP 运行接口
（`/health`、`/infer`、`/perf`）暴露出来，供"本课"的主后端以"目标端推理"的方式接入。

为什么单独一个进程（与第 5 周语音引擎 `voice_engine.py` 同一个理由）
---------------------------------------------------------------------------
· 它是"端侧课提供的运行包"，与"本课的服务与页面"解耦：这个进程挂了 / 超时了，
  主后端的文字、页面、本地基础反馈一行都不受影响；
· 主后端只在需要时经 `127.0.0.1` 回环调用，因此能**如实记录**"推理发生在
  近端边缘主机（本机）"以及**真实耗时**（性能记录）；
· 断外网（外部网络）时，`127.0.0.1` 回环仍然通，目标端推理照常运行 —— 这正是
  "断开外网后本地推理仍运行"的当堂验证点。

★ 三条红线（与第 8 周 vision_model 一致，本文件只做"搬运"，不改写结论）
---------------------------------------------------------------------------
1. 只跑**真实模型**（`vision_model.predict`），绝不返回静态假标签；
2. 分数语义原样透传（`uncalibrated_model_score`，未校准自评分），不换算成正确率；
3. 无法推理时**如实报错**（不是 JPEG / 未知任务 / 未知模型），绝不伪造一次"成功推理"。

运行
---------------------------------------------------------------------------
    D:\\ESP\\.venv\\Scripts\\python.exe D:\\ESP\\backend\\edge_infer_service.py
默认监听 127.0.0.1:8025（可用 EDGE_INFER_HOST / EDGE_INFER_PORT 覆盖）。
★ 端口特意避开 8014：那是 selftest_vision.py / selftest_voice.py 自检服务器使用的端口，
  避免"运行包常驻"与"跑视觉/语音自检"互相抢占。
"""

import json
import os
import sys
import threading
import time
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

try:
    import vision_model
except ImportError:                                   # pragma: no cover
    sys.path.insert(0, BASE_DIR)
    import vision_model


HOST = os.environ.get("EDGE_INFER_HOST", "127.0.0.1")
PORT = int(os.environ.get("EDGE_INFER_PORT", "8025"))

SERVICE_ID = "edge_infer_service_v1"
RUNTIME_LOCATION = "near_end_edge_host"
RUNTIME_LOCATION_LABEL = "近端边缘主机（本机 PC）"
MAX_BODY = 8 * 1024 * 1024          # 单张 JPEG 上限 8 MB（UXGA 约 90KB，余量足够）

_started_at = None
_perf_lock = threading.Lock()
_perf_samples = []                  # 最近的推理耗时（毫秒）
_perf_max = 50


def _utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _record_perf(ms):
    with _perf_lock:
        _perf_samples.append(int(ms))
        if len(_perf_samples) > _perf_max:
            del _perf_samples[0:len(_perf_samples) - _perf_max]


def _perf_summary():
    with _perf_lock:
        items = list(_perf_samples)
    if not items:
        return {"count": 0, "avg_ms": None, "min_ms": None, "max_ms": None, "last_ms": None}
    return {
        "count": len(items),
        "avg_ms": round(sum(items) / float(len(items)), 1),
        "min_ms": min(items),
        "max_ms": max(items),
        "last_ms": items[-1],
        "samples_ms": items[-20:],
    }


def _models():
    out = []
    for mid in vision_model.MODELS:
        info = vision_model.model_info(mid)
        if not info:
            continue
        out.append({
            "id": info["id"], "version": info["version"], "role": info["role"],
            "is_real_model": info["is_real_model"], "tasks": info["tasks"],
        })
    return out


def _health():
    return {
        "ok": True,
        "service": SERVICE_ID,
        "runtime_location": RUNTIME_LOCATION,
        "runtime_location_label": RUNTIME_LOCATION_LABEL,
        "runtime_role": "edge_host",
        "host": HOST,
        "port": PORT,
        "pid": os.getpid(),
        "python": sys.version.split()[0],
        "started_at_utc": _started_at,
        "now_utc": _utc_now(),
        "models": _models(),
        "perf": _perf_summary(),
        "note": ("目标端推理运行包：只在本机回环上跑真实模型（教师基线），"
                 "分数为未校准自评分；不依赖外部网络。"),
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "EdgeInfer/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s - %s\n" % (_utc_now(), self.address_string(), fmt % args))

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _json(self, status, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(HTTPStatus.NO_CONTENT)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/health", "/healthz", "/"):
            self._json(HTTPStatus.OK, _health())
        elif path == "/perf":
            self._json(HTTPStatus.OK, {"ok": True, "service": SERVICE_ID,
                                       "perf": _perf_summary()})
        else:
            self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "未知接口: %s" % path})

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path != "/infer":
            self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "未知接口: %s" % path})
            return
        qs = parse_qs(parsed.query)

        def q(name, default=None):
            v = qs.get(name)
            return v[0] if v else default

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY:
            self._json(HTTPStatus.BAD_REQUEST,
                       {"ok": False, "error": "图像长度非法: %d（上限 %d）" % (length, MAX_BODY)})
            return
        jpeg = self.rfile.read(length)
        if jpeg[:2] != b"\xff\xd8":
            self._json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "body 不是 JPEG（缺 SOI）"})
            return

        task = q("task") or vision_model.TASK_USABILITY
        model_id = q("model_id")
        t0 = time.perf_counter()
        try:
            result = vision_model.predict(jpeg, task, model_id)
        except ValueError as e:
            # 未知任务 / 未知模型：如实 400，不伪造推理
            self._json(HTTPStatus.BAD_REQUEST,
                       {"ok": False, "error": "未知任务或模型: %s" % e})
            return
        except Exception as e:                        # pragma: no cover
            self._json(HTTPStatus.INTERNAL_SERVER_ERROR,
                       {"ok": False, "error": "推理异常: %r" % (e,)})
            return
        latency_ms = int((time.perf_counter() - t0) * 1000)
        _record_perf(latency_ms)

        self._json(HTTPStatus.OK, {
            "ok": True,
            "service": SERVICE_ID,
            "result": result,
            "edge": {
                "runtime_location": RUNTIME_LOCATION,
                "runtime_location_label": RUNTIME_LOCATION_LABEL,
                "runtime_role": "edge_host",
                "transport": "http",
                "pid": os.getpid(),
                "latency_ms": latency_ms,
                "input_bytes": len(jpeg),
                "model_id": result["model"]["id"],
                "model_version": result["model"]["version"],
                "completed_at_utc": _utc_now(),
            },
        })


def main():
    global _started_at
    _started_at = _utc_now()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    srv.daemon_threads = True
    print("=" * 66)
    print("目标端推理运行包（近端边缘主机）已启动")
    print("  监听地址 : http://%s:%d" % (HOST, PORT))
    print("  运行接口 : GET  /health   运行状态 / 模型清单 / 性能")
    print("             GET  /perf     最近一次与聚合推理耗时")
    print("             POST /infer    body=JPEG → 结构化推理结果（真实模型）")
    print("  运行位置 : %s（%s）" % (RUNTIME_LOCATION, RUNTIME_LOCATION_LABEL))
    print("  红线     : 只跑真实模型；分数未校准；失败如实报错，不伪造推理")
    print("=" * 66)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
