# 第 14 周：断网时明确告知，恢复后正确补传

> **这是第十四周的任务交付。**
> 技术细节见 [docs/22_第14周_断网时明确告知恢复后正确补传.md](docs/22_第14周_断网时明确告知恢复后正确补传.md)
> 前置：[第 10 周（区分观测与当前状态）](README_第10周_区分传感器观测与当前状态.md) ·
> [第 13 周（运行位置与目标端推理）](README_第13周_连接目标端推理与联网服务.md)

---

## 一句话说明

> 没有网络时，用户能一眼看出 **"操作已在本地记下了、但远端还没收到"**；
> 恢复后补传的旧数据也**不冒充实时**。

## 本周要回答的问题

> **没有网络时，用户怎样知道操作已在本地记录、远端还未收到？**

## 交付了什么

1. **四状态**：`本地已保存 / 待发送 / 已接收 / 失败`（`GET /delivery/state`）。
2. **双重状态**：`本地已保存·远端待接收`——**只有 `received` 才算远端已收**。
3. **队列满 / 丢弃不静默隐藏**：`dropped`、`queue_full` 显式成异常事件。
4. **恢复补传不冒充实时**：补传单元标 `backfilled`；未标却明显迟到的判 `suspect` 并记异常。
5. **受控重试**：只重试 failed/pending_send，限量限次。

## 当堂验证（已钉进自检）

- 本地缓存**不显示**为远端已收（`received_confirmed` 只数 received）。
- 缓存满 / 数据丢失**不静默隐藏**（anomalies 显式返回）。
- 恢复后**旧数据不冒充实时**（`freshness=suspect` + `old_marked_realtime`）。

## 怎么验证

```powershell
D:\ESP\.venv\Scripts\python.exe D:\ESP\tools\selftest_delivery.py   # 接口 22 项
node D:\ESP\tools\test_web_reliability.js                           # 前端（14+15）18 项
```

| 项目 | 结果 |
|---|---|
| 接口层 | **22 / 22** |
| 前端 | **18 / 18（与第15周合并）** |

## 已知限制

1. 端侧缓存本体属端侧课；本课用**状态上报/注入**（一律标 `source=state_injection`）。
2. 不补造数据；没有上报就说"没有"。
3. `BACKFILL_MS`（默认 5000ms）可配，用于判"补传/迟到"。

## 代码位置

| 位置 | 内容 |
|---|---|
| `backend/delivery_service.py` | 投递状态记账（四状态/双状态/队列异常/新旧时间/受控重试） |
| `backend/server.py` | `/api/v1/delivery/*` 路由 |
| `web/index.html` `app.js` `style.css` | 工具栏「离线与异常」→ §1 投递状态 |
| `tools/selftest_delivery.py` / `test_web_reliability.js` | 接口 / 前端自检 |

## 本周的中心句

> **能离线，更要能"说清现在到底到没到"。** 把"本地已保存、远端待接收"讲明白，
> 比假装"发出去了"可靠得多。
