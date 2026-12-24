"""事件驱动精确唤醒调度队列（Event-Driven Wakeup）。

基于 Redis ZSet `char:wakeup:schedule`（member=character_id, score=next_wakeup_unix_ts）：
- 角色执行完长耗时动作后，按虚拟时长换算真实唤醒时刻写入 ZSet；
- 收到外部中断（用户消息、寄礼物、广场公告、待回复社交对话）时将 score 置 0 立即唤醒；
- `character_tick_loop` 每轮仅唤醒已到期或尚未注册的角色，避免未到期角色反复空转读写 Redis/PG。
"""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any
from uuid import UUID

from structlog import get_logger

from src.config import settings
from src.core.clock import virtual_minutes_to_real_seconds

logger = get_logger(__name__)

WAKEUP_SCHEDULE_KEY = "char:wakeup:schedule"
# 兜底最长休眠窗口（真实秒）：即便虚拟时钟倍率变化，最晚也在该窗口内重新校验一次
_MAX_WAKEUP_DELAY_SECONDS = 300.0


async def schedule_character_wakeup(
    redis: Any | None,
    character_id: UUID | str,
    *,
    duration_minutes: int,
    clock_multiplier: float | None = None,
    now_ts: float | None = None,
) -> float | None:
    """按动作虚拟耗时换算真实唤醒时刻并登记至 Redis ZSet。"""
    if redis is None or not settings.event_driven_wakeup_enabled:
        return None
    if not hasattr(redis, "zadd"):
        return None
    base_ts = time.time() if now_ts is None else now_ts
    real_seconds = virtual_minutes_to_real_seconds(max(0, duration_minutes), clock_multiplier=clock_multiplier)
    clamped_delay = min(max(0.0, real_seconds), _MAX_WAKEUP_DELAY_SECONDS)
    wakeup_at = base_ts + clamped_delay
    try:
        await redis.zadd(WAKEUP_SCHEDULE_KEY, {str(character_id): wakeup_at})
    except Exception as exc:
        logger.debug("wakeup_schedule_write_failed", character_id=str(character_id), error=str(exc))
        return None
    return wakeup_at


async def trigger_immediate_wakeup(redis: Any | None, character_id: UUID | str) -> None:
    """外部高优先级中断到达时，将角色唤醒时间置 0 立即出队唤醒。"""
    if redis is None or not hasattr(redis, "zadd"):
        return
    try:
        await redis.zadd(WAKEUP_SCHEDULE_KEY, {str(character_id): 0.0})
    except Exception as exc:
        logger.debug("wakeup_immediate_trigger_failed", character_id=str(character_id), error=str(exc))


async def trigger_broadcast_wakeup(redis: Any | None, character_ids: list[UUID | str]) -> None:
    """世界公告/全镇中断时批量唤醒指定角色。"""
    if redis is None or not character_ids or not hasattr(redis, "zadd"):
        return
    mapping = {str(cid): 0.0 for cid in character_ids}
    try:
        await redis.zadd(WAKEUP_SCHEDULE_KEY, mapping)
    except Exception as exc:
        logger.debug("wakeup_broadcast_trigger_failed", count=len(character_ids), error=str(exc))


async def clear_wakeup_schedule(redis: Any | None) -> bool:
    """清空事件驱动唤醒队列（时钟重置或倍速/模式热切换时调用，使所有在途角色立即按新时钟重算唤醒）。"""
    if redis is None or not hasattr(redis, "delete"):
        return False
    try:
        await redis.delete(WAKEUP_SCHEDULE_KEY)
        logger.info("wakeup_schedule_cleared")
        return True
    except Exception as exc:
        logger.debug("wakeup_schedule_clear_failed", error=str(exc))
        return False


async def filter_due_characters(
    redis: Any | None,
    character_ids: list[UUID],
    *,
    now_ts: float | None = None,
) -> list[UUID]:
    """筛选当前已到唤醒时刻（或尚未登记进 ZSet）的活跃角色，并自动清理已失效成员。

    单次 `ZRANGE WITHSCORES`（或降级到 `zrangebyscore + zrange` 兼容测试替身）完成筛选，
    避免每轮全量扫描未到期角色，同时自动回收已删除/停用角色的僵尸成员。
    """
    if not character_ids:
        return []
    if redis is None or not settings.event_driven_wakeup_enabled:
        return list(character_ids)
    if not hasattr(redis, "zrange"):
        return list(character_ids)

    now = time.time() if now_ts is None else now_ts
    active_str_set = {str(cid) for cid in character_ids}
    try:
        entries = await redis.zrange(WAKEUP_SCHEDULE_KEY, 0, -1, withscores=True)
        scheduled_scores: dict[str, float] = {}
        stale_members: list[str] = []
        for raw_member, score in entries or []:
            cid_str = raw_member.decode("utf-8") if isinstance(raw_member, bytes | bytearray) else str(raw_member)
            if cid_str not in active_str_set:
                stale_members.append(cid_str)
                continue
            scheduled_scores[cid_str] = float(score)
        if stale_members and hasattr(redis, "zrem"):
            try:
                await redis.zrem(WAKEUP_SCHEDULE_KEY, *stale_members)
            except Exception:
                pass
        return [cid for cid in character_ids if (wake_at := scheduled_scores.get(str(cid))) is None or wake_at <= now]
    except TypeError:
        # 兼容不支持 withscores 参数的轻量测试替身
        if not hasattr(redis, "zrangebyscore"):
            return list(character_ids)
        try:
            raw_due = await redis.zrangebyscore(WAKEUP_SCHEDULE_KEY, "-inf", now)
            due_ids = {m.decode("utf-8") if isinstance(m, bytes | bytearray) else str(m) for m in (raw_due or ())}
            raw_all = await redis.zrange(WAKEUP_SCHEDULE_KEY, 0, -1)
            scheduled_ids = {m.decode("utf-8") if isinstance(m, bytes | bytearray) else str(m) for m in (raw_all or ())}
            return [cid for cid in character_ids if str(cid) in due_ids or str(cid) not in scheduled_ids]
        except Exception as exc:
            logger.debug("wakeup_filter_fallback_all", error=str(exc))
            return list(character_ids)
    except Exception as exc:
        logger.debug("wakeup_filter_fallback_all", error=str(exc))
        return list(character_ids)


def compute_clock_multiplier_from_world(world_state: dict[str, Any] | None) -> float | None:
    """从世界状态字典安全解析时钟倍率（虚拟分钟/真实秒）。"""
    if not world_state:
        return None
    raw = world_state.get("clock_multiplier")
    if raw is None:
        return None
    try:
        val = float(str(raw).strip('"'))
        return val if val > 0 else None
    except (TypeError, ValueError):
        return None


def remaining_virtual_minutes(action_end: datetime | None, world_now: datetime | None) -> int:
    """计算动作距离虚拟截止时刻的剩余分钟数。"""
    if action_end is None or world_now is None:
        return 0
    end_dt = action_end if action_end.tzinfo is not None else action_end.replace(tzinfo=world_now.tzinfo)
    delta_min = int((end_dt - world_now).total_seconds() // 60)
    return max(0, delta_min)
