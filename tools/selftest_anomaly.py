# -*- coding: utf-8 -*-
"""第 15 周「处理重复、迟到与过期任务」接口自检

复用第 2 周"脚本扮演设备"的进程内方式（临时库），验证：
  A 正常采集闭环（基线支撑）→ completed
  B 同一批重复到达 → 409 DUPLICATE_BATCH，状态不改写（不重复完成）
  C 乱序/旧序号 → 409 STALE_OBSERVATION
  D ★ 过期任务：过了有效期再到的观测 → 409 TASK_EXPIRED，任务置 timeout（不复活）
  E ★ 取消任务：取消后迟到观测 → 409 REQUEST_ALREADY_FINAL，状态保持 cancelled
  F 异常事件去重（同一 kind+event_key 只记一条）+ 归因到具体环节
  G 异常序列联调记录（cases/residual）+ guide 三条当堂验证

用法：
    D:\\ESP\\.venv\\Scripts\\python.exe D:\\ESP\\tools\\selftest_anomaly.py
"""
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

PORT = 8032
TOKEN = "esp32s3eye-demo-token-2026"
DEV = "esp32s3eye-ANMTST"
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP_DB = os.path.join(tempfile.mkdtemp(prefix="anmtest_"), "t.db")

os.environ["SENSOR_DB"] = TMP_DB
os.environ["SENSOR_TOKEN"] = TOKEN
os.environ["SENSOR_HOST"] = "127.0.0.1"
os.environ["SENSOR_PORT"] = str(PORT)
os.environ["SENSOR_WEB_DIR"] = os.path.join(BASE, "web")
os.environ["SENSOR_CAM_DIR"] = os.path.join(os.path.dirname(TMP_DB), "photos")
os.environ["SENSOR_SNAPSHOT_DIR"] = os.path.join(os.path.dirname(TMP_DB), "snaps")
os.environ["SENSOR_VISION_INFER_DIR"] = os.path.join(os.path.dirname(TMP_DB), "vinfer")
os.environ["SENSOR_RUNTIME_INFER_DIR"] = os.path.join(os.path.dirname(TMP_DB), "rtinfer")
os.environ["SENSOR_VOICE_DIR"] = os.path.join(os.path.dirname(TMP_DB), "voice")
os.environ["RUNTIME_EDGE_URL"] = "http://127.0.0.1:9"
os.environ["PYTHONIOENCODING"] = "utf-8"

sys.path.insert(0, os.path.join(BASE, "backend"))
import server  # noqa: E402

fails, checks = [], [0]


def check(name, cond, detail=""):
    checks[0] += 1
    print(("  OK   " if cond else "  FAIL ") + name + ((" | " + str(detail)) if detail else ""))
    if not cond:
        fails.append(name)


def _req(method, path, obj=None, token=False, raw=None):
    data = raw if raw is not None else (json.dumps(obj).encode() if obj is not None else None)
    r = urllib.request.Request("http://127.0.0.1:%d%s" % (PORT, path), data=data, method=method,
                               headers={"Content-Type": "application/json"})
    if token:
        r.add_header("X-Device-Token", TOKEN)
    try:
        with urllib.request.urlopen(r, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode()
        try:
            return e.code, json.loads(body)
        except ValueError:
            return e.code, {"_raw": body}


def post(path, obj, token=False):
    return _req("POST", path, obj, token)


def get(path):
    return _req("GET", path)


def one(sql, args=()):
    conn = sqlite3.connect(TMP_DB)
    conn.row_factory = sqlite3.Row
    try:
        r = conn.execute(sql, args).fetchone()
        return r[0] if r else None
    finally:
        conn.close()


def poll(boot, seq, up):
    return post("/api/v1/device/commands/poll",
                {"device_id": DEV, "boot_count": boot, "up_ms": up, "seq_last": seq,
                 "periodic_enabled": True, "health": {"sensor_ok": True}, "last_ack": None},
                token=True)


def obs_payload(rid, nonce, boot, seq_first, seq_last, up_ms):
    raw = (-3088, 1902, 1349)
    lsb = 4096
    g = [round(v / lsb, 6) for v in raw]
    samples = []
    for i in range(seq_last - seq_first + 1):
        samples.append({"seq": seq_first + i, "idx": i + 1, "up_ms": up_ms + i * 100,
                        "raw": {"x": raw[0], "y": raw[1], "z": raw[2]},
                        "accel_g": {"x": g[0], "y": g[1], "z": g[2]}})
    return {"request_id": rid, "nonce": nonce, "device_id": DEV,
            "boot_count": boot, "seq_first": seq_first, "seq_last": seq_last,
            "sample_count": len(samples), "sample_period_ms": 100, "up_ms": up_ms,
            "collect_mode": "single",
            "sensor": {"model": "QMA6100P", "lsb_per_g": lsb},
            "samples": samples, "raw": {"x": raw[0], "y": raw[1], "z": raw[2]},
            "accel_g": {"x": g[0], "y": g[1], "z": g[2]}}


def create_and_dispatch(boot, seq, up):
    st, b = post("/api/v1/collect_requests", {"device_id": DEV, "sensor": "qma6100p",
                                              "client_request_key": "k-%d" % int(time.time() * 1000)})
    rid = b["data"]["request_id"]
    nonce = one("SELECT nonce FROM collect_requests WHERE request_id=?", (rid,))
    poll(boot, seq, up + 20)          # 设备取走指令（下发）
    return rid, nonce


server.db_init()
server.COLLECT_TIMEOUT_MS = 2500
srv = server.ThreadingHTTPServer(("127.0.0.1", PORT), server.Handler)
srv.daemon_threads = True
threading.Thread(target=srv.serve_forever, daemon=True).start()
# ★ 不启动 _timeout_scanner：让"过期任务"由 submit_observation 的有效期判定命中（验证新逻辑）
time.sleep(0.3)

try:
    # 准备设备与基线
    poll(100, 200, 20000)

    # A -------------------------------------------------------------------
    print("\n[A] 正常采集闭环 → completed")
    rid1, nonce1 = create_and_dispatch(100, 200, 20000)
    post("/api/v1/device/ack", {"request_id": rid1, "device_id": DEV, "ack_type": "received",
                                "nonce": nonce1, "attempt": 1, "boot_count": 100, "up_ms": 20040},
         token=True)
    st, b = post("/api/v1/observations",
                 obs_payload(rid1, nonce1, 100, 201, 210, 20060), token=True)
    check("A1 观测完成 201", st == 201 and b.get("ok") is True,
          (st, b.get("error")))
    check("A2 库中状态 completed", one("SELECT status FROM collect_requests WHERE request_id=?", (rid1,)) == "completed")

    # B -------------------------------------------------------------------
    print("\n[B] 同一批重复到达 → 不重复完成")
    obs_before = one("SELECT COUNT(*) FROM observations WHERE request_id=?", (rid1,))
    st, b = post("/api/v1/observations", obs_payload(rid1, nonce1, 100, 201, 210, 20060), token=True)
    code = (b.get("error") or {}).get("code")
    check("B1 ★ 重复批被拒（409，不重复完成）", st == 409 and code in ("DUPLICATE_BATCH", "REQUEST_ALREADY_FINAL"),
          (st, code))
    obs_after = one("SELECT COUNT(*) FROM observations WHERE request_id=?", (rid1,))
    check("B2 未新增完成观测（不重复计数）", obs_before == obs_after, "%s -> %s" % (obs_before, obs_after))
    check("B3 状态仍 completed（未被重复完成/改写）",
          one("SELECT status FROM collect_requests WHERE request_id=?", (rid1,)) == "completed")

    # C -------------------------------------------------------------------
    print("\n[C] 乱序/旧序号 → STALE_OBSERVATION")
    poll(100, 210, 20100)
    rid2, nonce2 = create_and_dispatch(100, 210, 20100)
    st, b = post("/api/v1/observations",
                 obs_payload(rid2, nonce2, 100, 205, 209, 20080), token=True)
    check("C1 ★ 旧序号 → 409 STALE_OBSERVATION", st == 409 and b["error"]["code"] == "STALE_OBSERVATION",
          (st, b.get("error", {}).get("code")))
    check("C2 请求状态未被旧包改写",
          one("SELECT status FROM collect_requests WHERE request_id=?", (rid2,)) not in ("completed",))

    # D -------------------------------------------------------------------
    print("\n[D] ★ 过期任务：过期后到达的观测不复活")
    rid3, nonce3 = create_and_dispatch(100, 210, 20200)
    time.sleep(3.2)   # 超过 2500ms 有效期（且扫描器未开 → 命中 submit_observation 的有效期判定）
    st, b = post("/api/v1/observations",
                 obs_payload(rid3, nonce3, 100, 211, 220, 20240), token=True)
    check("D1 ★ 过期后观测 → 409 TASK_EXPIRED", st == 409 and b["error"]["code"] == "TASK_EXPIRED",
          (st, b.get("error", {}).get("code")))
    check("D2 任务被置 timeout（未复活成 completed）",
          one("SELECT status FROM collect_requests WHERE request_id=?", (rid3,)) == "timeout",
          one("SELECT status FROM collect_requests WHERE request_id=?", (rid3,)))
    check("D3 落库 expired 异常并归因 server_state",
          one("SELECT attribution FROM anomaly_events WHERE kind='expired' AND request_id=?", (rid3,)) == "server_state")

    # E -------------------------------------------------------------------
    print("\n[E] ★ 取消任务：取消后迟到观测不复活")
    poll(100, 220, 20300)
    rid4, nonce4 = create_and_dispatch(100, 220, 20300)
    st, b = post("/api/v1/collect_requests/%s/cancel" % rid4, {"reason": "selftest"})
    check("E1 取消请求成功", st in (200, 201, 202), (st, b.get("error")))
    check("E2 状态 cancelled", one("SELECT status FROM collect_requests WHERE request_id=?", (rid4,)) == "cancelled",
          one("SELECT status FROM collect_requests WHERE request_id=?", (rid4,)))
    st, b = post("/api/v1/observations", obs_payload(rid4, nonce4, 100, 221, 230, 20340), token=True)
    check("E3 ★ 取消后迟到观测 → 409 REQUEST_ALREADY_FINAL",
          st == 409 and b["error"]["code"] == "REQUEST_ALREADY_FINAL", (st, b.get("error", {}).get("code")))
    check("E4 状态仍 cancelled（不复活）",
          one("SELECT status FROM collect_requests WHERE request_id=?", (rid4,)) == "cancelled")

    # F -------------------------------------------------------------------
    print("\n[F] 异常事件去重 + 归因")
    pairs = [
        ("duplicate", "dup-e1", "interaction"),
        ("out_of_order", "oo-e1", "transport"),
        ("timeout", "to-e1", "transport"),
        ("service_unavailable", "su-e1", "server_state"),
        ("model", "mo-e1", "model"),
        ("feedback", "fb-e1", "feedback"),
    ]
    for kind, key, attr in pairs:
        st, b = post("/api/v1/anomaly/event", {"kind": kind, "event_key": key,
                                                "device_id": DEV, "detail": {"case": kind}})
        ev = (b.get("event") or {})
        check("F1 %s 事件归因=%s" % (kind, attr), st == 200 and ev.get("attribution") == attr,
              (st, ev.get("attribution")))
    st, b = post("/api/v1/anomaly/event", {"kind": "duplicate", "event_key": "dup-e1", "device_id": DEV})
    check("F2 ★ 同一 (kind,event_key) 重放 → deduplicated=true",
          (b.get("event") or {}).get("deduplicated") is True, b.get("event"))
    check("F3 去重后库里该事件只有一条",
          one("SELECT COUNT(*) FROM anomaly_events WHERE kind='duplicate' AND event_key='dup-e1'") == 1)
    st, b = get("/api/v1/anomaly/summary?device_id=" + DEV)
    check("F4 汇总按归因分桶（by_attribution 非空）", bool(b.get("by_attribution")), b.get("by_attribution"))

    # G -------------------------------------------------------------------
    print("\n[G] 异常序列联调记录 + guide")
    cases = [
        {"name": "duplicate", "expect": "不重复完成", "observed": "409 DUPLICATE_BATCH", "pass": True},
        {"name": "out_of_order", "expect": "拒收旧包", "observed": "409 STALE_OBSERVATION", "pass": True},
        {"name": "expired", "expect": "过期不复活", "observed": "409 TASK_EXPIRED / timeout", "pass": True},
        {"name": "cancelled_late", "expect": "取消不复活", "observed": "409 REQUEST_ALREADY_FINAL", "pass": True},
    ]
    st, b = post("/api/v1/anomaly/sequence",
                 {"title": "第15周 确定性异常序列", "cases": cases,
                  "residual": [{"item": "真实4G切换", "status": "待补", "reason": "无双链路设备，按备用路径不宣称4G切换通过"}]})
    run = b.get("run") or {}
    check("G1 序列联调 201 且判全部通过", st == 201 and run.get("failed") == 0 and run.get("verdict") == "全部通过",
          (st, run.get("verdict")))
    st, b = get("/api/v1/anomaly/runs")
    check("G2 可查到该次联调记录", any(x.get("title") == "第15周 确定性异常序列" for x in (b.get("runs") or [])))
    st, b = get("/api/v1/anomaly/guide")
    check("G3 guide 给出 3 条当堂验证", len(b.get("in_class_verification") or []) == 3,
          [x.get("id") for x in (b.get("in_class_verification") or [])])

finally:
    try:
        srv.shutdown()
    except Exception:
        pass

print("\n=== %s（%d 项断言）===" % (
    "全部通过" if not fails else "失败 %d 项: %s" % (len(fails), ", ".join(fails)), checks[0]))
sys.exit(1 if fails else 0)
