"""startup_checks 单元测试：三列向量维度校验与实时探针。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock

import pytest

from src.config import settings
from src.security.startup_checks import check_embedding_dim, probe_embedding_dimension


class _FakeResult:
    def __init__(self, value: str | None) -> None:
        self._value = value

    def scalar_one_or_none(self) -> str | None:
        return self._value


def _make_session_factory(results: list[str | None]) -> Any:
    session = AsyncMock()
    session.execute = AsyncMock(side_effect=[_FakeResult(v) for v in results])

    @asynccontextmanager
    async def factory() -> Any:
        yield session

    return factory


class _ProbeLLM:
    def __init__(self, vec: list[float] | None = None, error: str | None = None) -> None:
        self._vec = vec
        self._error = error
        self.embed_calls = 0

    async def embed(self, text: str) -> list[float]:
        del text
        self.embed_calls += 1
        if self._error:
            raise RuntimeError(self._error)
        assert self._vec is not None
        return self._vec


@pytest.mark.asyncio
async def test_check_embedding_dim_passes_for_all_three_tables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "embedding_dim", 2048, raising=False)
    factory = _make_session_factory(["halfvec(2048)", "halfvec(2048)", "halfvec(2048)"])
    await check_embedding_dim(factory)


@pytest.mark.asyncio
async def test_check_embedding_dim_fails_on_person_memory_entries_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "embedding_dim", 2048, raising=False)
    factory = _make_session_factory(["halfvec(2048)", "halfvec(2048)", "halfvec(1024)"])
    with pytest.raises(RuntimeError, match="person_memory_entries"):
        await check_embedding_dim(factory)


@pytest.mark.asyncio
async def test_check_embedding_dim_skips_missing_columns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "embedding_dim", 2048, raising=False)
    factory = _make_session_factory([None, None, None])
    await check_embedding_dim(factory)


class TestProbeEmbeddingDimension:
    @pytest.fixture(autouse=True)
    def _probe_settings(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "embedding_probe_enabled", True, raising=False)
        monkeypatch.setattr(settings, "embedding_dim", 4, raising=False)
        monkeypatch.setattr(settings, "model_embedding", "fake-probe-model", raising=False)

    @pytest.mark.asyncio
    async def test_wrong_dimension_fails_fast(self) -> None:
        llm = _ProbeLLM(vec=[1.0, 2.0])
        with pytest.raises(RuntimeError, match="MODEL_EMBEDDING=fake-probe-model"):
            await probe_embedding_dimension(llm)

    @pytest.mark.asyncio
    async def test_matching_dimension_passes(self) -> None:
        llm = _ProbeLLM(vec=[1.0, 2.0, 3.0, 4.0])
        await probe_embedding_dimension(llm)
        assert llm.embed_calls == 1

    @pytest.mark.asyncio
    async def test_disabled_skips_model_call(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "embedding_probe_enabled", False, raising=False)
        llm = _ProbeLLM(vec=[1.0, 2.0])
        await probe_embedding_dimension(llm)
        assert llm.embed_calls == 0

    @pytest.mark.asyncio
    async def test_network_failure_continues_boot(self) -> None:
        llm = _ProbeLLM(error="connection refused")
        await probe_embedding_dimension(llm)
        assert llm.embed_calls == 1
