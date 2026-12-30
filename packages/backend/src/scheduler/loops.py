"""后台常驻仿真与维护循环（由 main.py 单进程模式或独立 worker.py 统一挂载调度）。

包含：
- `character_tick_loop`：基于分片 ActorSupervisor 与事件驱动唤醒的角色仿真调度（含预算降频、Eco 模式与 429 退避）
- `diary_scheduler_loop`：按世界时钟触发日/周/月/年日记、睡时认知整合与计划超期处理
- `daily_plan_loop`：虚拟清晨窗口幂等生成当日计划
- `reconciliation_loop`：PostgreSQL → Redis 单向状态缓存与场景占用自愈
- `person_memory_heat_decay_loop` / `person_memory_compaction_loop`：用户记忆热度衰减与条目主档压缩
- `hnsw_reindex_loop` / `redis_health_loop`：可选 HNSW 在线重建与 Redis/Streams 积压监控
"""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID

from structlog import get_logger

from src import runtime
from src.config import settings
from src.core.character.actor import ActorEvent, ActorEventKind, ActorSupervisor
from src.core.clock import world_time_from_state as _world_time_from_state
from src.db.repositories import CharacterRepository as CharacterRepository
from src.db.repositories import PlanRepository as PlanRepository
from src.db.session import db
from src.memory.diary_service import (
    DiaryService,
    diary_trigger_periods,
    world_real_window_seconds,
)
from src.scheduler.memory_maintenance import (  # noqa: F401
    _HNSW_ROOT_INDEXES as _HNSW_ROOT_INDEXES,
)
from src.scheduler.memory_maintenance import (  # noqa: F401
    _merge_profile as _merge_profile,
)
from src.scheduler.memory_maintenance import (  # noqa: F401
    hnsw_reindex_loop as hnsw_reindex_loop,
)
from src.scheduler.memory_maintenance import (  # noqa: F401
    person_memory_compaction_loop as person_memory_compaction_loop,
)
from src.scheduler.memory_maintenance import (  # noqa: F401
    person_memory_heat_decay_loop as person_memory_heat_decay_loop,
)
from src.scheduler.memory_maintenance import (  # noqa: F401
    run_hnsw_reindex_cycle as run_hnsw_reindex_cycle,
)
from src.scheduler.memory_maintenance import (  # noqa: F401
    run_person_memory_compaction as run_person_memory_compaction,
)
from src.scheduler.memory_maintenance import (  # noqa: F401
    run_person_memory_heat_decay as run_person_memory_heat_decay,
)
from src.scheduler.plan_maintenance import (  # noqa: F401
    DAILY_PLAN_POLL_INTERVAL_SECONDS as DAILY_PLAN_POLL_INTERVAL_SECONDS,
)
from src.scheduler.plan_maintenance import (  # noqa: F401
    daily_plan_loop as daily_plan_loop,
)
from src.scheduler.plan_maintenance import (  # noqa: F401
    expire_daily_plans as expire_daily_plans,
)
from src.scheduler.plan_maintenance import (  # noqa: F401
    expire_short_term_plans as expire_short_term_plans,
)
from src.scheduler.retention import (  # noqa: F401
    _delete_in_batches as _delete_in_batches,
)
from src.scheduler.retention import (  # noqa: F401
    _pk_batched_delete as _pk_batched_delete,
)
from src.scheduler.retention import (  # noqa: F401
    _prepare_archive_batches as _prepare_archive_batches,
)
from src.scheduler.retention import (  # noqa: F401
    _summarize_group_items as _summarize_group_items,
)
from src.scheduler.retention import (  # noqa: F401
    memory_retention_loop as memory_retention_loop,
)
from src.scheduler.retention import (  # noqa: F401
    run_cognition_retention_cycle as run_cognition_retention_cycle,
)
from src.scheduler.retention import (  # noqa: F401
    run_memory_retention_cycle as run_memory_retention_cycle,
)
from src.scheduler.retention import (  # noqa: F401
    run_messages_retention_cycle as run_messages_retention_cycle,
)
from src.scheduler.retention import (  # noqa: F401
    run_world_retention_cycle as run_world_retention_cycle,
)

logger = get_logger(__name__)

# 日记轮询间隔（真实秒）：需严格小于 8 虚拟小时对应的真实窗口长度（默认 20x 下为 1440s）
DIARY_POLL_INTERVAL_SECONDS = 600


def _is_rate_limit_error(exc: BaseException) -> bool:
    """判断异常是否为上游 LLM 限流（HTTP 429）。"""
    from openai import APIStatusError

    if isinstance(exc, APIStatusError):
        return exc.status_code == 429
    return type(exc).__name__ == "RateLimitError"


async def character_tick_loop() -> None:
    """角色仿真调度循环：通过分片 ActorSupervisor 投递事件，支持预算降频与 429 退避。"""
    logger.info(
        "character_tick_loop_started",
        interval=settings.character_tick_seconds,
        shard_index=settings.simulation_shard_index,
        shard_total=settings.simulation_shard_total,
    )

    backoff_multiplier = 1
    max_backoff = 10
    batch_errors: list[tuple[UUID, BaseException]] = []

    async def _handle_actor_event(character_id: UUID, event: ActorEvent) -> None:
        character_engine = runtime.get_character_engine()
        if character_engine is None:
            return
        try:
            await character_engine.tick_character(character_id, has_interrupt=event.is_interrupt)
        except Exception as exc:
            batch_errors.append((character_id, exc))
            from src.observability.metrics import CHARACTER_TICK_ERRORS

            CHARACTER_TICK_ERRORS.labels(character_id=str(character_id)).inc()
            raise

    supervisor = ActorSupervisor(
        _handle_actor_event,
        shard_index=settings.simulation_shard_index,
        shard_total=settings.simulation_shard_total,
    )

    try:
        while True:
            try:
                from src.core.idle_monitor import is_town_idle
                from src.observability.metrics import TOWN_IDLE_MODE

                redis_probe = runtime.get_redis()
                idle_eco = await is_town_idle(redis_probe, runtime.get_ws_manager())
                TOWN_IDLE_MODE.set(1 if idle_eco else 0)
                effective_multiplier = (
                    max(backoff_multiplier, max(1, settings.idle_eco_multiplier)) if idle_eco else backoff_multiplier
                )
                await asyncio.sleep(settings.character_tick_seconds * effective_multiplier)

                character_engine = runtime.get_character_engine()
                redis = runtime.get_redis()
                if not character_engine or not redis:
                    continue

                try:
                    from src.cost_control import get_budget_manager

                    budget_status = await get_budget_manager().check_budget()
                    budget_tier = budget_status["tier"]
                except Exception:
                    budget_tier = "ok"
                if budget_tier == "exceeded":
                    backoff_multiplier = min(backoff_multiplier * 2, max_backoff)
                    logger.warning("character_tick_budget_degraded", tier=budget_tier, backoff=backoff_multiplier)
                    continue
                if budget_tier == "warning" and backoff_multiplier < 2:
                    backoff_multiplier = 2
                    logger.warning("character_tick_budget_warning_slowdown", backoff=backoff_multiplier)

                async with db.session() as session:
                    characters = await CharacterRepository(session).get_active_characters()

                if not characters:
                    continue

                from src.observability.metrics import ACTIVE_CHARACTERS

                ACTIVE_CHARACTERS.set(len(characters))
                active_ids = {c.id for c in characters}
                await supervisor.prune_inactive(active_ids)

                batch_errors.clear()
                from src.core.wakeup import filter_due_characters

                due_ids = await filter_due_characters(redis, [c.id for c in characters])
                enqueued = supervisor.dispatch_batch(
                    due_ids,
                    ActorEvent(kind=ActorEventKind.TICK),
                )
                await supervisor.drain(timeout=max(settings.character_tick_seconds * 4, 60))

                rate_limited = any(_is_rate_limit_error(exc) for _, exc in batch_errors)
                if rate_limited:
                    backoff_multiplier = min(backoff_multiplier * 2, max_backoff)
                    logger.warning("character_tick_backoff", multiplier=backoff_multiplier)
                elif enqueued > len(batch_errors):
                    # 预算处于 warning 档位时维持 2x 降频，避免被同轮正常执行覆盖回 1x
                    backoff_multiplier = 2 if budget_tier == "warning" else 1

                logger.info(
                    "character_tick_batch_complete",
                    total=len(characters),
                    shard_dispatched=enqueued,
                    failed=len(batch_errors),
                    rate_limited=rate_limited,
                )
            except asyncio.CancelledError:
                logger.info("character_tick_loop_cancelled")
                raise
            except Exception as e:
                logger.error("character_tick_loop_error", error=str(e), exc_info=True)
    finally:
        await supervisor.stop_all()


async def diary_scheduler_loop() -> None:
    """按世界时间触发日/周/月/年日记生成，并同步推进当日/短期计划超期处理。"""
    interval = DIARY_POLL_INTERVAL_SECONDS
    logger.info("diary_scheduler_loop_started", interval=interval)

    while True:
        try:
            await asyncio.sleep(interval)

            redis = runtime.get_redis()
            if not redis:
                continue

            # 读取世界状态（兼容 str 与 bytes 键值）
            world_state = await redis.hgetall("world:state")
            if not world_state:
                continue

            world_now = _world_time_from_state(world_state)
            if world_now is None:
                continue

            # 当日计划滚动过期（随世界时间检查，30 分钟粒度足够日级语义）
            try:
                await expire_daily_plans(world_now=world_now)
            except Exception as e:
                logger.warning("daily_plan_expire_failed", error=str(e))

            # 按世界时间处理超期短期计划
            try:
                await expire_short_term_plans(world_now)
            except Exception as e:
                logger.warning("short_term_plan_expire_failed", error=str(e))

            # 倍率取自时间演化器落盘的快照，供睡时认知整合与日记系统共享同一时间窗换算口径
            from src.core.wakeup import compute_clock_multiplier_from_world

            time_hash = await redis.hgetall("world:state:time")
            multiplier = compute_clock_multiplier_from_world(time_hash)

            # 睡时认知整合：为处于虚拟夜间睡眠窗口的角色幂等整合当日碎片记忆与关系印象
            if settings.sleep_consolidation_enabled:
                llm = runtime.get_llm()
                schedule_sys = runtime.get_schedule_system()
                if llm is not None and schedule_sys is not None:
                    try:
                        from src.memory.sleep_consolidation import SleepConsolidationService

                        sleep_svc = SleepConsolidationService(
                            session_factory=db.session,
                            redis=redis,
                            llm=llm,
                            prompts=runtime.get_prompts(),
                        )
                        day_window_seconds = world_real_window_seconds("day", clock_multiplier=multiplier)
                        sleep_summary = await sleep_svc.consolidate_sleeping_characters(
                            world_now=world_now,
                            schedule_system=schedule_sys,
                            window_seconds=day_window_seconds,
                        )
                        if sleep_summary["consolidated"] > 0:
                            logger.info("sleep_consolidation_batch_done", **sleep_summary)
                    except Exception as e:
                        logger.warning("sleep_consolidation_loop_failed", error=str(e))

            periods_to_generate = diary_trigger_periods(world_now)

            if not periods_to_generate:
                continue

            logger.info(
                "diary_scheduler_trigger",
                periods=periods_to_generate,
                world_hour=world_now.hour,
                world_day_of_year=world_now.timetuple().tm_yday,
            )

            service = DiaryService(session_factory=db.session)
            real_now = datetime.now(UTC)
            for period in periods_to_generate:
                try:
                    # 记忆按真实时间戳存储：世界天数经时钟倍率换算为真实窗口再查询
                    window_start = real_now - timedelta(
                        seconds=world_real_window_seconds(period, clock_multiplier=multiplier)
                    )
                    summary = await service.generate_diaries_for_all_characters(
                        period,
                        world_now=world_now,
                        window_start=window_start,
                    )
                    logger.info("diary_scheduler_period_done", period=period, summary=summary)
                except Exception as e:
                    logger.error(
                        "diary_scheduler_period_failed",
                        period=period,
                        error=str(e),
                        exc_info=True,
                    )

        except asyncio.CancelledError:
            logger.info("diary_scheduler_loop_cancelled")
            raise
        except Exception as e:
            logger.error("diary_scheduler_loop_error", error=str(e), exc_info=True)
            # 继续循环，不中断


async def reconciliation_loop() -> None:
    """PG → Redis 单向状态缓存对账与场景占用自愈后台循环（每 600 秒执行一轮）。"""
    from src.core.reconcile import run_reconciliation

    interval = 600
    logger.info("reconciliation_loop_started_detail", interval=interval)

    while True:
        try:
            await asyncio.sleep(interval)

            redis = runtime.get_redis()
            if not redis:
                continue

            await run_reconciliation(redis, db.session)
        except asyncio.CancelledError:
            logger.info("reconciliation_loop_cancelled")
            raise
        except Exception as e:
            logger.error("reconciliation_loop_error", error=str(e), exc_info=True)
            # 继续循环，不中断


async def redis_health_loop() -> None:
    """每 15 秒探活 Redis 并采集 Streams（入站/死信/Outbox）积压深度。"""
    from src.core.outbox_relay import OUTBOX_STREAM
    from src.messaging.event_queue import DLQ_STREAM, STREAM
    from src.messaging.event_subscriber import OUTBOX_DLQ_STREAM
    from src.observability.metrics import REDIS_CONNECTED, REDIS_STREAM_MESSAGES

    interval = 15
    logger.info("redis_health_loop_started", interval=interval)

    while True:
        try:
            await asyncio.sleep(interval)

            redis = runtime.get_redis()
            if not redis:
                continue

            try:
                await redis.ping()
            except Exception as e:
                REDIS_CONNECTED.set(0)
                logger.warning("redis_health_ping_failed", error=str(e))
                continue
            REDIS_CONNECTED.set(1)

            streams = (STREAM, DLQ_STREAM, OUTBOX_STREAM, OUTBOX_DLQ_STREAM)
            if hasattr(redis, "pipeline"):
                pipe = redis.pipeline(transaction=False)
                for stream in streams:
                    pipe.xlen(stream)
                lengths = await pipe.execute()
                for stream, length in zip(streams, lengths, strict=True):
                    REDIS_STREAM_MESSAGES.labels(stream=stream).set(int(length or 0))
            else:
                for stream in streams:
                    REDIS_STREAM_MESSAGES.labels(stream=stream).set(await redis.xlen(stream))
        except asyncio.CancelledError:
            logger.info("redis_health_loop_cancelled")
            raise
        except Exception as e:
            logger.error("redis_health_loop_error", error=str(e), exc_info=True)
