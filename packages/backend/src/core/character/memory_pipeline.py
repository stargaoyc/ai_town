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


def build_memory_content(character_name: str, state: dict[str, Any], decision: DecisionResult) -> str:
    """按动作类别生成差异化叙事骨架，提升记忆向量的语义区分度。"""
    location = state.get("location") or "路上"
    action = decision.action
    reason = (decision.reason or "").strip().rstrip("。.")
    skeleton = _NARRATIVE_SKELETONS.get(action)
    if skeleton:
        return skeleton.format(name=character_name, location=location, reason=reason)
    if reason:
        return f"{character_name}在{location}{action}。起因是：{reason}"
    return f"{character_name}在{location}{action}。"


def compute_action_importance(decision: DecisionResult) -> int:
    """根据动作基础重要度与理由中的情绪关键词推导记忆重要度（1-10）。"""
    base_importance = settings.action_base_importance.get(decision.action, 5)
    reason_lower = (decision.reason or "").lower()
    if any(kw in reason_lower for kw in _EMOTION_KEYWORDS):
        boosted = min(
            settings.memory_emotion_boost_max_total,
            base_importance + settings.action_emotion_importance_boost,
        )
        base_importance = max(base_importance, boosted)
    return max(1, min(10, base_importance))


def should_persist_memory(decision: DecisionResult, context: dict[str, Any], importance: int) -> bool:
    """记忆写入显著性门禁：满足重要度达标、同场景社交或位置迁移之一才落库。"""
    if not settings.memory_write_gate_enabled:
        return True
    if importance >= settings.memory_write_min_importance:
        return True
    if context.get("nearby_characters"):
        return True
    old_location = context["state"].get("location")
    new_location = (context.get("post_state") or {}).get("location")
    return bool(new_location and old_location != new_location)
