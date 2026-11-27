# 第12周 · 结构化反馈与提醒样例（实测）

> 由真实 server.py 产生（临时库），用于向后续课程输出结构化反馈/上下文样例。

### 首次事件 → 触发提醒（去重/偏好/冷却全通过）
```json
{
  "ok": true,
  "device_id": "sample-dev",
  "kind": "location_stale",
  "event_key": "ctx:loc:1",
  "fired": true,
  "decision": {
    "fired": true,
    "reason": "triggered",
    "scope": "default"
  },
  "reminder": {
    "reminder_id": "rmd_20261127T021055-b24409",
    "device_id": "sample-dev",
    "kind": "location_stale",
    "event_key": "ctx:loc:1",
    "title": "位置过期 / 未取得有效位置",
    "question": "最近没有可用的当前位置（过期或本次无解）。要不要现在重新定位一次？",
    "status": "pending",
    "decision_reason": "triggered",
    "priority": 100,
    "source_kind": "live",
    "created_at_utc": "2026-11-27T02:10:55.411Z",
    "answered_at_utc": null,
    "answered_by": null,
    "feedback_action": null,
    "feedback_text": null,
    "cooldown_until_utc": null,
    "version": 0,
    "payload": {
      "question": null,
      "reason": null,
      "pending_key": null
    },
    "pref_effect": null
  },
  "reminder_id": "rmd_20261127T021055-b24409",
  "effective": {
    "mode": "on",
    "scope": "default",
    "base_mode": "on",
    "config_version": 0
  },
  "source_kind": "live",
  "disclaimer": "保存用户反馈只是显式规则的调整（记住这次选择 / 可恢复默认），不等于在线训练，也不代表自动学习成功。"
}
```

### 同一事件重放 → 不重复提醒
```json
{
  "fired": false,
  "reason": "duplicate_event_replay",
  "duplicate": true,
  "existing_reminder_id": "rmd_20261127T021055-b24409",
  "detail": "同一事件（device+kind+event_key）已经进入过决策，重放不重复提醒。"
}
```

### 忽略 → 本轮 off + 冷却（结构化反馈）
```json
{
  "status": "ignored",
  "pref_effect": {
    "changed": true,
    "kind": "location_stale",
    "mode": "off",
    "scope": "round"
  },
  "feedback": {
    "action": "ignore",
    "label": "忽略",
    "scope": "round",
    "text": null
  },
  "note": "已忽略：本轮不再提醒该类型，冷却 300 秒。 保存用户反馈只是显式规则的调整（记住这次选择 / 可恢复默认），不等于在线训练，也不代表自动学习成功。"
}
```

### 关闭后新的同类事件 → 不打扰（pref_off）
```json
{
  "fired": false,
  "reason": "pref_off",
  "scope": "round",
  "detail": "该类型提醒已被关闭（生效模式=off，来源=round）。"
}
```

### 前后对照：重复提醒次数/任务结果/交互增量
```json
{
  "before": {
    "fired": 9,
    "duplicate_reminders": 6,
    "task_result": "每发生一次就提醒一次：共 9 次，其中同一事件重复弹出 6 次（打扰）。"
  },
  "after": {
    "fired": 0,
    "duplicate_reminders": 0,
    "suppressed": 9,
    "task_result": "去重 + 偏好生效：不同事件共 3 个，实际提醒 0 次，抑制 9 次，重复提醒 0 次。"
  },
  "interaction_delta": 9
}
```

### 默认配置版本历史（可回退）
```json
{
  "versions": [
    {
      "version": 2,
      "action": "set",
      "reason": "显式设置默认偏好"
    },
    {
      "version": 1,
      "action": "set",
      "reason": "显式设置默认偏好"
    }
  ]
}
```
