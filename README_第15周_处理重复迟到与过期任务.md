# 第 15 周：处理重复、迟到与过期任务

> **这是第十五周的任务交付。**
> 技术细节见 [docs/23_第15周_处理重复迟到与过期任务.md](docs/23_第15周_处理重复迟到与过期任务.md)
> 前置：[第 2 周（远程采集指令闭环）](docs/09_第2周交付_远程采集功能与状态图.md) ·
> [第 12 周（让用户纠错影响后续提醒）](README_第12周_让用户纠错影响后续提醒.md)

---

## 一句话说明

> 网络恢复后旧命令才到达，系统**不会重复提醒、也不会让已取消/过期的任务复活**；
> 任何一个异常都能**定位到具体环节**。

## 本周要回答的问题

> **网络恢复后旧命令到达，系统会不会再次提醒或执行已经取消的任务？**

## 交付了什么

1. **事件去重**：同一 `(kind,event_key)` 只记一条（`deduplicated=true`）。
2. **命令有效期**：过 deadline 仍未完成 → 置 `timeout` + `TASK_EXPIRED`，过期观测不再算完成。
3. **取消优先**：取消/终态后迟到的观测或回执**只记事实、不改状态**（不复活）。
4. **归因到环节**：每条异常带 `attribution`（设备链路 / 传输 / 服务端状态机 / 模型 / 实体反馈 / 交互）。
5. **异常序列联调记录**：`POST /anomaly/sequence` 记 cases + 剩余问题，`GET /anomaly/runs` 可查。

## 当堂验证（已钉进自检）

- 同一事件重复到达**不重复提醒/不重复计数**。
- 取消/过期任务**不复活**（`REQUEST_ALREADY_FINAL` / `TASK_EXPIRED`，状态保持终态）。
- 任一故障**能定位到具体环节**（summary.by_attribution）。

## 怎么验证

```powershell
D:\ESP\.venv\Scripts\python.exe D:\ESP\tools\selftest_anomaly.py   # 接口 26 项
node D:\ESP\tools\test_web_reliability.js                          # 前端（14+15）18 项
```

| 项目 | 结果 |
|---|---|
| 接口层 | **26 / 26** |
| 前端 | **18 / 18（与第14周合并）** |
| 回归 | collect 103 · vision 102 · snapshot 150 · state 72 · reminder 62 · runtime 62 全绿 |

## 已知限制

1. **真实 4G 双链路切换未验证**：无双链路设备，按备用路径只做断网/恢复与状态注入，**不宣称 4G 切换通过**（`residual` 明确列为待补）。
2. "服务不可用"以注入事件记录与归因，不制造真实上游宕机。
3. 过期判定依赖 `deadline_utc`（创建/下发时刻算出），扫描器 + 提交时即时判定双保险。

## 代码位置

| 位置 | 内容 |
|---|---|
| `backend/anomaly_service.py` | 异常分类/去重/归因 + 序列联调记录 |
| `backend/server.py` | `/api/v1/anomaly/*` 路由；`submit_observation` 有效期判定；`device_ack` 迟到回执标注 |
| `web/index.html` `app.js` `style.css` | 工具栏「离线与异常」→ §2 异常治理 |
| `tools/selftest_anomaly.py` / `test_web_reliability.js` | 接口 / 前端自检 |

## 本周的中心句

> **异常不可怕，可怕的是"说不清是哪一环出的错"。** 重复、迟到、过期，全部显式判定、
> 显式归因、可回归——这才是能上现场的系统。
