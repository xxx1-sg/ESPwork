# 第 9 周 · 第一轮完整任务测试（原始记录）

- 时间：2026-11-27（本机）
- 方式：`tools/vision_probe.py --spawn --sim`（自起临时后端 + 协议模拟设备）
- 说明：本记录来自**协议级演练**。它证明"取图—推理—反馈—重采—主动询问—冷却"链路成立，
  **不证明**这台机器的摄像头真的拍到了什么（真机需接板子、去掉 `--sim` 再跑）。
- 原始终端输出：`evidence/vision_probe_sim.log`（30 项断言全部通过）

## 1. 任务步骤与结果

| # | 步骤 | 结果 | 关键证据 |
|---|---|---|---|
| 1 | 按需取图（第 7 周快照） | ok | state=ok；快门时刻标 `captured_is_est=1` |
| 2 | 视觉推理 · 可用画面 | ok | `usable 0.98`，`score_kind=uncalibrated_model_score` |
| 3 | 视觉推理 · 遮挡画面 | ok | `occluded 0.98`，触发 `pending` 主动询问 |
| 4 | 视觉推理 · 边界画面 | ok | `abstained=True`、`label=None`、score≈0.53 |
| 5 | 人工纠正（可用→遮挡） | ok | `judgement=misjudged`，`high_score_misjudged` +1 |
| 6 | 重新采集（设备有帧流） | ok | 202，带回 `recapture_snapshot.snapshot_id` |
| 7 | 重新采集（设备无帧流） | ok | 409 `NO_FRAME_STREAM`（如实失败） |
| 8 | 主动询问 · 用户拒绝 | ok | `status=declined`，写入 `cooldown_until_utc` |
| 9 | 冷却期复测（再遇不可用） | ok | `ask_decision=cooldown…`，**无新询问** |
| 10 | 主动询问 · 用户同意 | ok | `status=accepted`，`recapture_snapshot_id` 非空 |
| 11 | 静态标签（仅界面联调） | ok | `evidence_kind=static_ui_only`，`counts_as_evidence=0` |
| 12 | 场景粗分类 | ok | 粗类别 normal；`limits` 明说不能判位置/人身安全 |

**outcome：pass_with_fixes**（主链通过；修复清单见下）

## 2. 问题归因与修复清单

| # | 类别 | 现象 | 归因 | 处置 |
|---|---|---|---|---|
| F1 | model | 边界画面被硬判一类 | 阈值附近缺"不确定"档 | 软化 + 拒识 0.55，低于即 abstained |
| F2 | model | 白墙被判"可用"（高分误判） | 只测亮度纹理 | 如实声明边界；靠人工纠正对照 |
| F3 | endpoint | 重采报 `SNAPSHOT_BAD_TRIGGER` | trigger 白名单缺 `vision_recapture` | 已加入白名单 |
| F4 | endpoint | 无帧流时像是成功 | 未区分"登记"与"拍到" | 无帧流 409 |
| F5 | endpoint | 静态标签混入真实证据 | 未标证据类型 | `static_ui_only` + `counts_as_evidence=0` |
| F6 | interaction | 拒绝后反复问 | 无记忆 | 服务端写冷却 |
| F7 | interaction | 同画面重复弹问 | 缺 pending 闸 | `already_pending` 双闸 |
| F8 | interaction | 分数被当"正确率" | 前端直显数字 | 固渲"未校准"，源码禁"准确率" |

## 3. 运行位置（演示中必须说明）

- 模型/服务：本机后端进程 `backend/`（教师基线，纯标准库，CPU，不联网）；
- 设备：WiFi 端设备（本次为协议模拟设备，`sim=1`）；
- 页面：浏览器（`web/` 由后端静态托管）。

三项运行位置在每条推理结果与询问里都有 `runtime_location` 字段，不混在一起。
