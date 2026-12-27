"""连续二维情绪动力学引擎（Valence-Arousal / Russell Circumplex）。

通过纯确定性公式维护角色的连续情绪向量：
- `valence ∈ [-1.0, 1.0]`：效价（消极 ↔ 积极）
- `arousal ∈ [0.0, 1.0]`：唤醒度（平静/困倦 ↔ 兴奋/激动）

每轮动作执行后按「性格基线稳态回拉 + 生理压力 + 动作冲击 + 社交关系增量」平滑演化，
再映射回标准离散 `mood` 标签，既消除情绪瞬间跳变，又保持与前端/配置完全兼容（零额外 LLM 调用）。
"""

from __future__ import annotations

from typing import Any

# 离散情绪标签对应的典型 (valence, arousal) 锚点
_MOOD_ANCHORS: dict[str, tuple[float, float]] = {
    "excited": (0.78, 0.85),
    "proud": (0.70, 0.65),
    "happy": (0.62, 0.55),
    "surprised": (0.25, 0.85),
    "calm": (0.10, 0.30),
    "bored": (-0.18, 0.18),
    "tired": (-0.25, 0.12),
    "sad": (-0.60, 0.25),
    "anxious": (-0.48, 0.72),
    "angry": (-0.75, 0.85),
}

# 动作完成后的情绪微冲击 (delta_valence, delta_arousal)
_ACTION_IMPULSE: dict[str, tuple[float, float]] = {
    "sleep": (0.18, -0.25),
    "relax": (0.14, -0.15),
    "eat": (0.15, 0.05),
    "eat_at_home": (0.12, 0.02),
    "read_book": (0.08, -0.08),
    "study": (0.04, 0.06),
    "work_parttime_cafe": (0.02, 0.08),
    "work_parttime_store": (0.01, 0.06),
    "chat_with": (0.12, 0.14),
    "group_activity": (0.18, 0.22),
    "move": (0.02, 0.06),
    "wait": (-0.03, -0.05),
}

_POSITIVE_TRAITS = ("开朗", "乐观", "活泼", "热情", "阳光", "温暖", "友善")
_ENERGETIC_TRAITS = ("活泼", "热情", "元气", "健谈", "好奇", "冲动")
_CALM_TRAITS = ("内向", "安静", "冷静", "沉稳", "温柔", "细腻")
_MELANCHOLIC_TRAITS = ("敏感", "多愁", "忧郁", "社恐", "害羞", "挑剔")


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def personality_baseline(traits: dict[str, Any] | None) -> tuple[float, float]:
    """根据角色性格特征推导情绪稳态基线 `(valence, arousal)`。"""
    raw = (traits or {}).get("personality", [])
    tokens = raw if isinstance(raw, list) else [str(raw)]
    joined = " ".join(str(t) for t in tokens)

    valence = 0.08
    arousal = 0.35
    if any(k in joined for k in _POSITIVE_TRAITS):
        valence += 0.16
    if any(k in joined for k in _MELANCHOLIC_TRAITS):
        valence -= 0.12
    if any(k in joined for k in _ENERGETIC_TRAITS):
        arousal += 0.14
    if any(k in joined for k in _CALM_TRAITS):
        arousal -= 0.08
    return round(_clamp(valence, -0.4, 0.45), 3), round(_clamp(arousal, 0.15, 0.65), 3)


def mood_to_vector(mood: str | None) -> tuple[float, float]:
    """将离散 mood 字符串转为初始 `(valence, arousal)` 向量。"""
    key = (mood or "calm").strip().lower()
    return _MOOD_ANCHORS.get(key, (0.10, 0.30))


def vector_to_mood(valence: float, arousal: float) -> str:
    """将连续二维情绪向量映射回标准离散 mood 标签。"""
    v = _clamp(valence, -1.0, 1.0)
    a = _clamp(arousal, 0.0, 1.0)

    if v >= 0.55 and a >= 0.68:
        return "excited"
    if v >= 0.50 and a >= 0.50:
        return "proud" if v >= 0.68 and a < 0.68 else "happy"
    if v >= 0.30:
        return "happy"
    if v <= -0.55 and a >= 0.65:
        return "angry"
    if v <= -0.35 and a >= 0.55:
        return "anxious"
    if v <= -0.40:
        return "sad"
    if a <= 0.18 and v <= -0.10:
        return "tired"
    if -0.25 <= v <= -0.08 and a <= 0.28:
        return "bored"
    if a >= 0.78 and abs(v) < 0.35:
        return "surprised"
    return "calm"


def evolve_emotion(
    valence: float,
    arousal: float,
    *,
    baseline: tuple[float, float] = (0.08, 0.35),
    action_id: str | None = None,
    stamina: int = 80,
    satiety: int = 60,
    relation_delta: int = 0,
    discrepancy_severity: float = 0.0,
    decay: float = 0.22,
) -> tuple[float, float, str]:
    """按稳态回拉 + 生理状态 + 动作/社交事件 + 预期偏差演化情绪向量，返回 `(new_v, new_a, mood)`。"""
    base_v, base_a = baseline
    # 1. 情绪惯性与稳态回拉：每次向性格基线收敛 decay 比例
    next_v = valence + (base_v - valence) * decay
    next_a = arousal + (base_a - arousal) * decay

    # 2. 动作冲击
    if action_id and action_id in _ACTION_IMPULSE:
        dv, da = _ACTION_IMPULSE[action_id]
        next_v += dv
        next_a += da

    # 3. 生理压力（低体力导致困倦低落，低饱腹感引发烦躁）
    if stamina <= 20:
        next_v -= 0.18
        next_a -= 0.22
    elif stamina <= 35:
        next_v -= 0.06
        next_a -= 0.10

    if satiety <= 20:
        next_v -= 0.16
        next_a += 0.08
    elif satiety <= 35:
        next_v -= 0.05

    # 4. 社交关系增量冲击（±10 映射至约 ±0.28 效价）
    if relation_delta != 0:
        next_v += _clamp(relation_delta * 0.028, -0.35, 0.35)
        next_a += min(0.20, abs(relation_delta) * 0.02)

    # 5. PIANO Action Awareness 预期偏差冲击（扑空/吃闭门羹/交易失败带来的轻微失落与波澜）
    if discrepancy_severity > 0:
        sev = _clamp(discrepancy_severity, 0.0, 1.0)
        next_v -= round(sev * 0.20, 3)
        next_a += round(sev * 0.12, 3)

    final_v = round(_clamp(next_v, -1.0, 1.0), 3)
    final_a = round(_clamp(next_a, 0.0, 1.0), 3)
    return final_v, final_a, vector_to_mood(final_v, final_a)


def describe_emotion(valence: float, arousal: float) -> str:
    """将连续情绪向量转为自然语言心境描述（避免向 LLM 暴露裸浮点）。"""
    mood = vector_to_mood(valence, arousal)
    labels = {
        "excited": "心情雀跃、充满干劲",
        "proud": "心里很有成就感、状态舒展",
        "happy": "心情明朗愉悦",
        "surprised": "有点意外、精神一振",
        "calm": "心境平和放松",
        "bored": "略显无聊、提不起劲",
        "tired": "有些疲惫倦怠",
        "sad": "情绪偏低落、有些沉默",
        "anxious": "略微焦躁不安",
        "angry": "心里带着火气、不太痛快",
    }
    return labels.get(mood, "心境平和")
