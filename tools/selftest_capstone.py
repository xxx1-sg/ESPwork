# -*- coding: utf-8 -*-
"""第 16/17/18 周接口自检（单元六：技术体验测试与原型迭代）

  [W16] 用任务与运行数据检验体验：两轮任务记录 → 指标/前后对照/问题表；保留失败与样本数
  [W17] 完成改进与个人项目迁移：迁移项 → 个人核验(输入/状态/输出/失败+小修改) → 回归 → 发布候选
  [W18] 现场验收与联合复盘：验收清单 → 视频/模拟不认定实物/模型 → 结论/未完成项；复盘记录

独立端口 + 临时库，跑真实 server.py。
用法： D:\\ESP\\.venv\\Scripts\\python.exe D:\\ESP\\tools\\selftest_capstone.py
"""
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

PORT = 8033
TOKEN = "esp32s3eye-demo-token-2026"
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEV = "esp32s3eye-CAPSTONE"

tmp = tempfile.mkdtemp(prefix="captest_")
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
    r = c.getresponse(); d = r.read(); c.close()
    try:
        return r.status, json.loads(d or b"{}")
    except ValueError:
        return r.status, {"_raw": d[:200].decode("utf-8", "ignore")}


try:
    for _ in range(120):
        try:
            if req("GET", "/healthz")[0] == 200:
                break
        except Exception:
            pass
        time.sleep(0.25)

    # ---------------- W16 ----------------
    print("\n[W16] 用任务与运行数据检验体验")
    r1 = [
        {"round": 1, "task_type": "query_status", "success": True, "duration_ms": 4200, "first_feedback_ms": 800, "status_correct": True, "help_count": 0},
        {"round": 1, "task_type": "cancel_recover", "success": True, "duration_ms": 5100, "first_feedback_ms": 900, "status_correct": True, "recovered": True, "help_count": 1},
        {"round": 1, "task_type": "offline_recover", "success": False, "duration_ms": 9000, "first_feedback_ms": 1500, "status_correct": False, "recovered": False, "help_count": 2, "mis_trigger": 1, "notes": "不理解为离线态"},
    ]
    r2 = [
        {"round": 2, "task_type": "query_status", "success": True, "duration_ms": 3300, "first_feedback_ms": 600, "status_correct": True, "help_count": 0},
        {"round": 2, "task_type": "cancel_recover", "success": True, "duration_ms": 3800, "first_feedback_ms": 650, "status_correct": True, "recovered": True, "help_count": 0},
        {"round": 2, "task_type": "offline_recover", "success": True, "duration_ms": 5200, "first_feedback_ms": 700, "status_correct": True, "recovered": True, "help_count": 0},
    ]
    for t in r1 + r2:
        st, b = req("POST", "/api/v1/ux/task", dict(t, device_id=DEV, participant="P1"))
        check("W16 记录任务 %s r%s" % (t["task_type"], t["round"]), st == 201, st)
    st, b = req("GET", "/api/v1/ux/metrics?device_id=%s&round=2" % DEV)
    m2 = b.get("metrics") or {}
    check("W16 第二轮完成率=1.0", m2.get("completion_rate") == 1.0, m2.get("completion_rate"))
    check("W16 样本数 n=3", m2.get("n") == 3, m2.get("n"))
    st, b = req("GET", "/api/v1/ux/summary?device_id=" + DEV)
    check("W16 ★ 保留失败尝试", (b.get("failure_attempts_preserved") or 0) >= 1, b.get("failure_attempts_preserved"))
    check("W16 ★ 免责声明含「满意」不能替代成功", any("满意" in x for x in (b.get("disclaimers") or [])), b.get("disclaimers"))
    st, b = req("GET", "/api/v1/ux/compare?device_id=" + DEV)
    check("W16 ★ 前后对照可比且完成率提升", b.get("comparable") is True and (b.get("delta", {}).get("completion_rate") or 0) > 0, b.get("delta"))
    st, b = req("GET", "/api/v1/ux/issues?device_id=" + DEV)
    check("W16 问题—证据—建议表非空", (b.get("count") or 0) >= 1 and (b.get("table") or [])[0].get("evidence_task_ids"), b.get("count"))
    st, _ = req("POST", "/api/v1/ux/task", {"task_type": "x"})
    check("W16 缺 device_id → 400", st == 400, st)

    # ---------------- W17 ----------------
    print("\n[W17] 完成改进与个人项目迁移")
    st, b = req("POST", "/api/v1/migration/item", {"device_id": DEV, "module_name": "离线双重状态提示",
                                                   "source_ref": "delivery_service", "target_project": "个人项目A",
                                                   "description": "迁移投递状态卡片"})
    item = b.get("item") or {}
    iid = item.get("item_id")
    check("W17 建迁移项 draft", st == 201 and item.get("status") == "draft", item.get("status"))
    st, b = req("POST", "/api/v1/migration/verify", {"item_id": iid, "can_explain_input": True,
                                                     "can_explain_state": True, "can_explain_output": True,
                                                     "can_explain_failure": False, "small_change_done": True})
    check("W17 ★ 缺「失败处理解释」→ 不通过", b.get("passed") is False and "can_explain_failure" in (b.get("missing") or []), b.get("missing"))
    st, b = req("POST", "/api/v1/migration/verify", {"item_id": iid, "can_explain_input": True,
                                                     "can_explain_state": True, "can_explain_output": True,
                                                     "can_explain_failure": True, "small_change_done": True})
    check("W17 ★ 四项解释+小修改齐 → 通过", b.get("passed") is True, b.get("passed"))
    st, b = req("POST", "/api/v1/migration/regression", {"item_id": iid, "cases": [
        {"name": "双重状态", "pass": True}, {"name": "补传不冒充实时", "pass": True}]})
    check("W17 回归全通过", b.get("all_pass") is True, b.get("all_pass"))
    # 补 before_after，满足发布候选
    req("POST", "/api/v1/migration/item", {"item_id": iid, "device_id": DEV, "module_name": "离线双重状态提示",
                                           "status": "verified", "before_after": "改前只显示发送中；改后区分本地已保存/远端已接收"})
    st, b = req("GET", "/api/v1/migration/summary?device_id=" + DEV)
    check("W17 ★ 发布候选就绪", b.get("release_candidate_ready") is True, b.get("release_candidate"))

    # ---------------- W18 ----------------
    print("\n[W18] 现场验收与联合复盘")
    plan = [
        ("normal_task", "pass", "real"), ("failure_recovery", "pass", "real"),
        ("real_model", "pass", "simulated"),     # 视频/模拟 → 强制 pending
        ("entity_feedback", "pass", "real"), ("run_location", "pass", "real"),
        ("data_source", "pass", "real"), ("version", "pass", "real"),
    ]
    for cat, status, ev in plan:
        st, b = req("POST", "/api/v1/acceptance/check", {"device_id": DEV, "category": cat,
                                                         "status": status, "evidence_kind": ev})
    st, b = req("GET", "/api/v1/acceptance/summary?device_id=" + DEV)
    rmodel = [c for c in (b.get("checklist") or []) if c.get("category") == "real_model"][0]
    check("W18 ★ 模拟证据的真实模型项被强制 pending", rmodel.get("status") == "pending" and rmodel.get("forced_pending") is True, rmodel)
    check("W18 ★ 未完成能力如实列出（含真实模型）",
          any(u.get("category") == "real_model" for u in (b.get("unfinished") or [])), b.get("unfinished"))
    check("W18 结论 partial（未全检/含待补）", b.get("verdict") == "partial", b.get("verdict"))
    st, b2 = req("POST", "/api/v1/acceptance/finalize", {"device_id": DEV})
    check("W18 定稿记录 partial 并列出未完成", (b2.get("run") or {}).get("verdict") == "partial" and (b2.get("run") or {}).get("unfinished"), (b2.get("run") or {}).get("verdict"))
    # 补真实证据后再验
    req("POST", "/api/v1/acceptance/check", {"device_id": DEV, "category": "real_model",
                                             "status": "pass", "evidence_kind": "real",
                                             "detail": "真实模型现场跑通"})
    st, b = req("GET", "/api/v1/acceptance/summary?device_id=" + DEV)
    check("W18 ★ 补真实证据后全部必检通过", b.get("verdict") == "pass" and not b.get("unfinished"), (b.get("verdict"), b.get("unfinished")))
    st, b = req("POST", "/api/v1/acceptance/retro", {"device_id": DEV, "topic": "长期上下文与多模态融合",
                                                     "next_action": "下一学期深化上下文记忆与VLM"})
    check("W18 复盘记录写入", st == 201, st)
    st, b = req("GET", "/api/v1/acceptance/retro?device_id=" + DEV)
    check("W18 复盘可查", (b.get("count") or 0) >= 1, b.get("count"))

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
