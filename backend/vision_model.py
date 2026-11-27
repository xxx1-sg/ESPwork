# -*- coding: utf-8 -*-
"""vision_model.py —— 第 8 周：把"模型返回一个标签和分数"变成**可理解的结构化结果**

本周要回答的问题
---------------------------------------------------------------------------
    模型返回一个标签和分数，系统应该如何表达"看到了什么"和"还有什么不能确定"？

这里刻意把"模型推理"和"系统反馈"分成两层：
  · 本文件只负责**推理**：吃一张 JPEG 的字节，吐一个**结构化结果**
    （标签 label、分数 score、是否拒识 abstained、模型版本 model.version、
      前二候选 top、可复算的度量 metrics、以及两句话：看到了什么 / 还不能确定什么）。
  · 反馈、重采集、人工纠正、高分误判对照等"系统行为"，在 vision_service.py 里。

★ 三条纪律（本文件从头到尾都在守）
---------------------------------------------------------------------------
1. **分数是"模型自评分"，不是现实正确率。**
   一个没经过校准（calibration）的分数，只在"同一模型内部排序"时有意义；
   把它写成"正确率 83%"是把估计说成精确。所以结果里恒带
   `score_kind="uncalibrated_model_score"` 与一句 `score_note`，
   前端要原样展示，绝不允许换算成"准确率/正确率"。

2. **不确定就说"还不确定"（拒识 abstain），不要硬猜一个标签。**
   当 top 分数低于阈值、或画面根本量不出来时，`abstained=True`、`label=None`，
   并给出 `abstain_reason`。宁可不给结论，也不给一个假装确定的结论。

3. **场景粗分类只是"粗类别"，永远不转成精确位置或人身安全判断。**
   `scene_coarse` 任务的标签只有 `bright / normal / dim / flat` 这几个**粗粒度**取值，
   结果里带 `limits` 说明它"不能用于判断精确位置或人身安全"。本文件不产出、
   也绝不计算任何经纬度、坐标、危险等级之类的字段。

关于"真实模型"与"教师基线 / 学生候选 / 静态标签"
---------------------------------------------------------------------------
课程要求："模型课提供真实失败样本与分数语义；教师基线与学生候选模型使用相同接口"，
并给了备用路径："学生模型未就绪时先调用教师真实基线；静态标签只能测试界面，
不计入真实推理证据"。所以这里用**同一套 predict() 接口**挂三种角色：

    teacher_baseline_v1   教师真实基线：真的从 JPEG 字节里量亮度/平坦度（img_quality）
    student_candidate_v1  学生候选模型：占位；未就绪时后端自动回退到教师基线
    static_labels_v1      静态标签：只用于界面联调，**不算一次真实推理**

"是不是一次真实推理"由 `evidence_kind` 表达：
    real_model      真的跑了模型（教师基线 / 已就绪的学生模型）
    static_ui_only  静态标签，仅界面测试，不进真实推理证据
"""

import math

try:                                        # 允许 `python backend/server.py` 与 `-m backend.server` 两种启动
    import img_quality
except ImportError:                          # pragma: no cover
    import os
    import sys
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import img_quality


__all__ = [
    "TASK_USABILITY", "TASK_SCENE", "TASKS", "MODELS",
    "ABSTAIN_BELOW", "HIGH_SCORE_AT",
    "predict", "describe", "model_info", "label_text", "labels_for",
]

# ---------------------------------------------------------------------------
# 任务与标签（标签集合固定，越界一律拒绝——不允许模型自己发明标签）
# ---------------------------------------------------------------------------
TASK_USABILITY = "image_usability"     # 共同保底任务：画面可用性 / 遮挡识别
TASK_SCENE = "scene_coarse"            # 拓展任务：场景粗分类（只到"粗类别"为止）

TASKS = {
    TASK_USABILITY: {
        "name": "画面可用性 / 遮挡识别",
        "labels": ["usable", "occluded"],
        "label_text": {"usable": "画面可用", "occluded": "画面不可用（疑似遮挡）"},
        "default_model": "teacher_baseline_v1",
        "note": "共同保底任务：只回答'能不能看清现场'，不回答'图里是什么'。",
    },
    TASK_SCENE: {
        "name": "场景粗分类（拓展）",
        "labels": ["bright", "normal", "dim", "flat"],
        "label_text": {"bright": "明亮开阔", "normal": "一般室内",
                       "dim": "昏暗", "flat": "几乎无纹理"},
        "default_model": "teacher_baseline_v1",
        "note": "拓展任务：只给粗粒度类别，绝不能当成精确位置或人身安全判断。",
    },
}

# ---------------------------------------------------------------------------
# 模型登记表（教师基线 / 学生候选 / 静态标签，共用同一个 predict 接口）
# ---------------------------------------------------------------------------
MODELS = {
    "teacher_baseline_v1": {
        "id": "teacher_baseline_v1",
        "version": "2026.11.08-baseline",
        "role": "teacher",
        "is_real_model": True,
        "tasks": [TASK_USABILITY, TASK_SCENE],
        "runtime_location": "本机后端进程 backend/（纯标准库解析 JPEG 的 DC 系数，CPU，不联网）",
        "description": "教师真实基线：从 JPEG 字节量亮度/平坦度，做可用性判定与粗场景分类；"
                       "分数为未校准的自评分。",
    },
    "student_candidate_v1": {
        "id": "student_candidate_v1",
        "version": "unset",
        "role": "student",
        # 学生候选模型尚未接入 → 不是真实模型，后端会自动回退到教师基线
        "is_real_model": False,
        "tasks": [TASK_USABILITY],
        "runtime_location": "未接入（接入后使用同一 predict() 接口替换教师基线）",
        "description": "学生候选模型占位：未就绪时后端自动回退到教师真实基线，"
                       "并在结果里标 requested_model / fallback_reason。",
    },
    "static_labels_v1": {
        "id": "static_labels_v1",
        "version": "static-ui-only",
        "role": "static",
        "is_real_model": False,
        "tasks": [TASK_USABILITY, TASK_SCENE],
        "runtime_location": "内置静态标签（只用于界面联调）",
        "description": "静态标签：只测试界面显示，不计入真实推理证据（evidence_kind=static_ui_only）。",
    },
}

# ---------------------------------------------------------------------------
# 阈值（集中放置，便于文档逐条引用）
# ---------------------------------------------------------------------------
ABSTAIN_BELOW = 0.55      # top 分数低于它 → 拒识（"还不确定"）
HIGH_SCORE_AT = 0.80      # 达到它才算"模型很有把握"——用于"高分误判"对照

_LOGISTIC_K = 1.6         # 可用性判定的软化系数（越大越"非黑即白"，越小越保守）


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def labels_for(task):
    return list(TASKS[task]["labels"])


def label_text(task, label):
    if label is None:
        return "（无结论）"
    return TASKS.get(task, {}).get("label_text", {}).get(label, label)


def _clamp(v, lo, hi):
    return lo if v < lo else (hi if v > hi else v)


def _sig(x):
    # 稳定版 sigmoid，避免 math.exp 溢出
    if x >= 0:
        return 1.0 / (1.0 + math.exp(-x))
    e = math.exp(x)
    return e / (1.0 + e)


def model_info(model_id):
    m = MODELS.get(model_id)
    if not m:
        return None
    return {
        "id": m["id"], "version": m["version"], "role": m["role"],
        "is_real_model": bool(m["is_real_model"]),
        "tasks": list(m["tasks"]),
        "runtime_location": m["runtime_location"],
        "description": m["description"],
    }


# ---------------------------------------------------------------------------
# 可用性判定：把连续指标软化成一个 0..1 的"可用概率"，再决定标签 / 拒识
# ---------------------------------------------------------------------------
def _usability_from_metrics(q):
    """返回 (label, score, top_list, abstained, abstain_reason, seen, uncertain)。"""
    if not q or not q.get("available"):
        reason = (q or {}).get("reason") or "画面质量无法测量"
        return (None, None, [], True,
                "画面无法测量（%s）" % reason,
                "暂时看不到可判断的画面",
                "这次连画面质量都量不出来，无法给出可用性结论。")

    mean = q.get("mean_luma")
    std = q.get("luma_std")
    if mean is None or std is None:
        return (None, None, [], True, "缺少亮度指标",
                "暂时看不到可判断的画面", "缺少亮度指标，无法判断。")

    dark_max = img_quality.DARK_LUMA_MAX
    flat_max = img_quality.FLAT_STD_MAX
    very_flat = img_quality.VERY_FLAT_STD

    # 归一化边距：亮度和纹理各贡献一半，>0 偏向"可用"，<0 偏向"不可用"
    margin = ((mean - dark_max) / float(dark_max)
              + (std - flat_max) / float(flat_max))
    usable_p = _clamp(_sig(_LOGISTIC_K * margin), 0.02, 0.98)

    # 硬规则覆盖：极平（几乎纯色）无论亮暗都不可用
    if std < very_flat:
        usable_p = 0.02
    # 又暗又平：典型遮挡
    elif mean < dark_max and std < flat_max:
        usable_p = min(usable_p, 0.08)

    occluded_p = 1.0 - usable_p
    if usable_p >= occluded_p:
        label, score = "usable", usable_p
    else:
        label, score = "occluded", occluded_p

    top = sorted(
        [{"label": "usable", "score": round(usable_p, 4)},
         {"label": "occluded", "score": round(occluded_p, 4)}],
        key=lambda x: x["score"], reverse=True)

    if label == "usable":
        seen = "画面可用：亮度 %.1f、块间标准差 %.1f，有正常的明暗结构" % (mean, std)
        uncertain = ("画面里具体有什么（是否有人、是什么物体）本模型不做识别；"
                     "当前分数 %.2f 只是模型自评分，未校准，不代表现实正确率。" % score)
    else:
        seen = "画面疑似被遮挡/不可用：亮度 %.1f、块间标准差 %.1f（偏低）" % (mean, std)
        uncertain = ("到底是镜头被挡住、镜头盖没摘、还是对着纯色表面——本模型只测亮度与纹理，"
                     "不识别遮挡物；分数 %.2f 未校准，不代表现实正确率。" % score)

    abstained = score < ABSTAIN_BELOW
    if abstained:
        reason = ("模型自评分 %.2f 低于拒识阈值 %.2f —— 画面处于'看不清但也不算完全遮挡'的"
                  "边界态，系统不硬给结论。" % (score, ABSTAIN_BELOW))
        # 边界态保留 top 候选，但 label 置空
        return (None, round(score, 4), top, True, reason,
                "暂时看不准（画面处于可用/不可用的边界）",
                "亮度/纹理都卡在阈值附近，无法确定到底能不能看清；建议重新采集一张再判断。")
    return (label, round(score, 4), top, False, None, seen, uncertain)


# ---------------------------------------------------------------------------
# 场景粗分类（拓展）：只给粗类别，绝不产出位置/安全字段
# ---------------------------------------------------------------------------
def _scene_from_metrics(q):
    if not q or not q.get("available"):
        reason = (q or {}).get("reason") or "画面质量无法测量"
        return (None, None, [], True, "画面无法测量（%s）" % reason,
                "暂时看不到可判断的画面", "无法给出场景粗分类。")

    mean = q.get("mean_luma")
    std = q.get("luma_std")
    if mean is None or std is None:
        return (None, None, [], True, "缺少亮度指标", "暂时看不到可判断的画面", "缺少亮度指标。")

    very_flat = img_quality.VERY_FLAT_STD
    if std < very_flat:
        label, score = "flat", 0.95
    elif mean >= 150:
        label, score = "bright", _clamp(0.6 + (mean - 150) / 255.0, 0.6, 0.95)
    elif mean < 50:
        label, score = "dim", _clamp(0.6 + (50 - mean) / 50.0, 0.6, 0.95)
    else:
        # 位于 50..150 中间：离边界越近越不确定
        dist = min(mean - 50, 150 - mean)
        label, score = "normal", _clamp(0.55 + dist / 100.0, 0.55, 0.9)

    # top：给主标签和一个"次选"，纯为解释用
    order = ["bright", "normal", "dim", "flat"]
    others = [x for x in order if x != label]
    second = "normal" if label != "normal" else "bright"
    top = sorted(
        [{"label": label, "score": round(score, 4)},
         {"label": second, "score": round(max(0.02, 1.0 - score), 4)}],
        key=lambda x: x["score"], reverse=True)

    seen = "场景粗分类：%s（平均亮度 %.1f，块间标准差 %.1f）" % (
        TASKS[TASK_SCENE]["label_text"][label], mean, std)
    uncertain = ("这只是**粗粒度场景类别**，不是精确位置，也不能用于人身安全判断；"
                 "分数 %.2f 未校准，不代表正确率。" % score)

    abstained = score < ABSTAIN_BELOW
    if abstained:
        reason = ("场景粗分类自评分 %.2f 低于拒识阈值 %.2f，处于类别边界，系统不硬给结论。"
                  % (score, ABSTAIN_BELOW))
        return (None, round(score, 4), top, True, reason,
                "暂时看不准属于哪一类场景",
                "画面亮度落在两个粗类别的交界处，建议换一个角度或重新采集。")
    return (label, round(score, 4), top, False, None, seen, uncertain)


# ---------------------------------------------------------------------------
# 对外主函数
# ---------------------------------------------------------------------------
def predict(jpeg_bytes, task=TASK_USABILITY, model_id=None):
    """对一张 JPEG 做一次结构化推理。

    返回 dict（字段见文件头）。永远不抛异常：量不出来就如实 abstain。
    """
    if task not in TASKS:
        raise ValueError("未知任务: %r（只支持 %s）" % (task, list(TASKS)))
    model_id = model_id or TASKS[task]["default_model"]
    requested_model = model_id
    fallback_reason = None

    mdef = MODELS.get(model_id)
    if mdef is None:
        raise ValueError("未知模型: %r" % (model_id,))

    # 学生候选未就绪 → 回退教师基线（备用路径，必须留痕）
    if mdef["role"] == "student" and not mdef["is_real_model"]:
        fallback_reason = ("学生候选模型 %s 尚未接入（version=%s），按备用路径回退到教师真实基线"
                           % (model_id, mdef["version"]))
        model_id = TASKS[task]["default_model"]
        mdef = MODELS[model_id]

    # 静态标签：只测界面，不算真实推理
    if mdef["role"] == "static":
        q = img_quality.analyze_jpeg(jpeg_bytes)
        label = "usable" if task == TASK_USABILITY else "normal"
        return {
            "task": task,
            "task_name": TASKS[task]["name"],
            "model": model_info(model_id),
            "requested_model": requested_model,
            "fallback_reason": fallback_reason,
            "labels": labels_for(task),
            "label": label,
            "label_text": label_text(task, label),
            "score": 0.99,
            "score_kind": "static_ui_only",
            "score_note": "静态标签：只用于界面联调，不是一次真实推理，不代表任何正确率。",
            "abstained": False,
            "abstain_reason": None,
            "top": [{"label": label, "score": 0.99}],
            "thresholds": {"abstain_below": ABSTAIN_BELOW, "high_score_at": HIGH_SCORE_AT},
            "evidence_kind": "static_ui_only",
            "input": _input_fingerprint(jpeg_bytes, q),
            "metrics": _metrics_subset(q),
            "seen": "（静态标签）界面演示：%s" % label_text(task, label),
            "uncertain": "静态标签没有任何真实推理依据，只用于测试界面。",
            "limits": _limits(task),
            "explain": "（静态标签联调）本次不是真实推理，结果不计入真实推理证据。",
        }

    # 真实模型：教师基线（或已就绪的学生模型）
    q = img_quality.analyze_jpeg(jpeg_bytes)
    if task == TASK_USABILITY:
        label, score, top, abstained, reason, seen, uncertain = _usability_from_metrics(q)
    else:
        label, score, top, abstained, reason, seen, uncertain = _scene_from_metrics(q)

    result = {
        "task": task,
        "task_name": TASKS[task]["name"],
        "model": model_info(model_id),
        "requested_model": requested_model,
        "fallback_reason": fallback_reason,
        "labels": labels_for(task),
        "label": label,
        "label_text": label_text(task, label),
        "score": score,
        "score_kind": "uncalibrated_model_score",
        "score_note": "这是模型自评分，未经校准，只在同一模型内部可比较，不等于现实正确率。",
        "abstained": bool(abstained),
        "abstain_reason": reason,
        "top": top,
        "thresholds": {"abstain_below": ABSTAIN_BELOW, "high_score_at": HIGH_SCORE_AT},
        "evidence_kind": "real_model",
        "input": _input_fingerprint(jpeg_bytes, q),
        "metrics": _metrics_subset(q),
        "seen": seen,
        "uncertain": uncertain,
        "limits": _limits(task),
    }
    result["explain"] = describe(result)
    return result


def _input_fingerprint(jpeg_bytes, q):
    import hashlib
    return {
        "sha256": hashlib.sha256(jpeg_bytes or b"").hexdigest(),
        "byte_len": len(jpeg_bytes or b""),
        "width": (q or {}).get("width"),
        "height": (q or {}).get("height"),
        "available": bool((q or {}).get("available")),
    }


def _metrics_subset(q):
    if not q:
        return {}
    keys = ("available", "reason", "width", "height", "subsampling",
            "mean_luma", "luma_std", "dark_ratio", "bright_ratio",
            "sample_mcus", "total_mcus", "sampled_rows_pct")
    return {k: q.get(k) for k in keys}


def _limits(task):
    if task == TASK_SCENE:
        return "场景粗分类只给粗粒度类别，不能用于判断精确位置或人身安全。"
    return "只测画面亮度与纹理，不识别画面里的物体/人物，也不判断是否有人身危险。"


def describe(result):
    """把结构化的结果变成一句人能读懂的话（界面直接展示，不再自己编文案）。"""
    if not result:
        return "没有推理结果。"
    task = result.get("task")
    if result.get("abstained"):
        return ("模型未能给出确定结论：%s。看到的是：%s；还不能确定：%s"
                % (result.get("abstain_reason") or "分数不足",
                   result.get("seen") or "—", result.get("uncertain") or "—"))
    head = "模型判断为「%s」" % (result.get("label_text") or result.get("label"))
    parts = [head]
    if task == TASK_SCENE:
        parts.append("（%s）" % _limits(task))
    else:
        parts.append("。看到了：%s。还不能确定：%s" % (
            result.get("seen") or "—", result.get("uncertain") or "—"))
    return "".join(parts)
