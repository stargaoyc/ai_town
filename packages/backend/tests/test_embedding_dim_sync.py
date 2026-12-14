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


def _make_session(dims: list[str | None]) -> tuple[Any, list[str]]:
    session = AsyncMock()
    executed: list[str] = []
    dim_iter = iter([_FakeResult(d) for d in dims])

    async def fake_execute(stmt: Any, *args: Any, **kwargs: Any) -> Any:
        executed.append(str(stmt))
        if "format_type" in str(stmt):
            return next(dim_iter)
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
        ddl = [sql for sql in executed if "format_type" not in sql]
        joined = "\n".join(ddl)
        assert "UPDATE memory_episodes SET embedding = NULL, materialized = FALSE" in joined
        assert "ALTER TABLE person_memory_entries ALTER COLUMN embedding TYPE halfvec(4000)" in joined
        assert "CREATE INDEX idx_pmem_entries_embedding" in joined

    async def test_create_column_when_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        factory, executed = _make_session([None, "halfvec(4000)", "halfvec(4000)"])
        monkeypatch.setattr("src.db.embedding_dim_sync.settings.embedding_dim", 4000)

        changes = await sync_embedding_dim(factory)

        assert len(changes) == 1
        assert "created halfvec(4000)" in changes[0]
        ddl = [sql for sql in executed if "format_type" not in sql]
        assert any("ALTER TABLE memory_episodes ADD COLUMN embedding halfvec(4000)" in s for s in ddl)
