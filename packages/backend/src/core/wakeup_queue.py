"""事件驱动精准唤醒队列（Event-Driven Wakeup Queue）。

按角色 `action_ends_at` 折算的真实到期时间戳维护 Redis ZSet（`char:wakeup:zset`）：
- 角色执行完动作后注册下次到期时间戳；
- `character_tick_loop` 每轮优先只唤醒「已到期或尚未登记」的角色，跳过仍在执行长动作的忙碌角色，
  把 30 秒级全量空转扫描导致的 Redis/PG 读放大降低一个数量级；
- 收到外部中断（强制 Tick、社交回复、礼物投递等）时调用 `trigger_immediate_wakeup` 立刻置顶唤醒。
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from typing import Any
from uuid import UUID

from structlog import get_logger

from src.core.clock import virtual_minutes_to_real_seconds

logger = get_logger(__name__)

WAKEUP_ZSET_KEY = "char:wakeup:zset"
_MIN_WAKEUP_DELAY_SECONDS = 5.0


async def schedule_character_wakeup(
    redis: Any | None,
    character_id: UUID | str,
    *,
    duration_minutes: int,
    clock_multiplier: float | None = None,
    now_ts: float | None = None,
) -> float | None:
    """将角色下次动作到期时刻写入 Redis ZSet（返回真实 Unix 时间戳）。"""
    if redis is None or not hasattr(redis, "zadd"):
        return None
    real_delay = virtual_minutes_to_real_seconds(float(max(1, duration_minutes)), clock_multiplier=clock_multiplier)
    # 留出 10% 余量但不低于 5 秒，避免时钟微漂移导致提前空转唤醒
    effective_delay = max(_MIN_WAKEUP_DELAY_SECONDS, real_delay * 0.95)
    wake_ts = (now_ts if now_ts is not None else time.time()) + effective_delay
    try:
        await redis.zadd(WAKEUP_ZSET_KEY, {str(character_id): wake_ts})
        return wake_ts
    except Exception as exc:
        logger.debug("wakeup_schedule_failed", character_id=str(character_id), error=str(exc))
        return None


async def trigger_immediate_wakeup(
    redis: Any | None,
    character_id: UUID | str,
    *,
    now_ts: float | None = None,
) -> None:
    """外部高优先级事件到来时立即将角色标记为到期唤醒。"""
    if redis is None or not hasattr(redis, "zadd"):
        return
    ts = (now_ts if now_ts is not None else time.time()) - 1.0
    try:
        await redis.zadd(WAKEUP_ZSET_KEY, {str(character_id): ts})
    except Exception as exc:
        logger.debug("wakeup_immediate_failed", character_id=str(character_id), error=str(exc))


async def select_due_characters(
    redis: Any | None,
    active_ids: Sequence[UUID],
    *,
    now_ts: float | None = None,
) -> tuple[list[UUID], int]:
    """从活跃角色中筛出需要本轮调度的到期或未登记角色。

    Returns:
        (due_ids, skipped_sleeping_in_queue_count)
    """
    if not active_ids:
        return [], 0
    if redis is None or not hasattr(redis, "zrangebyscore"):
        return list(active_ids), 0

    now = now_ts if now_ts is not None else time.time()
    active_map = {str(cid): cid for cid in active_ids}
    try:
        # 读取 ZSet 全量分数（角色规模通常几十到数百，单次 ZRANGE WITHSCORES 开销 < 1ms）
        entries = await redis.zrange(WAKEUP_ZSET_KEY, 0, -1, withscores=True)
    except Exception as exc:
        logger.debug("wakeup_select_fallback_all", error=str(exc))
        return list(active_ids), 0

    scheduled: dict[str, float] = {}
    stale_members: list[str] = []
    for raw_member, score in entries or []:
        cid_str = raw_member.decode("utf-8") if isinstance(raw_member, bytes | bytearray) else str(raw_member)
        if cid_str not in active_map:
            stale_members.append(cid_str)
            continue
        scheduled[cid_str] = float(score)

    if stale_members and hasattr(redis, "zrem"):
        try:
            await redis.zrem(WAKEUP_ZSET_KEY, *stale_members)
        except Exception:
            pass

    due: list[UUID] = []
    skipped = 0
    for cid in active_ids:
        cid_str = str(cid)
        wake_ts = scheduled.get(cid_str)
        # 尚未登记的新角色/冷启动角色，或已到达唤醒时刻的角色立即调度
        if wake_ts is None or wake_ts <= now:
            due.append(cid)
        else:
            skipped += 1
    return due, skipped
