"""角色行为记忆叙事与显著性门禁管道（自 tick.py 抽离）。"""

from __future__ import annotations

from typing import Any

from src.actions import DecisionResult
from src.config import settings

_NARRATIVE_SKELETONS: dict[str, str] = {
    "move": "{name}动身前往{location}。{reason}",
    "chat_with": "{name}在{location}和人聊了会儿天。{reason}",
    "group_activity": "{name}在{location}参加了一次小聚。{reason}",
    "eat": "{name}在{location}吃了点东西。{reason}",
    "eat_at_home": "{name}在家简单吃了顿饭。{reason}",
    "sleep": "{name}在{location}睡了一觉。{reason}",
    "relax": "{name}在{location}放松了一会儿。{reason}",
    "read_book": "{name}在{location}静静看了会儿书。{reason}",
    "use_phone": "{name}在{location}刷了会儿手机。{reason}",
    "charge_phone": "{name}在家给手机充了电。{reason}",
    "work_parttime_cafe": "{name}在咖啡店认真打工。{reason}",
    "work_parttime_store": "{name}在便利店值班打工。{reason}",
    "study": "{name}在{location}专注学习。{reason}",
    "wait": "{name}在{location}发了会儿呆。{reason}",
}

_EMOTION_KEYWORDS: tuple[str, ...] = ("开心", "兴奋", "生气", "难过", "惊讶")


def build_memory_content(
    character_name: str,
    state: dict[str, Any],
    decision: DecisionResult,
    *,
    discrepancies: list[dict[str, Any]] | None = None,
) -> str:
    """按动作类别生成差异化叙事骨架；若存在 PIANO 预期偏差则融入受阻/扑空反馈。"""
    location = state.get("location") or "路上"
    action = decision.action
    reason = (decision.reason or "").strip().rstrip("。.")
    skeleton = _NARRATIVE_SKELETONS.get(action)
    if skeleton:
        base = skeleton.format(name=character_name, location=location, reason=reason)
    elif reason:
        base = f"{character_name}在{location}{action}。起因是：{reason}"
    else:
        base = f"{character_name}在{location}{action}。"

    if discrepancies:
        notes = [str(d.get("detail") or "").strip().rstrip("。.") for d in discrepancies if d.get("detail")]
        if notes:
            joined = "；".join(dict.fromkeys(notes))[:140]
            base = f"{base.rstrip('。')}。但事与愿违：{joined}，心里略感遗憾。"
    return base


def compute_action_importance(
    decision: DecisionResult,
    *,
    discrepancies: list[dict[str, Any]] | None = None,
) -> int:
    """根据动作基础重要度、情绪关键词与预期偏差推导记忆重要度（1-10）。"""
    base_importance = settings.action_base_importance.get(decision.action, 5)
    reason_lower = (decision.reason or "").lower()
    if any(kw in reason_lower for kw in _EMOTION_KEYWORDS):
        boosted = min(
            settings.memory_emotion_boost_max_total,
            base_importance + settings.action_emotion_importance_boost,
        )
        base_importance = max(base_importance, boosted)
    if discrepancies:
        # 行动受阻/扑空属于高信息量经验（PIANO Action Awareness），至少提升至 6 分便于下轮规避或向好友吐槽
        base_importance = max(base_importance + 1, 6)
        base_importance = min(base_importance, 8)
    return max(1, min(10, base_importance))


def should_persist_memory(decision: DecisionResult, context: dict[str, Any], importance: int) -> bool:
    """记忆写入显著性门禁：满足重要度达标、存在预期偏差、同场景社交或位置迁移之一才落库。"""
    if not settings.memory_write_gate_enabled:
        return True
    if context.get("action_discrepancies"):
        return True
    if importance >= settings.memory_write_min_importance:
        return True
    if context.get("nearby_characters"):
        return True
    old_location = context["state"].get("location")
    new_location = (context.get("post_state") or {}).get("location")
    return bool(new_location and old_location != new_location)
