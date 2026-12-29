"""记忆、世界历史与认知产物保留/压缩归档调度模块（从 scheduler/loops.py 抽离）。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID

from sqlalchemy import ColumnElement, Delete, and_, delete, false, or_, select, tuple_
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from src import runtime
from src.db.models import (
    Character,
    CharacterDiary,
    CharacterFact,
    MemoryEpisode,
    Message,
    OutboxEvent,
    PersonMemoryEntry,
    Plan,
    Reflection,
    WorldEvent,
    WorldSnapshot,
)
from src.db.repositories import MemoryRepository
from src.db.session import db

logger = get_logger(__name__)


def _pk_batched_delete(
    model: type[Any],
    *conditions: ColumnElement[bool],
    batch_size: int,
) -> Delete:
    """构造单批限量 DELETE：主键 IN (SELECT 主键 ... LIMIT n)。"""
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
    """循环执行单批删除直至删空，返回总删除行数。"""
    deleted_total = 0
    while True:
        result = cast("CursorResult[Any]", await session.execute(build_stmt()))
        batch_deleted = int(result.rowcount or 0)
        deleted_total += batch_deleted
        logger.debug("retention_delete_batch", batch_deleted=batch_deleted, total=deleted_total)
        if batch_deleted < batch_size:
            break
    return deleted_total


async def _delete_batches_short_txn(
    factory: Any,
    build_stmt: Callable[[], Delete],
    batch_size: int,
) -> int:
    """每批独立短会话提交，避免百万行保留清理把多张表锁死在单一长事务内；兼容集成测试外层回滚上下文。"""
    deleted_total = 0
    while True:
        async with factory() as session:
            result = cast("CursorResult[Any]", await session.execute(build_stmt()))
            batch_deleted = int(result.rowcount or 0)
        deleted_total += batch_deleted
        logger.debug("retention_delete_batch", batch_deleted=batch_deleted, total=deleted_total)
        if batch_deleted < batch_size:
            break
    return deleted_total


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
    """单次认知产物清理 + plans 终态修剪（可测试入口）。"""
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
        "character_facts": 0,
    }

    days = _settings.reflection_retention_days
    if days > 0:
        refl_cutoff = now - timedelta(days=days)
        deleted["reflections"] = await _delete_batches_short_txn(
            factory,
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
        deleted["diaries"] = await _delete_batches_short_txn(
            factory,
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
        deleted["pm_entries"] = await _delete_batches_short_txn(
            factory,
            lambda: _pk_batched_delete(
                PersonMemoryEntry,
                # 已压缩条目按 created_at 计龄；用户刚遗忘/纠正的条目按 invalidated_at 计龄，保留完整审计窗口
                or_(
                    and_(PersonMemoryEntry.compacted.is_(True), PersonMemoryEntry.created_at < pm_cutoff),
                    and_(PersonMemoryEntry.invalidated_at.is_not(None), PersonMemoryEntry.invalidated_at < pm_cutoff),
                ),
                batch_size=batch_size,
            ),
            batch_size,
        )

    days = _settings.archive_episode_retention_days
    if days > 0:
        archive_cutoff = now - timedelta(days=days)
        deleted["archive_episodes"] = await _delete_batches_short_txn(
            factory,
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
        deleted["plans"] = await _delete_batches_short_txn(
            factory,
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
        deleted["outbox_events"] = await _delete_batches_short_txn(
            factory,
            lambda: _pk_batched_delete(
                OutboxEvent,
                OutboxEvent.published_at.is_not(None),
                OutboxEvent.published_at < outbox_cutoff,
                batch_size=batch_size,
            ),
            batch_size,
        )

    # 清理已被新事实取代（invalidated_at 非空）且超期的历史语义事实行，防止账本无限膨胀
    days = _settings.person_memory_entry_retention_days
    if days > 0:
        facts_cutoff = now - timedelta(days=days)
        deleted["character_facts"] = await _delete_batches_short_txn(
            factory,
            lambda: _pk_batched_delete(
                CharacterFact,
                CharacterFact.invalidated_at.is_not(None),
                CharacterFact.invalidated_at < facts_cutoff,
                batch_size=batch_size,
            ),
            batch_size,
        )

    if any(deleted.values()):
        logger.info("cognition_retention_done", **deleted)
    return deleted


async def run_messages_retention_cycle(session_factory: Any | None = None) -> int:
    """单次消息表清理（可测试入口）；messages_retention_days=0 表示永久保留。"""
    from src.config import settings as _settings

    retention_days = _settings.messages_retention_days
    if retention_days <= 0:
        return 0

    cutoff = datetime.now(UTC) - timedelta(days=retention_days)
    batch_size = _settings.retention_delete_batch_size
    factory = session_factory or db.session
    deleted = await _delete_batches_short_txn(
        factory,
        lambda: _pk_batched_delete(Message, Message.created_at < cutoff, batch_size=batch_size),
        batch_size,
    )

    if deleted:
        logger.info("messages_retention_done", deleted=deleted, retention_days=retention_days)
    return deleted


async def run_world_retention_cycle(session_factory: Any | None = None) -> tuple[int, int]:
    """单次世界历史清理：超期 world_events + 过多 world_snapshots（0 表示永久保留）。"""
    from src.config import settings as _settings

    factory = session_factory or db.session
    events_days = _settings.world_events_retention_days
    cutoff = datetime.now(UTC) - timedelta(days=events_days)
    keep = _settings.world_snapshots_keep_latest
    batch_size = _settings.retention_delete_batch_size

    deleted_events = 0
    if events_days > 0:
        deleted_events = await _delete_batches_short_txn(
            factory,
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
        deleted_snapshots = await _delete_batches_short_txn(
            factory,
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
    """单次保留周期：短会话读 → 事务外 LLM 月度归档 → 短会话原子落库与分级删除。"""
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

    if _settings.memory_compression_enabled:
        llm = runtime.get_llm()
        if llm is None:
            # 启用压缩归档时绝不未压缩先删除：LLM 尚未就绪则跳过本周期等待下轮
            logger.warning("memory_retention_skipped_llm_unavailable")
            return (0, 0)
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
            candidate_snapshots = [(e.id, e.character_id, e.timestamp, e.content) for e in candidates]

        planned_archives, deletable_small_ids = await _prepare_archive_batches(llm, candidate_snapshots, name_by_id)

    low_tier, mid_tier = MemoryRepository.retention_tier_conditions(low_cutoff, mid_cutoff)
    deleted_low = 0
    deleted_mid = 0
    if compression_active:
        async with factory() as session:
            repo = MemoryRepository(session)
            for character_id, month, digest, last_ts, source_ids in planned_archives:
                archive = MemoryEpisode(
                    character_id=character_id,
                    content=f"[归档] {month}：{digest}",
                    importance=3,
                    timestamp=last_ts,
                    event_time=last_ts,
                    source_type="archive",
                    materialized=False,
                )
                await repo.add(archive)
                await repo.delete_by_ids(source_ids, character_id=character_id)
                archived_groups += 1

            scope: Any = MemoryEpisode.id.in_(deletable_small_ids) if deletable_small_ids else false()
            low_stmt = delete(MemoryEpisode).where(scope, low_tier).returning(MemoryEpisode.id)
            low_deleted = list((await session.execute(low_stmt)).scalars())

            mid_stmt = delete(MemoryEpisode).where(scope, mid_tier).returning(MemoryEpisode.id)
            mid_deleted = list((await session.execute(mid_stmt)).scalars())
            deleted_low = len(low_deleted)
            deleted_mid = len(mid_deleted)
    else:
        # 未开启月度压缩归档时走分批短事务主键删除，避免单条无上限 DELETE 锁死全部分区
        batch_size = _settings.retention_delete_batch_size
        deleted_low = await _delete_batches_short_txn(
            factory,
            lambda: _pk_batched_delete(MemoryEpisode, low_tier, batch_size=batch_size),
            batch_size,
        )
        deleted_mid = await _delete_batches_short_txn(
            factory,
            lambda: _pk_batched_delete(MemoryEpisode, mid_tier, batch_size=batch_size),
            batch_size,
        )
    deleted_rows = deleted_low + deleted_mid

    from src.observability.metrics import MEMORY_RETENTION_TOTAL

    MEMORY_RETENTION_TOTAL.labels(kind="compressed").inc(archived_groups)
    MEMORY_RETENTION_TOTAL.labels(kind="deleted").inc(deleted_rows)
    logger.info(
        "memory_retention_completed",
        archived_groups=archived_groups,
        deleted_low=deleted_low,
        deleted_mid=deleted_mid,
    )
    return (archived_groups, deleted_rows)


async def _prepare_archive_batches(
    llm: Any,
    candidates: list[tuple[UUID, UUID, datetime, str]],
    character_names: dict[UUID, str],
) -> tuple[list[tuple[UUID, str, str, datetime, list[UUID]]], list[UUID]]:
    """在数据库事务外按角色×月份分组调用 LLM 生成归档摘要。"""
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
        latest_ts = max(ts for _ep_id, ts, _c in items)
        planned.append((character_id, month, digest, latest_ts, [ep_id for ep_id, _ts, _c in items]))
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
        if start == -1 or end <= start:
            return None
        parsed = json.loads(text[start:end])
        digest = parsed.get("digest")
        return digest.strip() if isinstance(digest, str) and digest.strip() else None
    except Exception as e:
        logger.warning("memory_compression_llm_failed", error=str(e))
        return None
