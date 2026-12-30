"""记忆与向量索引维护调度模块：HNSW 在线重建、Person Memory 热度衰减与主档压缩。"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID

from sqlalchemy import func, select, tuple_, update
from sqlalchemy.engine import CursorResult
from structlog import get_logger

from src import runtime
from src.config import settings
from src.db.models import PersonMemory, PersonMemoryEntry
from src.db.session import db

logger = get_logger(__name__)

_HNSW_ROOT_INDEXES: tuple[str, ...] = (
    "idx_mem_embedding_hnsw",
    "idx_reflections_embedding",
    "idx_pmem_entries_embedding",
)
_PG_IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
_COMPACTION_LLM_CONCURRENCY = 4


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
    """单次热度衰减周期（可测试入口）；返回衰减的行数。"""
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
    """单次主档压缩周期（可测试入口）；返回压缩的 `(character_id, user_id)` 对数。

    多对关系时在阶段一合并为 2 条批量 `IN` 查询消除 2N 往返，阶段二通过有界信号量
    （concurrency=4）并行调用 utility 模型生成摘要，随后以短事务回写主档。
    """
    import src.scheduler.loops as loops_mod
    from src.config import settings as _settings
    from src.memory.admission import TrustLevel

    llm = runtime.get_llm()
    prompts = runtime.get_prompts()
    if llm is None or prompts is None:
        return 0

    threshold = _settings.person_memory_compact_threshold
    factory = session_factory or db.session

    # 阶段一：短会话读取待压缩候选与当前主档（排除 user_tentative 一时情绪化推测）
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

        if len(pairs) == 1:
            character_id, user_id, _cnt = pairs[0]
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
            if entries:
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
        elif len(pairs) > 1:
            pair_keys = [(cid, uid) for cid, uid, _cnt in pairs]
            all_entries = list(
                (
                    await session.execute(
                        select(PersonMemoryEntry)
                        .where(
                            tuple_(PersonMemoryEntry.character_id, PersonMemoryEntry.user_id).in_(pair_keys),
                            PersonMemoryEntry.compacted.is_(False),
                            PersonMemoryEntry.invalidated_at.is_(None),
                            PersonMemoryEntry.trust_level != TrustLevel.USER_TENTATIVE.value,
                        )
                        .order_by(PersonMemoryEntry.created_at.asc())
                    )
                ).scalars()
            )
            entries_by_pair: dict[tuple[UUID, str], list[PersonMemoryEntry]] = {}
            for entry in all_entries:
                entries_by_pair.setdefault((entry.character_id, entry.user_id), []).append(entry)

            profile_rows = (
                await session.execute(
                    select(PersonMemory.character_id, PersonMemory.user_id, PersonMemory.content).where(
                        tuple_(PersonMemory.character_id, PersonMemory.user_id).in_(pair_keys)
                    )
                )
            ).all()
            profile_by_pair: dict[tuple[UUID, str], str] = {
                (row[0], str(row[1])): str(row[2] or "") for row in profile_rows
            }

            for character_id, user_id, _cnt in pairs:
                pair_entries = entries_by_pair.get((character_id, user_id), [])
                if not pair_entries:
                    continue
                work_items.append(
                    (
                        character_id,
                        user_id,
                        profile_by_pair.get((character_id, user_id), ""),
                        [e.id for e in pair_entries],
                        [e.content for e in pair_entries],
                    )
                )

    if not work_items:
        return 0

    # 阶段二：在事务外有界并发调用 LLM 生成摘要，避免 100 对关系串行阻塞数分钟
    merge_fn = loops_mod._merge_profile
    sem = asyncio.Semaphore(_COMPACTION_LLM_CONCURRENCY)

    async def _run_merge(
        item: tuple[UUID, str, str, list[UUID], list[str]],
    ) -> tuple[UUID, str, list[UUID], str | None]:
        cid, uid, prof, eids, contents = item
        async with sem:
            merged_text = await merge_fn(prompts, llm, profile=prof, entries=contents)
        return cid, uid, eids, merged_text

    merged_results = await asyncio.gather(*(_run_merge(item) for item in work_items))

    # 阶段三：逐对开启短会话原子回写主档与归档标记（携带并发遗忘守卫）
    compacted_pairs = 0
    for character_id, user_id, entry_ids, merged in merged_results:
        if not merged:
            continue
        async with factory() as session:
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
    """调用 LLM 将未压缩事实合并入主档；失败返回 None（本周期跳过）。"""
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
