"""角色决策上下文格式化、Schema 契约与慢变量成长拼装（自 tick.py 抽离）。"""

from __future__ import annotations

import json
from typing import Any

from structlog import get_logger

from src.actions import Action
from src.core.character.perception import _DECISION_ITEM_MAX_CHARS, _world_hour
from src.runtime import get_scene_loader

logger = get_logger(__name__)

# LLM 动态耗时的绝对上限（虚拟分钟）。实际生效仍受 Action.allow_dynamic_duration
# 门控，但 schema 层不设上限会放行 10^9 级极端值
_MAX_DYNAMIC_DURATION = 480

_ACTIVITY_LABELS = {
    "sleeping": "睡眠",
    "drowsy": "低耗（准备入睡）",
    "active": "活跃",
    "peak": "高峰",
}

_PLAN_TYPE_LABEL = {"long_term": "长期", "short_term": "短期", "daily": "今日"}


def _resolve_action_id(raw_action: Any, candidates: list[Action]) -> str:
    """LLM 返回 action 的落地规则：放行 use_tool 保留字，其余非法值回退 wait。"""
    action_id = raw_action.strip() if isinstance(raw_action, str) else "wait"
    if not action_id:
        action_id = "wait"
    if action_id == "use_tool":
        return action_id
    valid_action_ids = [a.id for a in candidates]
    if action_id not in valid_action_ids:
        logger.warning("invalid_action", action=action_id, fallback="wait")
        if "wait" in valid_action_ids:
            return "wait"
        return valid_action_ids[0] if valid_action_ids else "wait"
    return action_id


def _clamp_dynamic_duration(raw: Any) -> int | None:
    """钳制 LLM 返回的动态耗时：非法值归 None，合法值收敛到 [1, _MAX_DYNAMIC_DURATION]。"""
    try:
        value = int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None
    if value is None:
        return None
    return max(1, min(_MAX_DYNAMIC_DURATION, value))


def _action_param_hint(action: Action) -> str:
    """从 params_schema 提取必填参数提示，保证参数契约注入决策 Prompt。"""
    schema = action.params_schema
    if not schema:
        return ""
    required = schema.get("required") or []
    props = schema.get("properties") or {}
    parts: list[str] = []
    for name in required:
        prop = props.get(name)
        desc = str(prop.get("description", "") or "") if isinstance(prop, dict) else ""
        parts.append(f"{name}（{desc}）" if desc else name)
    if not parts:
        return ""
    return f"；需在 params 填写: {'、'.join(parts)}"


def _schema_example(schema: dict[str, Any]) -> str:
    """从决策 JSON Schema 生成输出格式示例，保证模板与 Schema 单一真相源。"""

    def example(prop: dict[str, Any]) -> Any:
        t = prop.get("type")
        if t == "string":
            desc = str(prop.get("description", "")).strip()
            enum = prop.get("enum")
            return f"<{enum[0]}|...>" if enum else f"<{desc}>" if desc else "<字符串>"
        if t == "integer":
            return 0
        if t == "number":
            return 0
        if t == "boolean":
            return False
        if t == "array":
            items = prop.get("items", {})
            return [example(items)] if items else []
        if t == "object":
            return {k: example(v) for k, v in prop.get("properties", {}).items()}
        return None

    stub = {k: example(v) for k, v in schema.get("properties", {}).items()}
    return json.dumps(stub, ensure_ascii=False)


def _build_schedule_text(character: Any, world: dict[str, Any]) -> str:
    """作息节奏文本（ScheduleSystem 桥接）：时段档位 + 睡眠约束提示。"""
    import src.core.character.tick as tick_mod

    system = tick_mod.get_schedule_system()
    if system is None:
        return "（无作息档案）"
    traits = character.traits or {}
    schedule_name = system.get_schedule_from_traits(traits)
    hour = _world_hour(world)
    level = str(system.get_activity_level(schedule_name, hour))
    label = _ACTIVITY_LABELS.get(level, level)
    text = f"当前为「{label}」时段"
    if system.is_sleeping(schedule_name, hour):
        text += "（睡眠时间：应休息/睡眠，不宜外出或社交）"
    return text


def format_personality_with_growth(traits: dict[str, Any] | None, *, sep: str = "、") -> str:
    """合并不可变核心性格 `personality`、反同质化边界（dislikes/social_boundaries）与慢变量成长标签。"""
    t = traits if isinstance(traits, dict) else {}
    raw_core = t.get("personality", [])
    core_list = [str(x).strip() for x in raw_core if str(x).strip()] if isinstance(raw_core, list) else [str(raw_core)]
    core_text = sep.join(core_list) if core_list else "无"

    notes: list[str] = []
    raw_evolved = t.get("evolved_traits", [])
    evolved = (
        [str(x).strip() for x in raw_evolved if isinstance(x, str) and x.strip()][:3]
        if isinstance(raw_evolved, list)
        else []
    )
    if evolved:
        notes.append(f"近期成长：{'；'.join(evolved)}")

    raw_dislikes = t.get("dislikes", [])
    dislikes = (
        [str(x).strip() for x in raw_dislikes if isinstance(x, str) and x.strip()][:4]
        if isinstance(raw_dislikes, list)
        else []
    )
    if dislikes:
        notes.append(f"不喜欢：{'、'.join(dislikes)}")

    raw_boundaries = t.get("social_boundaries", [])
    boundaries = (
        [str(x).strip() for x in raw_boundaries if isinstance(x, str) and x.strip()][:3]
        if isinstance(raw_boundaries, list)
        else [str(raw_boundaries).strip()]
        if isinstance(raw_boundaries, str) and raw_boundaries.strip()
        else []
    )
    if boundaries:
        notes.append(f"社交底线：{'；'.join(boundaries)}")

    if notes:
        return f"{core_text}（{' | '.join(notes)}）"
    return core_text


def format_recent_actions_text(recent_actions: list[dict[str, Any]]) -> str:
    """格式化近期已执行动作并生成反重复多样性软提示（忽略 sleep/wait）。"""
    if not recent_actions:
        return "（暂无近期动作记录）"
    # recent_actions 为时间倒序（索引 0 为最近一次），展示时按时间正序更符合直觉
    ordered = list(reversed(recent_actions[:5]))
    trail = " → ".join(
        f"{item.get('action_name') or item.get('action_id') or '活动'}"
        + (f"@{item['location']}" if item.get("location") else "")
        for item in ordered
    )
    latest_id = str(recent_actions[0].get("action_id") or "")
    latest_name = str(recent_actions[0].get("action_name") or latest_id)
    streak = 0
    if latest_id and latest_id not in ("sleep", "wait"):
        for item in recent_actions:
            if str(item.get("action_id") or "") == latest_id:
                streak += 1
            else:
                break
    if streak >= 2:
        return (
            f"{trail}\n"
            f"（多样性提示：你已连续 {streak} 次执行「{latest_name}」，"
            "若身体状态允许，优先考虑换个场景、参与小镇进行中事件或与身边人互动，避免陷入单调重复）"
        )
    return trail


def build_decision_schema() -> dict[str, Any]:
    """构造 Character Tick 结构化决策 JSON Schema。"""
    return {
        "type": "object",
        "properties": {
            "action": {"type": "string"},
            "reason": {"type": "string"},
            "params": {"type": "object"},
            "duration": {"type": "integer"},
            "proactiveShareIntent": {"type": "boolean"},
            "planChanges": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "planId": {"type": "string"},
                        "action": {"type": "string"},
                        "progress": {"type": "integer"},
                    },
                },
            },
            "createPlanChanges": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "description": {"type": "string"},
                        "reason": {"type": "string"},
                        "type": {"type": "string", "enum": ["long_term", "short_term", "daily"]},
                        "priority": {"type": "integer"},
                        "deadline": {"type": "string"},
                    },
                    "required": ["title"],
                },
            },
        },
        "required": ["action", "reason"],
    }


def format_decision_sections(
    *,
    character: Any,
    state: dict[str, Any],
    world: dict[str, Any],
    context: dict[str, Any],
    candidates: list[Action],
) -> dict[str, str]:
    """将感知上下文与候选列表格式化为 decision.yaml 所需各段落文本。"""
    candidates_text = "\n".join(
        f"- {a.id}: {a.name}（耗时{a.duration_minutes}分钟，体力消耗{a.energy_cost}）{_action_param_hint(a)}"
        for a in candidates
    )

    from src.core.clock import format_memory_time_tag

    memories = (context.get("memories") or [])[:10]
    memory_lines: list[str] = []
    for m in memories:
        if isinstance(m, dict):
            ts_tag = format_memory_time_tag(m.get("timestamp"), include_time=True)
            memory_lines.append(f"{ts_tag}{m.get('content', str(m))}"[:_DECISION_ITEM_MAX_CHARS])
        else:
            memory_lines.append(str(m)[:_DECISION_ITEM_MAX_CHARS])
    memories_text = "\n".join(memory_lines) if memory_lines else "暂无相关记忆"

    plan_lines = []
    for p in (context.get("plans") or [])[:6]:
        type_label = _PLAN_TYPE_LABEL.get(p.type, p.type)
        deadline_tag = f"，截止 {p.deadline:%m-%d}" if p.deadline else ""
        plan_lines.append(
            f"- [{type_label}] {p.title}（ID: {p.id}，进度{p.progress}%，优先级{p.priority}{deadline_tag}）"
        )
    plans_text = "\n".join(plan_lines) if plan_lines else "暂无计划"

    schedule_text = _build_schedule_text(character, world)

    nearby = context.get("nearby_characters") or []
    if nearby:
        nearby_lines = []
        for n in nearby:
            action_desc = f"，正在{n['current_action']}" if n.get("current_action") else ""
            nearby_lines.append(
                f"- {n['name']}（ID: {n['id']}）| 性格: {n['personality']} | "
                f"关系: {n['relationship_type']}（强度 {n['strength']}）| "
                f"情绪: {n.get('mood') or '未知'}{action_desc}"
            )
        nearby_text = "\n".join(nearby_lines)
    else:
        nearby_text = "（当前场景没有其他角色）"

    scenes_text = "（场景信息不可用）"
    scene_loader = get_scene_loader()
    if scene_loader is not None:
        scene = scene_loader.get_scene(str(state.get("location") or ""))
        if scene is not None:
            open_hours = f"{scene.open_hours[0]}:00-{scene.open_hours[1]}:00"
            activities_text = "、".join(scene.activities) if scene.activities else "无"
            scenes_text = f"{scene.name}（容量{scene.capacity}人，开放{open_hours}，可做：{activities_text}）"
    gravity_hints = str(context.get("scene_gravity_hints") or "").strip()
    if gravity_hints:
        scenes_text = f"{scenes_text}\n{gravity_hints}" if scenes_text != "（场景信息不可用）" else gravity_hints

    recent_actions_text = format_recent_actions_text(context.get("recent_actions") or [])

    return {
        "candidates": candidates_text,
        "memories": memories_text,
        "plans": plans_text,
        "schedule": schedule_text,
        "nearby_characters": nearby_text,
        "scenes": scenes_text,
        "recent_actions": recent_actions_text,
    }
