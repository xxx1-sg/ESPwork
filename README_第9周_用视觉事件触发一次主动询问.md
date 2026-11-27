# 第 9 周：用视觉事件触发一次主动询问

> **这是第九周的任务交付。**
> 技术细节见 [docs/17_第9周_用视觉事件触发一次主动询问.md](docs/17_第9周_用视觉事件触发一次主动询问.md)
> 前置：[第 8 周](README_第8周_把视觉推理结果变成可理解反馈.md)

---

## 一句话说明

画面看不清的时候，系统**主动问一句**"要不要重拍一张？"——

- 用户点「重拍一张」→ 真的重新采集；
- 用户点「不用了 / 忽略」→ **不再反复打扰**（冷却时间内绝不再问）。

---

## 本周要回答的问题

> **画面无法使用时，系统能否主动询问"是否重拍"，并尊重用户选择？**

---

## 交付了什么

### 1. 视觉事件触发主动询问

当第 8 周的推理结果是"不可用"（`occluded`）或"还不确定"（拒识）时，
后端自动创建一条 `pending` 询问，问句例如：

> 这次没看清现场（画面疑似被遮挡）。要不要重拍一张？

### 2. 不是"见不可用就问"，而是有个优先级链

```
用户显式拒绝/忽略 > 已有未处理询问 > 同推理已问过 > 冷却未到 > 才真正问
```

每一次"为什么没问"都写进 `ask_decision`（`cooldown / already_pending_ask / not_unusable …`），
可查、可复现，自检直接断言。

### 3. 尊重选择：拒绝 = 真不打扰

- `accept`（重拍）→ 走第 7 周快照链路真的再取一张；
- `decline`（不用了）/ `ignore`（忽略）→ 不采集，只写**冷却**；
- **冷却由服务端强制**（默认 300 秒，可配 `SENSOR_VISION_ASK_COOLDOWN_S`），
  冷却期内同一设备再遇不可用画面也**不再弹问**。

> 为什么不靠前端"记得别弹"：前端会被刷新、会被绕过。只有服务端记住"刚被拒绝过"，
> 才谈得上"尊重用户选择"。

### 4. 接入原有任务状态

一条询问把"哪张图 → 哪个模型判断 → 用户怎么选 → 又拍了哪张"完整串起来
（`inference_id / snapshot_id / device_id / recapture_snapshot_id`）。

### 5. 完整任务测试 + 问题归因

第一轮完整任务测试覆盖"取图 → 推理 → 低分/未知 → 重采 → 主动询问 → 拒绝 → 冷却 → 同意重拍"，
问题按 **模型 / 端侧 / 交互** 三类归因并给出修复清单（见 docs/17 §7 与 `evidence/vision_task_test.md`）。

---

## 怎么验证（不需要开发板）

```powershell
D:\ESP\.venv\Scripts\python.exe D:\ESP\tools\selftest_vision.py     # 接口 102 项（含本周）
node D:\ESP\tools\test_web_vision.js                                # 前端 51 项（含询问框）
D:\ESP\.venv\Scripts\python.exe D:\ESP\tools\vision_probe.py --spawn --sim   # 端到端 30 项
```

### 本次实测

| 项目 | 结果 |
|---|---|
| 接口层 | **102 / 102** |
| 前端 | **51 / 51** |
| 端到端（模拟设备） | **30 / 30** |

关键断言：

- 不可用 → 1 秒内出现 `pending` 询问；
- 用户 `decline` 后，冷却期内再遇不可用 → `ask_decision=cooldown`，**没有新 pending**；
- 用户 `accept` → `recapture_snapshot_id` 非空（真的登记了一次采集）；
- 误判可纠正：`feedback(correct)` → `judgement=misjudged`。

---

## 已知限制（如实说明）

1. 主动询问目前是**页面内的询问条**，还没接成"语音播报问句"（语音链路已具备，本周主链未强制串联）。
2. 冷却按**设备**粒度（不是按人）。
3. 同意重拍**依赖设备在线**；离线时如实返回 `recapture_error`，不假装"已重拍"。
4. 触发只认"不可用"两类；`usable` 永远不打扰。
5. 第一轮覆盖主链与失败分支；真机 + 真模型 + 真人拒绝的组合仍需现场跑。

---

## 代码位置

| 位置 | 内容 |
|---|---|
| `backend/vision_service.py` | `proactive_asks` / `task_test_runs` 表；`_maybe_ask / respond_ask / ask_summary / record_task_test` |
| `backend/server.py` | `/api/v1/proactive/*` 路由；`vision_recapture` 合法 trigger |
| `web/index.html` / `web/app.js` / `web/style.css` | 主动询问条 `#visAskBox` 与三按钮 |
| `tools/selftest_vision.py` / `test_web_vision.js` / `vision_probe.py` | G/H/I/J、VW5/VW6、S5/S6 |
| `evidence/vision_task_test.md` | 完整任务测试原始记录 |

---

## 期末迁移

选定的迁移模块：`#visionBox` 的「低分/未知 → 重采 → 人工纠正 → 主动询问」闭环。
验证任务：换成个人项目自己的模型（同一 `predict()` 接口），用 ≥10 条"正常/低分/错误/未知"样例跑通三条判据
（低分能拒识、误判能纠正、拒绝不反复打扰）。详见 docs/17 §8。

---

## 本周的中心句

> **主动，不是多弹一个框，而是"在该问的时候问一次，在不该问的时候忍住"。**
>
> 拒绝之后不再打扰 —— 这句承诺，必须由服务端的冷却来兜底，而不是用户自己记得点掉每一个框。
