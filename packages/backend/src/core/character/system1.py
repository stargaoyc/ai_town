"""System 1 确定性快路径与动作耗时门控。

在唤醒 LLM（System 2）前进行低成本判断：
1. 若角色正在执行未结束的动作且无高优先级中断，跳过本轮决策（skip_busy）。
2. 若命中硬生理稳态或深夜入睡条件，直接产出确定性决策（system1），节省 LLM 调用。
3. 其余情境交由 System 2（LLM 规划与 ReAct）处理。
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel

from src.actions import Action, DecisionResult
from src.config import settings
from src.core.clock import is_action_active


class DecisionPath(StrEnum):
    """决策分流路径"""

    SKIP_BUSY = "skip_busy"
    SYSTEM1 = "system1"
    SYSTEM2 = "system2"


class FastPathOutcome(BaseModel):
    """System 1 评估结果"""

    path: DecisionPath
    decision: DecisionResult | None = None
    reason: str = ""


# 硬生理阈值：跌破阈值时无需消耗 LLM 推理即可直接进入稳态恢复
_CRITICAL_STAMINA = 15
_SLEEP_STAMINA_CEILING = 85
_CRITICAL_SATIETY = 15
_CRITICAL_BATTERY = 10


def _pick_candidate(candidates: list[Action], *preferred_ids: str) -> Action | None:
    """按优先级从候选集中选取首个可用 Action。"""
    by_id = {a.id: a for a in candidates}
    for action_id in preferred_ids:
        if action_id in by_id:
            return by_id[action_id]
    return None


def _safe_stat(state: dict[str, Any], key: str, default: int = 50) -> int:
    """安全解析状态数值，避免 None、空串或浮点字符串误触生理危机或抛异常。"""
    raw = state.get(key)
    if raw is None or isinstance(raw, bool):
        return default
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float):
        return int(raw)
    try:
        text = (raw.decode("utf-8") if isinstance(raw, bytes | bytearray) else str(raw)).strip().strip('"')
        return int(float(text)) if text else default
    except (TypeError, ValueError, UnicodeDecodeError):
        return default


def has_physiological_emergency(state: dict[str, Any]) -> bool:
    """是否存在需要立即打断当前动作的生理危机。"""
    stamina = _safe_stat(state, "stamina", 50)
    satiety = _safe_stat(state, "satiety", 50)
    return stamina <= _CRITICAL_STAMINA or satiety <= _CRITICAL_SATIETY


def evaluate_fast_path(
    *,
    state: dict[str, Any],
    candidates: list[Action],
    world_now: datetime | None,
    is_sleeping_hour: bool = False,
    has_interrupt: bool = False,
) -> FastPathOutcome:
    """评估是否可跳过决策或走 System 1 确定性快路径。

    Args:
        state: 角色当前状态字典
        candidates: 已通过前置条件与场景过滤的候选 Action
        world_now: 当前虚拟世界时间
        is_sleeping_hour: 当前虚拟小时是否处于角色作息睡眠窗口
        has_interrupt: 是否存在需要唤醒 System 2 的高优先级中断（待回复对话、外部强制触发等）
    """
    current_action = state.get("current_action")
    action_id = current_action.get("action_id") if isinstance(current_action, dict) else None
    emergency = has_physiological_emergency(state)

    # 1. 进行中动作门控：遵守虚拟动作耗时，不频繁覆写未完成动作
    # wait 动作允许被随时打断；生理危机与外部中断优先抢占
    if (
        settings.action_duration_guard_enabled
        and not has_interrupt
        and not emergency
        and action_id != "wait"
        and is_action_active(current_action if isinstance(current_action, dict) else None, world_now)
    ):
        return FastPathOutcome(
            path=DecisionPath.SKIP_BUSY,
            reason=f"action_in_progress:{action_id}",
        )

    if not settings.system1_enabled or has_interrupt:
        return FastPathOutcome(path=DecisionPath.SYSTEM2, reason="interrupt_or_system1_disabled")

    stamina = _safe_stat(state, "stamina", 50)
    satiety = _safe_stat(state, "satiety", 50)
    battery = _safe_stat(state, "phone_battery", 50)

    # 2. 极端疲劳：优先睡眠，非居住场景就地休息
    if stamina <= _CRITICAL_STAMINA:
        picked = _pick_candidate(candidates, "sleep", "relax")
        if picked is not None:
            return FastPathOutcome(
                path=DecisionPath.SYSTEM1,
                decision=DecisionResult(
                    action=picked.id,
                    reason="实在太累了，先好好休息恢复体力",
                    duration=picked.duration_minutes,
                ),
                reason="critical_stamina",
            )

    # 3. 极端饥饿：在家优先在家吃，外出且余额充足则就餐
    if satiety <= _CRITICAL_SATIETY:
        picked = _pick_candidate(candidates, "eat_at_home", "eat")
        if picked is not None:
            return FastPathOutcome(
                path=DecisionPath.SYSTEM1,
                decision=DecisionResult(
                    action=picked.id,
                    reason="肚子饿得不行了，赶紧吃点东西",
                    duration=picked.duration_minutes,
                ),
                reason="critical_satiety",
            )

    # 4. 手机电量告急：在家直接充电
    if battery <= _CRITICAL_BATTERY:
        picked = _pick_candidate(candidates, "charge_phone")
        if picked is not None:
            return FastPathOutcome(
                path=DecisionPath.SYSTEM1,
                decision=DecisionResult(
                    action=picked.id,
                    reason="手机快没电了，赶紧充一会儿电",
                    duration=picked.duration_minutes,
                ),
                reason="critical_battery",
            )

    # 5. 作息睡眠时段且已在居住场景且体力未满：直接入睡
    if is_sleeping_hour and stamina < _SLEEP_STAMINA_CEILING:
        picked = _pick_candidate(candidates, "sleep")
        if picked is not None:
            return FastPathOutcome(
                path=DecisionPath.SYSTEM1,
                decision=DecisionResult(
                    action=picked.id,
                    reason="夜深了，按时休息准备明天",
                    duration=picked.duration_minutes,
                ),
                reason="scheduled_sleep",
            )

    return FastPathOutcome(path=DecisionPath.SYSTEM2, reason="requires_llm_reasoning")
