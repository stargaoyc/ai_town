"""Idempotent pgvector column dimension synchronization on startup."""

from __future__ import annotations

from typing import Any

from sqlalchemy import text
from structlog import get_logger

from src.config import settings

logger = get_logger(__name__)

# (table, vector column, HNSW index name, reset_materialized flag)
_VECTOR_TABLES: tuple[tuple[str, str, str, bool], ...] = (
    ("memory_episodes", "embedding", "idx_mem_embedding_hnsw", True),
    ("reflections", "embedding", "idx_reflections_embedding", False),
    ("person_memory_entries", "embedding", "idx_pmem_entries_embedding", False),
)

_INDEX_PARAMS = "WITH (m = 16, ef_construction = 128)"
# 固定事务级咨询锁 ID：串行化多副本并发启动时的向量列 DDL，防 DuplicateColumn / 死锁
_DDL_ADVISORY_LOCK_ID = 718_293_104


async def sync_embedding_dim(session_factory: Any) -> list[str]:
    """Align all halfvec columns to settings.embedding_dim.

    When a column dimension changes, old vectors are cleared and the HNSW index
    is rebuilt. For memory_episodes, materialized is reset to FALSE so the
    embedding worker automatically re-embeds historical episodes.
    """
    target = settings.embedding_dim
    changes: list[str] = []
    lock_acquired = False

    async with session_factory() as session:
        for table, column, index_name, reset_materialized in _VECTOR_TABLES:
            current = await _physical_dim(session, table, column)
            if current == target:
                logger.info("embedding_dim_sync_skip", table=table, column=column, dim=target)
                continue

            # 仅在确实需要 DDL 时获取事务级咨询锁并二次复查物理维度，快路径零额外 SQL
            if not lock_acquired:
                await session.execute(
                    text("SELECT pg_advisory_xact_lock(:lock_id)"),
                    {"lock_id": _DDL_ADVISORY_LOCK_ID},
                )
                lock_acquired = True
                current = await _physical_dim(session, table, column)
                if current == target:
                    logger.info("embedding_dim_sync_skip_after_lock", table=table, column=column, dim=target)
                    continue

            if current is None:
                await _create_column_and_index(session, table, column, index_name, target)
                changes.append(f"{table}.{column}: created halfvec({target})")
                continue

            await _rebuild_column(
                session,
                table,
                column,
                index_name,
                current,
                target,
                reset_materialized=reset_materialized,
            )
            changes.append(f"{table}.{column}: halfvec({current}) -> halfvec({target})")

    if changes:
        logger.info("embedding_dim_sync_done", changes=changes)
    return changes


async def _create_column_and_index(session: Any, table: str, column: str, index_name: str, target: int) -> None:
    await session.execute(text(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} halfvec({target})"))
    await session.execute(
        text(
            f"CREATE INDEX IF NOT EXISTS {index_name} ON {table} "
            f"USING hnsw ({column} halfvec_cosine_ops) {_INDEX_PARAMS}"
        )
    )


async def _rebuild_column(
    session: Any,
    table: str,
    column: str,
    index_name: str,
    current: int,
    target: int,
    *,
    reset_materialized: bool,
) -> None:
    await session.execute(text(f"DROP INDEX IF EXISTS {index_name}"))
    if reset_materialized:
        await session.execute(
            text(
                f"UPDATE {table} SET {column} = NULL, materialized = FALSE, "
                "fail_count = 0, next_retry_at = NULL "
                f"WHERE {column} IS NOT NULL"
            )
        )
    else:
        await session.execute(text(f"UPDATE {table} SET {column} = NULL WHERE {column} IS NOT NULL"))
    await session.execute(
        text(
            f"ALTER TABLE {table} ALTER COLUMN {column} TYPE halfvec({target}) "
            f"USING CASE WHEN {column} IS NOT NULL THEN {column}::halfvec({target}) ELSE NULL END"
        )
    )
    await session.execute(
        text(
            f"CREATE INDEX IF NOT EXISTS {index_name} ON {table} "
            f"USING hnsw ({column} halfvec_cosine_ops) {_INDEX_PARAMS}"
        )
    )
    logger.info("embedding_dim_synced", table=table, column=column, from_dim=current, to_dim=target)


async def _physical_dim(session: Any, table: str, column: str) -> int | None:
    result = await session.execute(
        text(
            "SELECT format_type(a.atttypid, a.atttypmod) FROM pg_attribute a "
            "WHERE a.attrelid = CAST(:table AS regclass) AND a.attname = :column AND NOT a.attisdropped"
        ),
        {"table": table, "column": column},
    )
    type_str = result.scalar_one_or_none()
    if type_str is None or "(" not in str(type_str):
        return None
    return int(str(type_str).split("(")[1].rstrip(")"))
