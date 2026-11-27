# 第 10/11 周 · 三层数据对照 + 冲突样例（实测，明确来源回放）

> 设备 `esp32s3eye-demo10`；全部观测 `source_kind=replay, counts_as_live=0`。以下为真实接口返回。

## 1. 第 10 周：各来源独立状态（数据年龄）

```json
{
  "gnss": {
    "status": "failed",
    "is_current": false,
    "data_age_ms": 18,
    "current_value": null,
    "last_success_age_ms": 65018,
    "user_hint": "定位（GNSS）：本次尝试未取得有效解（no_fix）——这不等于设备故障，当前没有位置。上一次有效位置是 1.1 分钟前，只能作历史参考。"
  },
  "motion": {
    "status": "success",
    "is_current": true,
    "data_age_ms": 18,
    "current_value": {
      "magnitude_mps2": 13.6,
      "moving": true
    },
    "last_success_age_ms": 18,
    "user_hint": "运动（IMU）：当前有效（最近一次观测在 0.0 秒前）。"
  },
  "network": {
    "status": "success",
    "is_current": true,
    "data_age_ms": 18,
    "current_value": {
      "online": true
    },
    "last_success_age_ms": 18,
    "user_hint": "网络：当前有效（最近一次观测在 0.0 秒前）。"
  },
  "vision": {
    "status": "success",
    "is_current": true,
    "data_age_ms": 18,
    "current_value": {
      "usability": "occluded",
      "evidence_kind": "model_inference"
    },
    "last_success_age_ms": 18,
    "user_hint": "画面可用性（视觉·模型推断）：当前有效（最近一次观测在 0.0 秒前）。"
  }
}
```

## 2. 第 11 周：三层数据对照

### ① 原始观测（原样保留，带观测/接收时间）
```json
[
  {
    "source": "vision",
    "event": "occluded",
    "observed_at_utc": "2026-11-27T01:52:06.344Z",
    "received_at_utc": "2026-11-27T01:52:06.359Z",
    "backfilled": false,
    "out_of_order": false,
    "value": {
      "usability": "occluded",
      "evidence_kind": "model_inference"
    }
  },
  {
    "source": "network",
    "event": "heartbeat",
    "observed_at_utc": "2026-11-27T01:52:06.344Z",
    "received_at_utc": "2026-11-27T01:52:06.355Z",
    "backfilled": false,
    "out_of_order": false,
    "value": {
      "online": true
    }
  },
  {
    "source": "motion",
    "event": "sample",
    "observed_at_utc": "2026-11-27T01:52:06.344Z",
    "received_at_utc": "2026-11-27T01:52:06.352Z",
    "backfilled": false,
    "out_of_order": false,
    "value": {
      "magnitude_mps2": 13.6,
      "moving": true
    }
  },
  {
    "source": "gnss",
    "event": "no_fix",
    "observed_at_utc": "2026-11-27T01:52:06.344Z",
    "received_at_utc": "2026-11-27T01:52:06.348Z",
    "backfilled": false,
    "out_of_order": false,
    "value": {}
  },
  {
    "source": "gnss",
    "event": "fix",
    "observed_at_utc": "2026-11-27T01:51:01.344Z",
    "received_at_utc": "2026-11-27T01:52:06.344Z",
    "backfilled": true,
    "out_of_order": false,
    "value": {
      "lat": 31.230416,
      "lon": 121.473701,
      "fix_quality": 1,
      "satellites": 7
    }
  }
]
```

### ② 派生状态（规则 + 规则版本 + 证据引用）
```json
[
  {
    "key": "location_attempt",
    "label": "定位尝试结果",
    "status": "known",
    "value": {
      "outcome": "failed",
      "event": "no_fix"
    },
    "rule": "R12.location_no_fix",
    "rule_version": "ctx_rules_v1",
    "evidence_kind": "observation",
    "data_age_ms": 20,
    "note": "最近一次定位尝试为 no_fix：本次没有有效解。这只表示当时没有位置，**不是设备故障**。"
  },
  {
    "key": "moving",
    "label": "当前是否移动",
    "status": "known",
    "value": {
      "moving": true
    },
    "rule": "R20.moving",
    "rule_version": "ctx_rules_v1",
    "evidence_kind": "observation",
    "data_age_ms": 20,
    "note": "根据最近 0.0 秒前 的加速度样本派生（IMU 观测）。"
  },
  {
    "key": "online",
    "label": "网络在线",
    "status": "known",
    "value": {
      "online": true
    },
    "rule": "R30.network_online",
    "rule_version": "ctx_rules_v1",
    "evidence_kind": "observation",
    "data_age_ms": 20,
    "note": "网络最近一次事件在 90 秒有效期内（0.0 秒前）。"
  },
  {
    "key": "usability",
    "label": "画面可用性（模型推断）",
    "status": "known",
    "value": {
      "usability": "occluded",
      "evidence_kind": "model_inference"
    },
    "rule": "R40.vision_usability",
    "rule_version": "ctx_rules_v1",
    "evidence_kind": "model_inference",
    "data_age_ms": 20,
    "note": "视觉可用性 = occluded（模型推断，不是直接观测）。画面不可用只表示这张图看不清/被遮挡，**不等于存在危险**。"
  }
]
```

### ③ 交互决策（已知事实 + 待确认 + 冲突 + 回答 + 追问）
```json
{
  "known_keys": [
    "location_attempt",
    "moving",
    "online",
    "usability"
  ],
  "pending": [
    {
      "key": "location",
      "severity": "high",
      "question": "本次未取得有效定位（无有效解，不是设备故障）。要不要现在重新定位一次？"
    },
    {
      "key": "usability",
      "severity": "low",
      "question": "画面疑似被遮挡。要不要重新采集一张画面？（提示：画面不可用不等于危险）"
    },
    {
      "key": "network_location",
      "severity": "high",
      "question": "设备网络在线，但位置未更新；可能是定位模块未上报或未取得有效解。要不要检查定位来源 / 重新定位？"
    }
  ],
  "conflicts": [
    {
      "key": "network_online_location_stale",
      "description": "网络在线，但位置未更新（最近一次定位无有效解）。"
    }
  ],
  "reply": {
    "intent": "danger",
    "text": "不能用现有证据判断是否危险。画面不可用（疑似遮挡）只表示这张图看不清，**不等于存在危险**。而且画面可用性只是**模型推断**，不是对危险的观测。如需确认，请现场查看或重新采集画面。",
    "kind": "unknown",
    "evidence": [
      {
        "source": "vision",
        "rule_id": "R40.vision_usability",
        "rule_version": "ctx_rules_v1",
        "evidence_kind": "model_inference",
        "obs_id": "obs_20261127T015206-467b94",
        "observed_at_utc": "2026-11-27T01:52:06.344Z",
        "received_at_utc": "2026-11-27T01:52:06.359Z",
        "data_age_ms": 20,
        "ts_basis": "observed"
      }
    ],
    "follow_up_question": "要不要重新采集一张画面，或请现场人员确认？",
    "pending_count": 3,
    "conflict_count": 1
  },
  "follow_up_question": "要不要重新采集一张画面，或请现场人员确认？"
}
```

## 3. 冲突样例记录

```json
[
  {
    "ctx_id": "ctx_20261127T015206-b0374e",
    "device_id": "esp32s3eye-demo10",
    "created_at_utc": "2026-11-27T01:52:06.365Z",
    "conflicts": [
      {
        "key": "network_online_location_stale",
        "description": "网络在线，但位置未更新（最近一次定位无有效解）。",
        "severity": "high",
        "evidence": [
          {
            "source": "network",
            "rule_id": "R50.cross_source_conflict",
            "rule_version": "ctx_rules_v1",
            "evidence_kind": "observation",
            "obs_id": "obs_20261127T015206-c2afc4",
            "observed_at_utc": "2026-11-27T01:52:06.344Z",
            "received_at_utc": "2026-11-27T01:52:06.355Z",
            "data_age_ms": 20,
            "ts_basis": "observed"
          },
          {
            "source": "gnss",
            "rule_id": "R50.cross_source_conflict",
            "rule_version": "ctx_rules_v1",
            "evidence_kind": "observation",
            "obs_id": "obs_20261127T015206-7798a2",
            "observed_at_utc": "2026-11-27T01:52:06.344Z",
            "received_at_utc": "2026-11-27T01:52:06.348Z",
            "data_age_ms": 20,
            "ts_basis": "observed"
          }
        ]
      }
    ],
    "pending": [
      {
        "key": "location",
        "severity": "high",
        "kind": "no_fix",
        "question": "本次未取得有效定位（无有效解，不是设备故障）。要不要现在重新定位一次？",
        "reason": "no_fix_not_fault",
        "evidence": {
          "source": "gnss",
          "rule_id": "R12.location_no_fix",
          "rule_version": "ctx_rules_v1",
          "evidence_kind": "observation",
          "obs_id": "obs_20261127T015206-7798a2",
          "observed_at_utc": "2026-11-27T01:52:06.344Z",
          "received_at_utc": "2026-11-27T01:52:06.348Z",
          "data_age_ms": 20,
          "ts_basis": "observed"
        }
      },
      {
        "key": "usability",
        "severity": "low",
        "kind": "model_inference",
        "question": "画面疑似被遮挡。要不要重新采集一张画面？（提示：画面不可用不等于危险）",
        "reason": "vision_occluded",
        "evidence": {
          "source": "vision",
          "rule_id": "R40.vision_usability",
          "rule_version": "ctx_rules_v1",
          "evidence_kind": "model_inference",
          "obs_id": "obs_20261127T015206-467b94",
          "observed_at_utc": "2026-11-27T01:52:06.344Z",
          "received_at_utc": "2026-11-27T01:52:06.359Z",
          "data_age_ms": 20,
          "ts_basis": "observed"
        }
      },
      {
        "key": "network_location",
        "severity": "high",
        "kind": "conflict",
        "question": "设备网络在线，但位置未更新；可能是定位模块未上报或未取得有效解。要不要检查定位来源 / 重新定位？",
        "reason": "network_online_but_location_stale",
        "evidence": [
          {
            "source": "network",
            "rule_id": "R50.cross_source_conflict",
            "rule_version": "ctx_rules_v1",
            "evidence_kind": "observation",
            "obs_id": "obs_20261127T015206-c2afc4",
            "observed_at_utc": "2026-11-27T01:52:06.344Z",
            "received_at_utc": "2026-11-27T01:52:06.355Z",
            "data_age_ms": 20,
            "ts_basis": "observed"
          },
          {
            "source": "gnss",
            "rule_id": "R50.cross_source_conflict",
            "rule_version": "ctx_rules_v1",
            "evidence_kind": "observation",
            "obs_id": "obs_20261127T015206-7798a2",
            "observed_at_utc": "2026-11-27T01:52:06.344Z",
            "received_at_utc": "2026-11-27T01:52:06.348Z",
            "data_age_ms": 20,
            "ts_basis": "observed"
          }
        ]
      }
    ],
    "summary_text": "已知：定位尝试失败(no_fix)；运动 在动；网络 在线；画面 occluded（模型推断）。待确认 3 项，冲突 1 项。"
  }
]
```

**读法**：位置最新一次尝试是 `no_fix`（本次无有效解，≠设备故障），仅 65 秒前的 fix 作历史参考；
网络在线但位置未更新 → `network_online_location_stale` 冲突，位置进入待确认；
画面 `occluded` 只是模型推断，回答「危险吗」明确「不能判断 / 不等于存在危险」。
