"""多模型源池单元测试：持久化客户端复用、失败冷却与按序切换。"""

from __future__ import annotations

from typing import Any

import pytest

from src.config import settings
from src.llm.fallback import (
    SOURCE_FAILURE_COOLDOWN_SECONDS,
    ModelSource,
    ModelSourcePool,
    NonRetryableSourceError,
    OutputFormatError,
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

    async def test_output_format_error_does_not_cooldown_healthy_primary(self, monkeypatch: pytest.MonkeyPatch) -> None:
        pool = _make_pool('[{"api_key":"k2","base_url":"https://b.example/v1"}]', monkeypatch)
        calls = 0

        async def run(_client: Any) -> str:
            nonlocal calls
            calls += 1
            raise OutputFormatError("structured_output_parse_failed: bad json")

        with pytest.raises(OutputFormatError):
            await invoke_with_fallback(pool, run)
        # 仅格式偏差不拉黑健康主源，也不盲目切换备源
        assert calls == 1
        assert pool.ordered_candidates() == [0, 1]
        assert not pool._states[0].cooling
        await pool.close()

    async def test_non_retryable_partial_stream_error_aborts_without_splicing_backup(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pool = _make_pool('[{"api_key":"k2","base_url":"https://b.example/v1"}]', monkeypatch)
        calls = 0

        async def run(_client: Any) -> str:
            nonlocal calls
            calls += 1
            raise NonRetryableSourceError(TimeoutError("mid-stream disconnect"))

        with pytest.raises(TimeoutError, match="mid-stream disconnect"):
            await invoke_with_fallback(pool, run)
        # 已吐出半截流后严禁切备源拼接，但仍将故障源打入冷却
        assert calls == 1
        assert pool._states[0].cooling
        await pool.close()

    async def test_cancelled_error_releases_budget_without_tripping_circuit_breaker(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import src.llm.client as client_mod
        from src.llm.client import LLMClient
        from src.llm.pricing import _cost_reserved

        breaker_failures = 0
        released: list[float] = []

        class _FakeBreaker:
            async def record_failure(self) -> None:
                nonlocal breaker_failures
                breaker_failures += 1

        class _FakeBudget:
            async def release(self, amount: float, **_kwargs: Any) -> None:
                released.append(amount)

        monkeypatch.setattr(client_mod, "get_circuit_breaker", lambda _cap: _FakeBreaker())
        monkeypatch.setattr(client_mod, "get_budget_manager", lambda: _FakeBudget())

        llm = LLMClient()
        tok = _cost_reserved.set((0.05, "2026-12-27"))
        try:
            await llm._record_cost_control_failure(capability="chat", count_breaker=False)
        finally:
            _cost_reserved.reset(tok)
        await llm.close()

        assert breaker_failures == 0
        assert released == [0.05]
