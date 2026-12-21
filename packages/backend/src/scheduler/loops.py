"""后台业务循环 - 从 main.py 下沉的三个长驻任务

职责边界：
- character_tick_loop: 定期对所有活跃角色执行 Tick（含 429 限流退避）
- diary_scheduler_loop: 按世界时间触发日/周/月/年日记生成
- reconciliation_loop: Redis vs PG 状态对账与自动修复

装配方式：main.py lifespan 以 asyncio.create_task 启动，shutdown 时统一 cancel。
"""

import asyncio
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID

from sqlalchemy import ColumnElement, Delete, delete, false, func, or_, select, true, tuple_, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from src import runtime
from src.config import settings
from src.core.character.actor import ActorEvent, ActorEventKind, ActorSupervisor
from src.core.clock import parse_world_time as _parse_world_time
from src.db.models import (
    Character,
    CharacterDiary,
    MemoryEpisode,
    Message,
    OutboxEvent,
    PersonMemory,
    PersonMemoryEntry,
    Plan,
    Reflection,
    WorldEvent,
    WorldSnapshot,
)
from src.db.repositories import CharacterRepository, MemoryRepository, PlanRepository
from src.db.session import db
from src.memory.daily_plan_service import DailyPlanService
from src.memory.diary_service import (
    DiaryService,
    diary_trigger_periods,
    world_real_window_seconds,
)

logger = get_logger(__name__)

# 日记轮询间隔（真实秒）：需严格小于 8 虚拟小时对应的真实窗口长度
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
                enqueued = supervisor.dispatch_batch(
                    [c.id for c in characters],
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

            # 读取世界状态（world:state 主哈希中的 world_time 字段为 ISO 格式时间）
            world_state = await redis.hgetall("world:state")
            if not world_state:
                continue

            world_time_raw = str(world_state.get("world_time", ""))
            if not world_time_raw:
                continue

            try:
                world_now = _parse_world_time(world_time_raw)
            except ValueError:
                logger.warning("diary_scheduler_invalid_world_time", raw=world_time_raw)
                continue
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
            time_hash = await redis.hgetall("world:state:time")
            multiplier: float | None = None
            multiplier_raw = time_hash.get("clock_multiplier") if time_hash else None
            if multiplier_raw:
                try:
                    multiplier = float(multiplier_raw)
                except (TypeError, ValueError):
                    multiplier = None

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
    interval = DIARY_POLL_INTERVAL_SECONDS
    logger.info("daily_plan_loop_started", interval=interval)

    while True:
        try:
            await asyncio.sleep(interval)

            redis = runtime.get_redis()
            if not redis:
                continue
            world_state = await redis.hgetall("world:state")
            world_time_raw = str(world_state.get("world_time", "")) if world_state else ""
            if not world_time_raw:
                continue
            try:
                world_now = _parse_world_time(world_time_raw)
            except ValueError:
                logger.warning("daily_plan_invalid_world_time", raw=world_time_raw)
                continue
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


async def hnsw_reindex_loop() -> None:
    """HNSW 索引周期性在线重建

    保留周期大量 DELETE 后 pgvector HNSW 的索引项不被 VACUUM 回收，
    长期运行索引膨胀、召回衰减；REINDEX CONCURRENTLY 不阻塞读写。
    必须在 AUTOCOMMIT 连接上执行（CONCURRENTLY 不能运行在事务块内）。
    """
    from sqlalchemy import text

    interval_days = settings.hnsw_reindex_interval_days
    if not settings.hnsw_reindex_enabled or interval_days <= 0:
        logger.info("hnsw_reindex_loop_disabled")
        return
    interval = interval_days * 86400
    logger.info("hnsw_reindex_loop_started", interval_days=interval_days)

    while True:
        try:
            await asyncio.sleep(interval)
            async with db.engine.connect() as conn:
                await conn.execution_options(isolation_level="AUTOCOMMIT")
                await conn.execute(text("REINDEX INDEX CONCURRENTLY idx_mem_embedding_hnsw;"))
            logger.info("hnsw_reindex_completed")
        except asyncio.CancelledError:
            logger.info("hnsw_reindex_loop_cancelled")
            raise
        except Exception as e:
            logger.error("hnsw_reindex_failed", error=str(e), exc_info=True)


async def redis_health_loop() -> None:
    """每 15 秒探活 Redis 并采集 Streams（入站/死信/Outbox）积压深度。"""
    from src.core.outbox_relay import OUTBOX_STREAM
    from src.messaging.event_queue import DLQ_STREAM, STREAM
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

            for stream in (STREAM, DLQ_STREAM, OUTBOX_STREAM):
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
        count_stmt = (
            select(func.count())
            .select_from(PersonMemory)
            .where(
                PersonMemory.heat > 0,
                PersonMemory.last_interaction_at < cutoff,
            )
        )
        stale_count = int((await session.execute(count_stmt)).scalar_one())
        if stale_count == 0:
            return 0
        stmt = (
            update(PersonMemory)
            .where(
                PersonMemory.heat > 0,
                PersonMemory.last_interaction_at < cutoff,
            )
            .values(heat=func.floor(PersonMemory.heat / 2))
        )
        await session.execute(stmt)
        logger.info("person_memory_heat_decayed", rows=stale_count)
        return stale_count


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
            await session.execute(
                update(PersonMemory)
                .where(
                    PersonMemory.character_id == character_id,
                    PersonMemory.user_id == user_id,
                )
                .values(content=merged, updated_at=func.now())
            )
            await session.execute(
                update(PersonMemoryEntry).where(PersonMemoryEntry.id.in_(entry_ids)).values(compacted=True)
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
        parsed = json.loads(text[start:end])
        content = parsed.get("content")
        return content.strip() if isinstance(content, str) and content.strip() else None
    except Exception as e:
        logger.warning("person_memory_merge_failed", error=str(e))
        return None


def _pk_batched_delete(
    model: type[Any],
    *conditions: ColumnElement[bool],
    batch_size: int,
) -> Delete:
    """构造单批限量 DELETE：主键 IN (SELECT 主键 ... LIMIT n)

    为什么按主键子查询而非 ctid：ctid 是物理行位置，并发更新下会漂移；
    主键定位对分区表同样成立——memory_episodes 的复合主键用 row-constructor
    IN 表达，普通表走单列 IN。ORDER BY 主键保证逐批稳定推进（uuid7 时间有序，
    近似最旧优先）。
    """
    pk_cols = list(model.__table__.primary_key.columns)
    if len(pk_cols) == 1:
        col = pk_cols[0]
        return delete(model).where(col.in_(select(col).where(*conditions).order_by(col).limit(batch_size)))
    return delete(model).where(
        tuple_(*pk_cols).in_(select(*pk_cols).where(*conditions).order_by(*pk_cols).limit(batch_size))
    )


async def _delete_in_batches(
    session: AsyncSession,
    build_stmt: Callable[[], Delete],
    batch_size: int,
) -> int:
    """循环执行单批删除直至删空，返回总删除行数

    大积压时一次性 DELETE 是长事务：锁与 WAL 在一个语句内一口气生成。
    每批删除数等于 batch_size 时可能仍有剩余，必须再执行一轮；
    某轮删除数小于 batch_size 即为最后一批（含 0 行的空轮）。
    """
    deleted_total = 0
    while True:
        result = cast("CursorResult[Any]", await session.execute(build_stmt()))
        batch_deleted = int(result.rowcount or 0)
        deleted_total += batch_deleted
        logger.debug("retention_delete_batch", batch_deleted=batch_deleted, total=deleted_total)
        if batch_deleted < batch_size:
            break
    return deleted_total


async def expire_daily_plans(session_factory: Any | None = None, world_now: datetime | None = None) -> int:
    """将已过世界日期的 active daily 计划置为 expired（无 world_now 时回落真实时间 TTL）。"""
    factory = session_factory or db.session
    async with factory() as session:
        stmt = update(Plan).where(Plan.type == "daily", Plan.status == "active")
        if world_now is not None:
            stmt = stmt.where(Plan.plan_date.is_not(None), Plan.plan_date < world_now.date())
        else:
            cutoff = datetime.now(UTC) - timedelta(hours=settings.daily_plan_ttl_hours)
            stmt = stmt.where(Plan.created_at < cutoff)
        stmt = stmt.values(status="expired", updated_at=func.now())
        result = cast("CursorResult[Any]", await session.execute(stmt))
        count = int(result.rowcount or 0)
        if count:
            logger.info("daily_plans_expired", count=count, by_world_date=world_now is not None)
        return count


async def expire_short_term_plans(world_now: datetime) -> int:
    """按世界时间逐角色执行短期计划超期处理（可补救顺延，不可补救或超上限置 expired）。"""
    from src.core.character.plan_applier import PlanChangeApplier

    async with db.session() as session:
        chars = await CharacterRepository(session).get_active_characters()
    total = 0
    for char in chars:
        try:
            async with db.session() as session:
                plan_repo = PlanRepository(session)
                handled = await PlanChangeApplier.remedy_short_term_plans(plan_repo, char.id, world_now)
                await session.commit()
                total += handled
        except Exception as e:
            logger.warning(
                "short_term_remedy_failed",
                character_id=str(char.id),
                error=str(e),
            )
    if total:
        logger.info("short_term_plans_remedied", total=total, world_now=world_now.isoformat())
    return total


async def memory_retention_loop() -> None:
    """定期执行记忆压缩归档、分级清理、世界历史清理、消息清理与认知产物修剪。"""
    from src.config import settings as _settings

    interval = _settings.memory_retention_interval_seconds
    logger.info("memory_retention_loop_started", interval=interval, enabled=_settings.memory_retention_enabled)

    while True:
        try:
            await asyncio.sleep(interval)
            await run_memory_retention_cycle()
            await run_world_retention_cycle()
            await run_messages_retention_cycle()
            await run_cognition_retention_cycle()
        except asyncio.CancelledError:
            logger.info("memory_retention_loop_cancelled")
            raise
        except Exception as e:
            logger.error("memory_retention_loop_error", error=str(e), exc_info=True)


async def run_cognition_retention_cycle(session_factory: Any | None = None) -> dict[str, int]:
    """单次认知产物清理 + plans 终态修剪（可测试入口）

    覆盖此前无任何清理路径的五类数据：
    - tier=1 批次反思（tier=2 元反思跨期归纳，永久保留）
    - 角色日记
    - Person Memory 已压缩条目（compacted=TRUE 的软归档行此前永不清理）
    - 归档记忆行（source_type='archive'）：保留期按 created_at 计龄，
      不继承原事件时间戳——archive.timestamp 仅承载展示/排序语义
    - 终态计划行（completed/abandoned/expired）：expire_daily_plans 只翻
      状态不删行，终态行此前无界累积

    各 retention_days<=0 时跳过对应类。所有删除经 _delete_in_batches 分批执行，
    避免大积压首跑时单语句长事务锁表。返回各类删除行数。
    """
    from src.config import settings as _settings

    factory = session_factory or db.session
    now = datetime.now(UTC)
    batch_size = _settings.retention_delete_batch_size
    deleted = {
        "reflections": 0,
        "diaries": 0,
        "pm_entries": 0,
        "archive_episodes": 0,
        "plans": 0,
        "outbox_events": 0,
    }

    async with factory() as session:
        days = _settings.reflection_retention_days
        if days > 0:
            refl_cutoff = now - timedelta(days=days)
            deleted["reflections"] = await _delete_in_batches(
                session,
                lambda: _pk_batched_delete(
                    Reflection,
                    Reflection.tier == 1,
                    Reflection.created_at < refl_cutoff,
                    batch_size=batch_size,
                ),
                batch_size,
            )

        days = _settings.diary_retention_days
        if days > 0:
            diary_cutoff = now - timedelta(days=days)
            deleted["diaries"] = await _delete_in_batches(
                session,
                lambda: _pk_batched_delete(
                    CharacterDiary,
                    CharacterDiary.generated_at < diary_cutoff,
                    batch_size=batch_size,
                ),
                batch_size,
            )

        days = _settings.person_memory_entry_retention_days
        if days > 0:
            pm_cutoff = now - timedelta(days=days)
            deleted["pm_entries"] = await _delete_in_batches(
                session,
                lambda: _pk_batched_delete(
                    PersonMemoryEntry,
                    or_(PersonMemoryEntry.compacted.is_(True), PersonMemoryEntry.invalidated_at.is_not(None)),
                    PersonMemoryEntry.created_at < pm_cutoff,
                    batch_size=batch_size,
                ),
                batch_size,
            )

        days = _settings.archive_episode_retention_days
        if days > 0:
            # 归档保留期按创建时间计龄，不继承原事件时间戳：
            # archive.timestamp 继承自原事件，旧积压压缩出的归档按它计龄会生来即到期
            archive_cutoff = now - timedelta(days=days)
            deleted["archive_episodes"] = await _delete_in_batches(
                session,
                lambda: _pk_batched_delete(
                    MemoryEpisode,
                    MemoryEpisode.source_type == "archive",
                    MemoryEpisode.created_at < archive_cutoff,
                    batch_size=batch_size,
                ),
                batch_size,
            )

        days = _settings.plans_retention_days
        if days > 0:
            plans_cutoff = now - timedelta(days=days)
            deleted["plans"] = await _delete_in_batches(
                session,
                lambda: _pk_batched_delete(
                    Plan,
                    Plan.status.in_(("completed", "abandoned", "expired")),
                    Plan.updated_at < plans_cutoff,
                    batch_size=batch_size,
                ),
                batch_size,
            )

        days = _settings.outbox_events_retention_days
        if days > 0:
            outbox_cutoff = now - timedelta(days=days)
            deleted["outbox_events"] = await _delete_in_batches(
                session,
                lambda: _pk_batched_delete(
                    OutboxEvent,
                    OutboxEvent.published_at.is_not(None),
                    OutboxEvent.published_at < outbox_cutoff,
                    batch_size=batch_size,
                ),
                batch_size,
            )

        await session.commit()

    if any(deleted.values()):
        logger.info("cognition_retention_done", **deleted)
    return deleted


async def run_messages_retention_cycle(session_factory: Any | None = None) -> int:
    """单次消息表清理（可测试入口）；返回删除行数

    messages_retention_days=0 表示永久保留，直接跳过。
    删除经 _pk_batched_delete 分批：WHERE 条件与
    MessageRepository.delete_older_than 保持一致，后者保留给其他调用方，
    但本周期不再走它的单条全量 DELETE。
    """
    from src.config import settings as _settings

    retention_days = _settings.messages_retention_days
    if retention_days <= 0:
        return 0

    cutoff = datetime.now(UTC) - timedelta(days=retention_days)
    batch_size = _settings.retention_delete_batch_size
    factory = session_factory or db.session
    async with factory() as session:
        deleted = await _delete_in_batches(
            session,
            lambda: _pk_batched_delete(Message, Message.created_at < cutoff, batch_size=batch_size),
            batch_size,
        )

    if deleted:
        logger.info("messages_retention_done", deleted=deleted, retention_days=retention_days)
    return deleted


async def run_world_retention_cycle(session_factory: Any | None = None) -> tuple[int, int]:
    """单次世界历史清理：超期 world_events + 过多 world_snapshots（可测试入口）

    world_events 按创建时间删除超过 WORLD_EVENTS_RETENTION_DAYS 的行；
    world_snapshots 是冷启动恢复真相源，仅保留最近 WORLD_SNAPSHOTS_KEEP_LATEST 份。

    两类删除均分批执行。快照阈值子查询在批循环外构建一次，
    与旧单语句语义严格一致——被删行都严格低于阈值，删后重算阈值只会得到同值。

    Returns:
        (deleted_events, deleted_snapshots)
    """
    from src.config import settings as _settings

    factory = session_factory or db.session
    events_days = _settings.world_events_retention_days
    cutoff = datetime.now(UTC) - timedelta(days=events_days)
    keep = _settings.world_snapshots_keep_latest
    batch_size = _settings.retention_delete_batch_size

    async with factory() as session:
        deleted_events = 0
        if events_days > 0:
            deleted_events = await _delete_in_batches(
                session,
                lambda: _pk_batched_delete(WorldEvent, WorldEvent.created_at < cutoff, batch_size=batch_size),
                batch_size,
            )

        deleted_snapshots = 0
        if keep > 0:
            threshold = (
                select(WorldSnapshot.tick_id)
                .order_by(WorldSnapshot.tick_id.desc())
                .offset(keep - 1)
                .limit(1)
                .scalar_subquery()
            )
            snap_cond = WorldSnapshot.tick_id < threshold
            deleted_snapshots = await _delete_in_batches(
                session,
                lambda: _pk_batched_delete(WorldSnapshot, snap_cond, batch_size=batch_size),
                batch_size,
            )

    if deleted_events or deleted_snapshots:
        logger.info(
            "world_retention_done",
            deleted_events=deleted_events,
            deleted_snapshots=deleted_snapshots,
        )
    return (deleted_events, deleted_snapshots)


async def run_memory_retention_cycle(
    session_factory: Any | None = None,
) -> tuple[int, int]:
    """单次保留周期：压缩归档 + 分级删除（可测试入口）

    Args:
        session_factory: 会话上下文工厂；缺省用全局 db.session（测试可注入共享会话）

    Returns:
        (archived_groups, deleted_rows)
    """
    from src.config import settings as _settings

    if not _settings.memory_retention_enabled:
        return (0, 0)

    factory = session_factory or db.session
    now = datetime.now(UTC)
    low_cutoff = now - timedelta(days=_settings.memory_retention_low_importance_days)
    mid_cutoff = now - timedelta(days=_settings.memory_retention_mid_importance_days)

    archived_groups = 0
    deleted_rows = 0
    compression_active = False
    deletable_small_ids: list[UUID] = []
    planned_archives: list[tuple[UUID, str, str, datetime, list[UUID]]] = []

    # 阶段一：短会话读取压缩候选与角色名，绝不在 DB 事务内等待 LLM 摘要 RTT
    if _settings.memory_compression_enabled:
        llm = runtime.get_llm()
        if llm is not None:
            compression_active = True
            async with factory() as read_session:
                read_repo = MemoryRepository(read_session)
                candidates = await read_repo.fetch_retention_candidates(
                    low_cutoff,
                    mid_cutoff,
                    limit=_settings.memory_compression_batch_limit,
                )
                char_ids = {e.character_id for e in candidates}
                name_by_id: dict[UUID, str] = (
                    {
                        row[0]: row[1]
                        for row in (
                            await read_session.execute(
                                select(Character.id, Character.name).where(Character.id.in_(char_ids))
                            )
                        ).all()
                    }
                    if char_ids
                    else {}
                )
                # 脱离 ORM 会话前拷贝纯值快照，避免跨会话访问延迟属性
                candidate_snapshots = [(e.id, e.character_id, e.timestamp, e.content) for e in candidates]

            planned_archives, deletable_small_ids = await _prepare_archive_batches(llm, candidate_snapshots, name_by_id)

    # 阶段二：短会话原子落库归档行并执行分级删除（归档行豁免）
    async with factory() as session:
        repo = MemoryRepository(session)
        for character_id, month, digest, last_ts, source_ids in planned_archives:
            archive = MemoryEpisode(
                character_id=character_id,
                content=f"[归档] {month}：{digest}",
                importance=3,
                # timestamp 继承原事件仅用于展示/排序；保留期按 created_at 计龄
                timestamp=last_ts,
                source_type="archive",
                materialized=False,
            )
            await repo.add(archive)
            await repo.delete_by_ids(source_ids)
            archived_groups += 1

        # 压缩激活时只删「低于最小批的小组」——大组必须先压缩成功才允许删除；
        # 压缩关闭/无 LLM 时保持旧直删行为
        scope: Any = (
            (MemoryEpisode.id.in_(deletable_small_ids) if deletable_small_ids else false())
            if compression_active
            else true()
        )
        # 复用 Repository 的分级保留条件，保证筛选与清理口径一致
        low_tier, mid_tier = MemoryRepository.retention_tier_conditions(low_cutoff, mid_cutoff)
        low_stmt = (
            delete(MemoryEpisode)
            .where(
                scope,
                low_tier,
            )
            .returning(MemoryEpisode.id)
        )
        low_deleted = list((await session.execute(low_stmt)).scalars())

        mid_stmt = (
            delete(MemoryEpisode)
            .where(
                scope,
                mid_tier,
            )
            .returning(MemoryEpisode.id)
        )
        mid_deleted = list((await session.execute(mid_stmt)).scalars())
        deleted_rows = len(low_deleted) + len(mid_deleted)

    from src.observability.metrics import MEMORY_RETENTION_TOTAL

    MEMORY_RETENTION_TOTAL.labels(kind="compressed").inc(archived_groups)
    MEMORY_RETENTION_TOTAL.labels(kind="deleted").inc(deleted_rows)
    logger.info(
        "memory_retention_completed",
        archived_groups=archived_groups,
        deleted_low=len(low_deleted),
        deleted_mid=len(mid_deleted),
    )
    return (archived_groups, deleted_rows)


async def _prepare_archive_batches(
    llm: Any,
    candidates: list[tuple[UUID, UUID, datetime, str]],
    character_names: dict[UUID, str],
) -> tuple[list[tuple[UUID, str, str, datetime, list[UUID]]], list[UUID]]:
    """在数据库事务外按角色×月份分组调用 LLM 生成归档摘要。

    不变量：LLM 摘要失败（或解析失败）时整组跳过、原始行保留——绝不未压缩先删除。
    """
    from src.config import settings as _settings

    groups: dict[tuple[UUID, str], list[tuple[UUID, datetime, str]]] = {}
    for ep_id, character_id, ts, content in candidates:
        key = (character_id, ts.strftime("%Y-%m"))
        groups.setdefault(key, []).append((ep_id, ts, content))

    prompts = runtime.get_prompts()
    planned: list[tuple[UUID, str, str, datetime, list[UUID]]] = []
    small_ids: list[UUID] = []
    for (character_id, month), items in groups.items():
        if len(items) < _settings.memory_compression_min_batch:
            small_ids.extend(ep_id for ep_id, _ts, _content in items)
            continue
        digest = await _summarize_group_items(
            prompts,
            llm,
            month,
            items,
            character_names.get(character_id, str(character_id)),
        )
        if not digest:
            continue
        planned.append((character_id, month, digest, items[-1][1], [ep_id for ep_id, _ts, _c in items]))
    return planned, small_ids


async def _summarize_group_items(
    prompts: Any,
    llm: Any,
    month: str,
    items: list[tuple[UUID, datetime, str]],
    character_name: str,
) -> str | None:
    """LLM 生成单组月度摘要；任何失败返回 None（调用方跳过该组）。"""
    if prompts is None:
        logger.warning("memory_compression_prompts_unavailable")
        return None
    memories_text = "\n".join(f"- [{ts:%d %H:%M}] {content}" for _ep_id, ts, content in items)
    prompt = prompts.render(
        "memory_compress",
        character_name=character_name,
        month=month,
        memories_text=memories_text,
    )
    try:
        try:
            response = await llm.chat(prompt, model="utility")
        except TypeError:
            response = await llm.chat(prompt)
        text = response.strip()
        if text.startswith("```"):
            text = "\n".join(ln for ln in text.split("\n") if not ln.startswith("```")).strip()
        start, end = text.find("{"), text.rfind("}") + 1
        parsed = json.loads(text[start:end])
        digest = parsed.get("digest")
        return digest.strip() if isinstance(digest, str) and digest.strip() else None
    except Exception as e:
        logger.warning("memory_compression_llm_failed", error=str(e))
        return None
