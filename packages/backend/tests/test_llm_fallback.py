"""多模型源池单元测试：持久化客户端复用、失败冷却与按序切换。"""

from __future__ import annotations

from typing import Any

import pytest

from src.config import settings
from src.llm.fallback import (
    SOURCE_FAILURE_COOLDOWN_SECONDS,
    ModelSource,
    ModelSourcePool,
    invoke_with_fallback,
)


@pytest.fixture(autouse=True)
def _fresh_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "openai_api_key", "sk-primary", raising=False)
    monkeypatch.setattr(settings, "openai_base_url", "https://primary.example/v1", raising=False)
    monkeypatch.setattr(settings, "model_chat", "test-model", raising=False)
    monkeypatch.setattr(settings, "llm_fallback_sources", "[]", raising=False)


def _make_pool(fallbacks_json: str, monkeypatch: pytest.MonkeyPatch) -> ModelSourcePool:
    monkeypatch.setattr(settings, "llm_fallback_sources", fallbacks_json, raising=False)
    return ModelSourcePool(
        api_key=settings.openai_api_key,
        base_url=settings.openai_base_url,
        model=settings.model_chat,
        fallback_sources=fallbacks_json,
    )


class TestParseFallbacks:
    def test_valid_config_appends_sources(self, monkeypatch: pytest.MonkeyPatch) -> None:
        pool = _make_pool(
            '[{"api_key":"k2","base_url":"https://b.example/v1"},'
            '{"api_key":"k3","base_url":"https://c.example/v1","model":"m3"}]',
            monkeypatch,
        )
        assert len(pool) == 3
        assert pool.ordered_candidates() == [0, 1, 2]
        assert pool.source(2).model == "m3"

    def test_invalid_json_degrades_to_primary_only(self, monkeypatch: pytest.MonkeyPatch) -> None:
        pool = _make_pool("not-json{", monkeypatch)
        assert len(pool) == 1

    def test_non_list_and_missing_fields_skipped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert len(_make_pool('{"api_key":"x"}', monkeypatch)) == 1
        assert len(_make_pool('[{"api_key":"","base_url":"https://b.example/v1"}]', monkeypatch)) == 1


class TestClientReuseAndCooling:
    async def test_reuses_persistent_client_per_source(self, monkeypatch: pytest.MonkeyPatch) -> None:
        pool = _make_pool("[]", monkeypatch)
        c1 = pool.get_client(0)
        c2 = pool.get_client(0)
        assert c1 is c2
        await pool.close()

    def test_cooling_source_moves_to_tail(self, monkeypatch: pytest.MonkeyPatch) -> None:
        pool = _make_pool('[{"api_key":"k2","base_url":"https://b.example/v1"}]', monkeypatch)
        pool.mark_failure(0)
        assert pool.ordered_candidates() == [1, 0]

    def test_mark_success_and_expiry_clear_cooldown(self, monkeypatch: pytest.MonkeyPatch) -> None:
        pool = _make_pool("[]", monkeypatch)
        pool.mark_failure(0)
        assert pool._states[0].cooling
        pool.mark_success(0)
        assert not pool._states[0].cooling

        pool.mark_failure(0)
        assert pool._states[0].failed_at is not None
        pool._states[0].failed_at -= SOURCE_FAILURE_COOLDOWN_SECONDS + 1
        assert not pool._states[0].cooling


class TestInvokeWithFallback:
    async def test_switches_to_fallback_and_passes_source(self, monkeypatch: pytest.MonkeyPatch) -> None:
        pool = _make_pool(
            '[{"api_key":"k2","base_url":"https://b.example/v1","model":"backup-model"}]',
            monkeypatch,
        )

        async def run(client: Any, src: ModelSource) -> str:
            if client.api_key == "sk-primary":
                raise ConnectionError("primary down")
            return f"ok:{src.model}"

        result, index = await invoke_with_fallback(pool, run)
        assert result == "ok:backup-model"
        assert index == 1
        assert pool.ordered_candidates() == [1, 0]
        await pool.close()

    async def test_all_failures_raise_last_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        pool = _make_pool('[{"api_key":"k2","base_url":"https://b.example/v1"}]', monkeypatch)
        errors: list[Exception] = []

        async def run(client: Any) -> str:
            err = ConnectionError(f"down-{client.api_key}")
            errors.append(err)
            raise err

        with pytest.raises(ConnectionError) as exc_info:
            await invoke_with_fallback(pool, run)
        assert exc_info.value is errors[-1]
        await pool.close()
