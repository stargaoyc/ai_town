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
import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.engine import CursorResult
from structlog import get_logger

from src import runtime
from src.config import settings
from src.core.character.actor import ActorEvent, ActorEventKind, ActorSupervisor
from src.core.clock import world_time_from_state as _world_time_from_state
from src.db.models import PersonMemory, PersonMemoryEntry, Plan
from src.db.repositories import CharacterRepository, PlanRepository
from src.db.session import db
from src.memory.daily_plan_service import DailyPlanService
from src.memory.diary_service import (
    DiaryService,
    diary_trigger_periods,
    world_real_window_seconds,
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
# 每日计划轮询间隔（真实秒）：需严格小于清晨 06:00-09:00（3 虚拟小时，默认 20x 下为 540s）窗口长度，
# 防止轮询相位错开导致整日跳过当日计划生成
DAILY_PLAN_POLL_INTERVAL_SECONDS = 240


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


async def daily_plan_loop() -> None:
    """清晨世界时间窗口（06:00-09:00）幂等生成各活跃角色的当日计划。"""
    interval = DAILY_PLAN_POLL_INTERVAL_SECONDS
    logger.info("daily_plan_loop_started", interval=interval)

    while True:
        try:
            await asyncio.sleep(interval)

            redis = runtime.get_redis()
            if not redis:
                continue
            world_state = await redis.hgetall("world:state")
            world_now = _world_time_from_state(world_state) if world_state else None
            if world_now is None:
                continue

            if not 6 <= world_now.hour < 9:
                continue

            llm = runtime.get_llm()
            prompts = runtime.get_prompts()
            if llm is None or prompts is None:
                continue
            service = DailyPlanService(session_factory=db.session, llm=llm, prompts=prompts)
            try:
                created = await service.generate_for_all_characters(world_now)
                if created:
                    logger.info("daily_plan_loop_batch", day=world_now.strftime("%Y-%m-%d"), created=created)
            except Exception as e:
                logger.error("daily_plan_loop_batch_failed", error=str(e), exc_info=True)
        except asyncio.CancelledError:
            logger.info("daily_plan_loop_cancelled")
            raise
        except Exception as e:
            logger.error("daily_plan_loop_error", error=str(e), exc_info=True)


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


_HNSW_ROOT_INDEXES: tuple[str, ...] = (
    "idx_mem_embedding_hnsw",
    "idx_reflections_embedding",
    "idx_pmem_entries_embedding",
)
_PG_IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")


async def run_hnsw_reindex_cycle(engine: Any | None = None) -> list[str]:
    """在线并发重建全部 HNSW 向量索引（可测试入口）。

    PostgreSQL 不支持对分区父表索引执行 `REINDEX INDEX CONCURRENTLY`
    （`idx_mem_embedding_hnsw` 挂在 16 分区父表 `memory_episodes` 上），
    需经 `pg_inherits` 展开子分区叶索引后逐一在 AUTOCOMMIT 连接下并发重建，
    同时覆盖 `idx_reflections_embedding` 与 `idx_pmem_entries_embedding`。
    """
    from sqlalchemy import text

    eng = engine or db.engine
    reindexed: list[str] = []
    async with eng.connect() as conn:
        conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
        targets: list[tuple[str, str]] = []
        for root_idx in _HNSW_ROOT_INDEXES:
            meta_row = (
                await conn.execute(
                    text(
                        "SELECT n.nspname, c.relname, c.relkind "
                        "FROM pg_class c "
                        "JOIN pg_namespace n ON n.oid = c.relnamespace "
                        "WHERE c.relname = :idx_name AND c.relkind IN ('i', 'I') "
                        "LIMIT 1"
                    ),
                    {"idx_name": root_idx},
                )
            ).first()
            if meta_row is None:
                logger.warning("hnsw_reindex_index_missing", index=root_idx)
                continue
            schema_name, rel_name, rel_kind = str(meta_row[0]), str(meta_row[1]), str(meta_row[2])
            if rel_kind == "I":
                child_rows = (
                    await conn.execute(
                        text(
                            "SELECT n.nspname, c.relname "
                            "FROM pg_inherits i "
                            "JOIN pg_class p ON p.oid = i.inhparent "
                            "JOIN pg_class c ON c.oid = i.inhrelid "
                            "JOIN pg_namespace n ON n.oid = c.relnamespace "
                            "WHERE p.relname = :parent_name AND c.relkind = 'i' "
                            "ORDER BY c.relname"
                        ),
                        {"parent_name": rel_name},
                    )
                ).all()
                for child_schema, child_name in child_rows:
                    targets.append((str(child_schema), str(child_name)))
            else:
                targets.append((schema_name, rel_name))

        for schema_name, idx_name in targets:
            if not _PG_IDENT_RE.match(schema_name) or not _PG_IDENT_RE.match(idx_name):
                logger.warning("hnsw_reindex_invalid_identifier", schema=schema_name, index=idx_name)
                continue
            try:
                await conn.execute(text(f'REINDEX INDEX CONCURRENTLY "{schema_name}"."{idx_name}";'))
                reindexed.append(f"{schema_name}.{idx_name}")
            except Exception as exc:
                logger.warning(
                    "hnsw_reindex_leaf_failed",
                    schema=schema_name,
                    index=idx_name,
                    error=str(exc),
                )
    return reindexed


async def hnsw_reindex_loop() -> None:
    """HNSW 索引周期性在线重建（覆盖分区子索引与非分区向量索引）。"""
    interval_days = settings.hnsw_reindex_interval_days
    if not settings.hnsw_reindex_enabled or interval_days <= 0:
        logger.info("hnsw_reindex_loop_disabled")
        return
    interval = interval_days * 86400
    logger.info("hnsw_reindex_loop_started", interval_days=interval_days)

    while True:
        try:
            await asyncio.sleep(interval)
            reindexed = await run_hnsw_reindex_cycle()
            logger.info("hnsw_reindex_completed", count=len(reindexed))
        except asyncio.CancelledError:
            logger.info("hnsw_reindex_loop_cancelled")
            raise
        except Exception as e:
            logger.error("hnsw_reindex_failed", error=str(e), exc_info=True)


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


async def person_memory_heat_decay_loop() -> None:
    """每 6 小时衰减超过 14 天未交互的 Person Memory 热度（减半）。"""
    interval = 6 * 3600
    logger.info("person_memory_heat_decay_loop_started", interval=interval)

    while True:
        try:
            await asyncio.sleep(interval)
            await run_person_memory_heat_decay()
        except asyncio.CancelledError:
            logger.info("person_memory_heat_decay_loop_cancelled")
            raise
        except Exception as e:
            logger.error("person_memory_heat_decay_loop_error", error=str(e), exc_info=True)


async def run_person_memory_heat_decay(session_factory: Any | None = None) -> int:
    """单次热度衰减周期（可测试入口）；返回衰减的行数

    Args:
        session_factory: 会话上下文工厂；缺省用全局 db.session
    """
    cutoff = datetime.now(UTC) - timedelta(days=14)
    factory = session_factory or db.session
    async with factory() as session:
        stmt = (
            update(PersonMemory)
            .where(
                PersonMemory.heat > 0,
                PersonMemory.last_interaction_at < cutoff,
            )
            .values(heat=func.floor(PersonMemory.heat / 2))
        )
        result = cast("CursorResult[Any]", await session.execute(stmt))
        decayed_rows = int(result.rowcount or 0)
        if decayed_rows > 0:
            logger.info("person_memory_heat_decayed", rows=decayed_rows)
        return decayed_rows


async def person_memory_compaction_loop() -> None:
    """每 6 小时将达到阈值的未压缩事实条目合并入 Person Memory 主档并软归档。"""

    interval = 6 * 3600
    logger.info("person_memory_compaction_loop_started", interval=interval)

    while True:
        try:
            await asyncio.sleep(interval)
            await run_person_memory_compaction()
        except asyncio.CancelledError:
            logger.info("person_memory_compaction_loop_cancelled")
            raise
        except Exception as e:
            logger.error("person_memory_compaction_loop_error", error=str(e), exc_info=True)


async def run_person_memory_compaction(session_factory: Any | None = None) -> int:
    """单次主档压缩周期（可测试入口）；返回压缩的 (角色, 用户) 对数

    Args:
        session_factory: 会话上下文工厂；缺省用全局 db.session
    """
    from src.config import settings as _settings
    from src.memory.admission import TrustLevel

    llm = runtime.get_llm()
    prompts = runtime.get_prompts()
    if llm is None or prompts is None:
        return 0

    threshold = _settings.person_memory_compact_threshold
    factory = session_factory or db.session

    # 阶段一：短会话读取待压缩候选与当前主档，不在数据库事务内等待外部 LLM I/O
    # 排除 user_tentative（一时情绪化推测），仅将已稳定/已确认事实合入长期主档
    work_items: list[tuple[UUID, str, str, list[UUID], list[str]]] = []
    async with factory() as session:
        count_stmt = (
            select(
                PersonMemoryEntry.character_id,
                PersonMemoryEntry.user_id,
                func.count().label("cnt"),
            )
            .where(
                PersonMemoryEntry.compacted.is_(False),
                PersonMemoryEntry.invalidated_at.is_(None),
                PersonMemoryEntry.trust_level != TrustLevel.USER_TENTATIVE.value,
            )
            .group_by(PersonMemoryEntry.character_id, PersonMemoryEntry.user_id)
            .having(func.count() >= threshold)
        )
        pairs = list((await session.execute(count_stmt)).all())

        for character_id, user_id, _cnt in pairs:
            entries = list(
                (
                    await session.execute(
                        select(PersonMemoryEntry)
                        .where(
                            PersonMemoryEntry.character_id == character_id,
                            PersonMemoryEntry.user_id == user_id,
                            PersonMemoryEntry.compacted.is_(False),
                            PersonMemoryEntry.invalidated_at.is_(None),
                            PersonMemoryEntry.trust_level != TrustLevel.USER_TENTATIVE.value,
                        )
                        .order_by(PersonMemoryEntry.created_at.asc())
                    )
                ).scalars()
            )
            if not entries:
                continue
            profile = await session.scalar(
                select(PersonMemory.content).where(
                    PersonMemory.character_id == character_id,
                    PersonMemory.user_id == user_id,
                )
            )
            work_items.append(
                (
                    character_id,
                    user_id,
                    profile or "",
                    [e.id for e in entries],
                    [e.content for e in entries],
                )
            )

    # 阶段二：在事务外执行 LLM 摘要，成功后开启短会话原子回写主档与归档标记
    compacted_pairs = 0
    for character_id, user_id, profile, entry_ids, entry_contents in work_items:
        merged = await _merge_profile(
            prompts,
            llm,
            profile=profile,
            entries=entry_contents,
        )
        if not merged:
            continue
        async with factory() as session:
            # 并发防复活守卫：若 LLM 压缩期间用户遗忘/纠正了本批任意条目，放弃本次陈旧摘要写回，留待下轮重算
            invalidated_during_llm = int(
                (
                    await session.scalar(
                        select(func.count())
                        .select_from(PersonMemoryEntry)
                        .where(
                            PersonMemoryEntry.id.in_(entry_ids),
                            PersonMemoryEntry.invalidated_at.is_not(None),
                        )
                    )
                )
                or 0
            )
            if invalidated_during_llm > 0:
                logger.info(
                    "person_memory_compaction_skipped_concurrent_invalidation",
                    character_id=str(character_id),
                    user_id=user_id,
                    invalidated_count=invalidated_during_llm,
                )
                continue
            upd_res = cast(
                "CursorResult[Any]",
                await session.execute(
                    update(PersonMemory)
                    .where(
                        PersonMemory.character_id == character_id,
                        PersonMemory.user_id == user_id,
                    )
                    .values(content=merged, updated_at=func.now())
                ),
            )
            if int(upd_res.rowcount or 0) == 0:
                # 兜底补建主档行：防止仅有 PersonMemoryEntry（如爽约遗憾条目）而无主档时把条目归档并丢失摘要
                session.add(
                    PersonMemory(
                        character_id=character_id,
                        user_id=user_id,
                        platform="qq" if user_id.startswith("qq_") else "web",
                        content=merged,
                        heat=1,
                    )
                )
            await session.execute(
                update(PersonMemoryEntry)
                .where(
                    PersonMemoryEntry.id.in_(entry_ids),
                    PersonMemoryEntry.invalidated_at.is_(None),
                )
                .values(compacted=True)
            )
        compacted_pairs += 1

    if compacted_pairs:
        logger.info("person_memory_compacted", pairs=compacted_pairs)
    return compacted_pairs


async def _merge_profile(prompts: Any, llm: Any, *, profile: str, entries: list[str]) -> str | None:
    """LLM 把未压缩事实合并进主档；失败返回 None（本周期跳过）"""
    try:
        prompt = prompts.render(
            "person_memory_compact",
            existing_content=profile or "（暂无主档）",
            facts_text="\n".join(f"- {fact}" for fact in entries),
        )
        try:
            response = await llm.chat(prompt, model="utility")
        except TypeError:
            response = await llm.chat(prompt)
        text = response.strip()
        if text.startswith("```"):
            text = "\n".join(ln for ln in text.split("\n") if not ln.startswith("```")).strip()
        start, end = text.find("{"), text.rfind("}") + 1
        if start == -1 or end <= start:
            return None
        parsed = json.loads(text[start:end])
        content = parsed.get("content")
        return content.strip() if isinstance(content, str) and content.strip() else None
    except Exception as e:
        logger.warning("person_memory_merge_failed", error=str(e))
        return None


async def expire_daily_plans(session_factory: Any | None = None, world_now: datetime | None = None) -> int:
    """将已过世界日期的 active daily 计划置为 expired（兼顾无 plan_date 的 LLM 自建当日计划防永久滞留）。"""
    factory = session_factory or db.session
    cutoff = datetime.now(UTC) - timedelta(hours=settings.daily_plan_ttl_hours)
    async with factory() as session:
        stmt = update(Plan).where(Plan.type == "daily", Plan.status == "active")
        if world_now is not None:
            stmt = stmt.where(
                or_(
                    and_(Plan.plan_date.is_not(None), Plan.plan_date < world_now.date()),
                    and_(Plan.plan_date.is_(None), Plan.created_at < cutoff),
                )
            )
        else:
            stmt = stmt.where(Plan.created_at < cutoff)
        stmt = stmt.values(status="expired", updated_at=func.now())
        result = cast("CursorResult[Any]", await session.execute(stmt))
        count = int(result.rowcount or 0)
        if count:
            logger.info("daily_plans_expired", count=count, by_world_date=world_now is not None)
        return count


async def expire_short_term_plans(world_now: datetime) -> int:
    """按世界时间逐角色执行短期计划超期处理；对超期未兑现的用户对话约定写入账号隔离的温和遗憾记忆。"""
    from src.core.character.plan_applier import PlanChangeApplier
    from src.memory.admission import TrustLevel

    async with db.session() as session:
        chars = await CharacterRepository(session).get_active_characters()
    redis = runtime.get_redis()
    total = 0
    for char in chars:
        expired_plans: list[Plan] = []
        try:
            async with db.session() as session:
                plan_repo = PlanRepository(session)
                handled = await PlanChangeApplier.remedy_short_term_plans(
                    plan_repo, char.id, world_now, expired_out=expired_plans
                )
                # 双向承诺闭环（账号专属隔离）：约定超期爽约时写入该 user_id 的 PersonMemoryEntry
                # 而非全站共享的 MemoryEpisode，避免跨用户隐私泄漏与传闻扩散，供下次聊天自然温柔致歉
                for exp_plan in expired_plans:
                    source_uid = str(getattr(exp_plan, "source_user_id", "") or "").strip()
                    if not source_uid:
                        continue
                    platform = "qq" if source_uid.startswith("qq_") else "web"
                    session.add(
                        PersonMemoryEntry(
                            character_id=char.id,
                            user_id=source_uid,
                            platform=platform,
                            content=(
                                f"原本答应你去「{exp_plan.title}」，"
                                "结果没来得及按时完成，心里有点愧疚，下次聊天要记得好好道个歉。"
                            ),
                            trust_level=TrustLevel.AGENT_OBSERVED.value,
                            valid_from=datetime.now(UTC),
                        )
                    )
                total += handled
            if redis is not None and expired_plans:
                for exp_plan in expired_plans:
                    if getattr(exp_plan, "source_user_id", None):
                        try:
                            await redis.delete(f"plan:commitment_user:{exp_plan.id}")
                        except Exception:
                            pass
        except Exception as e:
            logger.warning(
                "short_term_remedy_failed",
                character_id=str(char.id),
                error=str(e),
            )
    if total:
        logger.info("short_term_plans_remedied", total=total, world_now=world_now.isoformat())
    return total
