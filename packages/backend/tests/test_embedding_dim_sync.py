"""embedding_dim_sync 单元测试：三张向量表对齐与 memory_episodes.materialized 重置。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock

import pytest

from src.db.embedding_dim_sync import sync_embedding_dim


class _FakeResult:
    def __init__(self, value: str | None) -> None:
        self._value = value

    def scalar_one_or_none(self) -> str | None:
        return self._value


def _make_session(
    dims: list[str | None], *, post_lock_dims: dict[str, str | None] | None = None
) -> tuple[Any, list[str]]:
    session = AsyncMock()
    executed: list[str] = []
    tables = ("memory_episodes", "reflections", "person_memory_entries")
    dim_by_table: dict[str, str | None] = dict(zip(tables, dims, strict=True))
    locked = False

    async def fake_execute(stmt: Any, params: Any = None, *args: Any, **kwargs: Any) -> Any:
        nonlocal locked
        sql = str(stmt)
        executed.append(sql)
        if "pg_advisory_xact_lock" in sql:
            locked = True
            return _FakeResult(None)
        if "format_type" in sql:
            table = params["table"] if isinstance(params, dict) else tables[0]
            if locked and post_lock_dims is not None and table in post_lock_dims:
                return _FakeResult(post_lock_dims[table])
            return _FakeResult(dim_by_table[table])
        return _FakeResult(None)

    session.execute = AsyncMock(side_effect=fake_execute)

    @asynccontextmanager
    async def factory() -> Any:
        yield session

    return factory, executed


class TestSyncEmbeddingDim:
    async def test_idempotent_when_all_three_tables_match(self, monkeypatch: pytest.MonkeyPatch) -> None:
        factory, executed = _make_session(["halfvec(2048)", "halfvec(2048)", "halfvec(2048)"])
        monkeypatch.setattr("src.db.embedding_dim_sync.settings.embedding_dim", 2048)

        changes = await sync_embedding_dim(factory)

        assert changes == []
        assert len(executed) == 3
        assert all("format_type" in sql for sql in executed)

    async def test_rebuild_resets_materialized_on_memory_episodes_and_syncs_pmem(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        factory, executed = _make_session(["halfvec(2048)", "halfvec(2048)", "halfvec(2048)"])
        monkeypatch.setattr("src.db.embedding_dim_sync.settings.embedding_dim", 4000)

        changes = await sync_embedding_dim(factory)

        assert len(changes) == 3
        assert any("pg_advisory_xact_lock" in sql for sql in executed)
        ddl = [sql for sql in executed if "format_type" not in sql]
        joined = "\n".join(ddl)
        assert "UPDATE memory_episodes SET embedding = NULL, materialized = FALSE" in joined
        assert "ALTER TABLE person_memory_entries ALTER COLUMN embedding TYPE halfvec(4000)" in joined
        assert "CREATE INDEX IF NOT EXISTS idx_pmem_entries_embedding" in joined

    async def test_create_column_when_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        factory, executed = _make_session([None, "halfvec(4000)", "halfvec(4000)"])
        monkeypatch.setattr("src.db.embedding_dim_sync.settings.embedding_dim", 4000)

        changes = await sync_embedding_dim(factory)

        assert len(changes) == 1
        assert "created halfvec(4000)" in changes[0]
        ddl = [sql for sql in executed if "format_type" not in sql]
        assert any("ALTER TABLE memory_episodes ADD COLUMN IF NOT EXISTS embedding halfvec(4000)" in s for s in ddl)

    async def test_concurrent_replica_skips_ddl_after_advisory_lock_recheck(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        factory, executed = _make_session(
            ["halfvec(2048)", "halfvec(2048)", "halfvec(2048)"],
            post_lock_dims={
                "memory_episodes": "halfvec(4000)",
                "reflections": "halfvec(4000)",
                "person_memory_entries": "halfvec(4000)",
            },
        )
        monkeypatch.setattr("src.db.embedding_dim_sync.settings.embedding_dim", 4000)

        changes = await sync_embedding_dim(factory)

        assert changes == []
        assert any("pg_advisory_xact_lock" in sql for sql in executed)
        assert not any("ALTER TABLE" in sql for sql in executed)
