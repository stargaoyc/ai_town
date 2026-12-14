"""LLMClient 成本控制与熔断器回归测试。

验证目标：
- 熔断器与日预算检查统一挂载于 LLMClient（chat / structured_output / multimodal_structured_output）
- 未初始化成本控制单例时调用正常降级
- essential=True 用户对话超预算仍放行，后台路径拒绝
"""

import json
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
from prometheus_client import REGISTRY
from pytest import MonkeyPatch
from redis.asyncio import Redis

from src.config import settings
from src.cost_control import BudgetExceeded, CircuitOpen, set_circuit_breaker
from src.cost_control.budget_manager import (
    _LUA_RELEASE,
    _LUA_RESERVE,
    _LUA_SETTLE,
    set_budget_manager,
)
from src.cost_control.circuit_breaker import (
    _LUA_CAN_EXECUTE,
    _LUA_RECORD_FAILURE,
    _LUA_RECORD_SUCCESS,
    reset_circuit_breakers,
)
from src.llm.client import LLMClient
from src.llm.fallback import ModelSource


@pytest.fixture(autouse=True)
def _reset_cost_control_singletons() -> Iterator[None]:
    import src.cost_control.budget_manager as bm

    bm._budget_manager = None
    reset_circuit_breakers()
    yield
    bm._budget_manager = None
    reset_circuit_breakers()


class FakeRedis:
    """支持成本控制所需操作的假 Redis（hgetall/hset/pipeline/eval）

    eval 不执行 Lua，而是按脚本常量分派到等价的 Python 实现——
    预算的预留/结算/释放依赖 Lua 的原子性，测试替身只需还原其语义，
    真实原子性由 Redis 本身保证（审查 §4.8.2）。
    """

    def __init__(self) -> None:
        self.data: dict[str, dict[str, str]] = {}

    async def hgetall(self, key: str) -> dict[str, str]:
        return dict(self.data.get(key, {}))

    async def hset(self, key: str, mapping: dict[str, str] | None = None, **kwargs: Any) -> None:
        self.data.setdefault(key, {}).update(mapping or {})

    def pipeline(self) -> "FakePipeline":
        return FakePipeline(self)

    async def eval(self, script: str, numkeys: int, *args: Any) -> list[Any]:
        keys = list(args[:numkeys])
        argv = list(args[numkeys:])
        if script == _LUA_RESERVE:
            return self._lua_reserve(keys, argv)
        if script == _LUA_SETTLE:
            return self._lua_settle(keys, argv)
        if script == _LUA_RELEASE:
            return self._lua_release(keys, argv)
        if script == _LUA_CAN_EXECUTE:
            return self._lua_cb_can(str(keys[0]), argv)
        if script == _LUA_RECORD_SUCCESS:
            return self._lua_cb_success(str(keys[0]))
        if script == _LUA_RECORD_FAILURE:
            return self._lua_cb_failure(str(keys[0]), argv)
        raise NotImplementedError("FakeRedis.eval: 未支持的脚本")

    def _lua_cb_can(self, key: str, argv: list[Any]) -> list[Any]:
        store = self.data.setdefault(key, {})
        now, recovery, probe = float(argv[0]), float(argv[1]), float(argv[2])
        state = store.get("state", "CLOSED")
        failures = int(store.get("failure_count", "0"))
        last_fail = float(store.get("last_failure_time", "0"))
        if state == "CLOSED":
            return [1, "CLOSED", failures, 0]
        if state == "OPEN":
            if (now - last_fail) >= recovery:
                store["state"] = "HALF_OPEN"
                store["half_open_probe"] = str(now)
                return [1, "HALF_OPEN", failures, 1]
            return [0, "OPEN", failures, 0]
        raw = store.get("half_open_probe")
        if raw is not None and (now - float(raw)) < probe:
            return [0, "HALF_OPEN", failures, 0]
        store["half_open_probe"] = str(now)
        return [1, "HALF_OPEN", failures, 0]

    def _lua_cb_success(self, key: str) -> list[Any]:
        store = self.data.setdefault(key, {})
        if store.get("state") == "HALF_OPEN":
            store["state"] = "CLOSED"
            store["failure_count"] = "0"
            store.pop("half_open_probe", None)
            return [1, "CLOSED", 1]
        store["failure_count"] = "0"
        return [1, "CLOSED", 0]

    def _lua_cb_failure(self, key: str, argv: list[Any]) -> list[Any]:
        store = self.data.setdefault(key, {})
        now_str, threshold = str(argv[0]), int(argv[1])
        failures = int(store.get("failure_count", "0")) + 1
        store["failure_count"] = str(failures)
        store["last_failure_time"] = now_str
        if store.get("state") == "HALF_OPEN" or failures >= threshold:
            store["state"] = "OPEN"
            store.pop("half_open_probe", None)
            return ["OPEN", failures, 1]
        store["state"] = "CLOSED"
        return ["CLOSED", failures, 0]

    def _inuse(self, key: str) -> tuple[float, float]:
        store = self.data.get(key, {})
        return float(store.get("cost", "0")), float(store.get("reserved", "0"))

    def _bump(self, key: str, field: str, delta: float) -> float:
        store = self.data.setdefault(key, {})
        new = float(store.get(field, "0")) + delta
        store[field] = str(int(new)) if field in ("tokens", "count") else str(new)
        return new

    def _lua_reserve(self, keys: list[Any], argv: list[Any]) -> list[Any]:
        gkey, skey = str(keys[0]), str(keys[1])
        cost, gbudget, sbudget = float(argv[0]), float(argv[1]), float(argv[2])
        gc, gr = self._inuse(gkey)
        if gc + gr + cost > gbudget:
            return [1, gc, gr, "global"]
        if sbudget > 0:
            sc, sr = self._inuse(skey)
            if sc + sr + cost > sbudget:
                return [1, sc, sr, "scope"]
        self._bump(gkey, "reserved", cost)
        if sbudget > 0:
            self._bump(skey, "reserved", cost)
        return [0, gc, gr + cost, "ok"]

    def _lua_settle(self, keys: list[Any], argv: list[Any]) -> list[Any]:
        gkey, skey = str(keys[0]), str(keys[1])
        estimated, actual, tokens = float(argv[0]), float(argv[1]), int(float(argv[2]))
        sbudget = float(argv[3])
        self._bump(gkey, "reserved", -estimated)
        gc = self._bump(gkey, "cost", actual)
        self._bump(gkey, "tokens", tokens)
        self._bump(gkey, "count", 1)
        if sbudget > 0:
            self._bump(skey, "reserved", -estimated)
            self._bump(skey, "cost", actual)
            self._bump(skey, "tokens", tokens)
            self._bump(skey, "count", 1)
        return [0, gc]

    def _lua_release(self, keys: list[Any], argv: list[Any]) -> list[Any]:
        gkey, skey = str(keys[0]), str(keys[1])
        estimated, sbudget = float(argv[0]), float(argv[1])

        def _rel(key: str) -> float:
            cur = float(self.data.get(key, {}).get("reserved", "0"))
            new = 0.0 if cur <= 0 else max(0.0, cur - estimated)
            self.data.setdefault(key, {})["reserved"] = str(new)
            return new

        gr = _rel(gkey)
        sr = _rel(skey) if sbudget > 0 else 0.0
        return [0, gr, sr]


class FakePipeline:
    def __init__(self, redis: FakeRedis) -> None:
        self.redis = redis
        self._ops: list[tuple[str, str, str, int | float]] = []

    def hincrby(self, key: str, field: str, amount: int) -> "FakePipeline":
        self._ops.append(("hincrby", key, field, amount))
        return self

    def hincrbyfloat(self, key: str, field: str, amount: float) -> "FakePipeline":
        self._ops.append(("hincrbyfloat", key, field, amount))
        return self

    def expire(self, key: str, ttl: int) -> "FakePipeline":
        self._ops.append(("expire", key, "", ttl))
        return self

    async def execute(self) -> list[Any]:
        results: list[Any] = []
        for kind, key, field, amount in self._ops:
            store = self.redis.data.setdefault(key, {})
            new: int | float
            if kind == "hincrby":
                new = int(store.get(field, "0")) + int(amount)
                store[field] = str(new)
                results.append(new)
            elif kind == "hincrbyfloat":
                new = float(store.get(field, "0.0")) + float(amount)
                store[field] = str(new)
                results.append(new)
            else:  # expire
                results.append(True)
        return results


class FakeChatResponse:
    def __init__(self, content: str, metadata: dict[str, Any] | None = None) -> None:
        self.content = content
        self.response_metadata = metadata or {}


class FakeChatLLM:
    """兼容原生 AsyncOpenAI.chat.completions.create 接口的测试替身。"""

    def __init__(
        self,
        response: FakeChatResponse | None = None,
        error: Exception | None = None,
    ) -> None:
        self.response = response
        self.error = error
        self.calls = 0

        async def _create(**kwargs: Any) -> Any:
            self.calls += 1
            if self.error:
                raise self.error
            if kwargs.get("response_format"):
                text = json.dumps({"action": "move", "reason": "test"})
                prompt_tokens, completion_tokens = 10, 5
            else:
                assert self.response is not None
                text = self.response.content
                tu = (self.response.response_metadata or {}).get("token_usage") or {}
                prompt_tokens = int(tu.get("prompt_tokens", 0))
                completion_tokens = int(tu.get("completion_tokens", 0))
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=text))],
                usage=SimpleNamespace(
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    total_tokens=prompt_tokens + completion_tokens,
                    prompt_tokens_details=SimpleNamespace(cached_tokens=0),
                ),
            )

        self.chat = SimpleNamespace(completions=SimpleNamespace(create=_create))

    async def close(self) -> None:
        return None


_DECISION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "action": {"type": "string"},
        "reason": {"type": "string"},
    },
    "required": ["action", "reason"],
}


def _make_client(fake_llm: FakeChatLLM) -> LLMClient:
    client = LLMClient()
    src = ModelSource(api_key="sk-test", base_url="https://api.example/v1", model=settings.model_chat)
    pool = cast(Any, SimpleNamespace())
    pool.ordered_candidates = lambda: [0]
    pool.get_client = lambda index: fake_llm
    pool.source = lambda index: src
    pool.mark_success = lambda index: None
    pool.mark_failure = lambda index: None

    async def _noop_close() -> None:
        return None

    pool.close = _noop_close
    client._source_pool = pool
    return client


def _today_key() -> str:
    return f"llm:cost:{datetime.now(UTC).strftime('%Y-%m-%d')}"


async def test_uninitialized_cost_control_skips_gracefully() -> None:
    # 不调用 set_budget_manager / set_circuit_breaker（模拟 embedding worker 独立进程）
    fake_llm = FakeChatLLM(response=FakeChatResponse("hi"))
    client = _make_client(fake_llm)

    result = await client.chat("hello")

    assert result == "hi"
    assert fake_llm.calls == 1


async def test_chat_circuit_open_raises_and_skips_llm() -> None:
    redis = FakeRedis()
    set_circuit_breaker(cast(Redis, redis), failure_threshold=1, recovery_timeout=60)
    await redis.hset(
        "llm:circuit_breaker:chat",
        mapping={
            "state": "OPEN",
            "failure_count": "1",
            "last_failure_time": str(time.time()),
        },
    )
    fake_llm = FakeChatLLM(response=FakeChatResponse("hi"))
    client = _make_client(fake_llm)

    with pytest.raises(CircuitOpen):
        await client.chat("hello")

    assert fake_llm.calls == 0


async def test_chat_budget_exceeded_raises_and_skips_llm() -> None:
    redis = FakeRedis()
    set_budget_manager(cast(Redis, redis), daily_budget_usd=1.0)
    # 预置已用成本 = 预算（used >= budget）
    await redis.hset(_today_key(), mapping={"tokens": "1000", "cost": "1.0", "count": "1"})
    fake_llm = FakeChatLLM(response=FakeChatResponse("hi"))
    client = _make_client(fake_llm)

    with pytest.raises(BudgetExceeded):
        await client.chat("hello")

    assert fake_llm.calls == 0


async def test_chat_success_records_usage() -> None:
    redis = FakeRedis()
    set_budget_manager(cast(Redis, redis), daily_budget_usd=10.0)
    set_circuit_breaker(cast(Redis, redis), failure_threshold=5, recovery_timeout=60)
    fake_llm = FakeChatLLM(
        response=FakeChatResponse(
            "hi",
            metadata={"token_usage": {"prompt_tokens": 10, "completion_tokens": 5}},
        )
    )
    client = _make_client(fake_llm)

    result = await client.chat("hello")

    assert result == "hi"
    usage = await redis.hgetall(_today_key())
    assert usage["tokens"] == "15"
    assert usage["count"] == "1"
    assert float(usage["cost"]) > 0


async def test_chat_failure_records_breaker_failure() -> None:
    redis = FakeRedis()
    set_circuit_breaker(cast(Redis, redis), failure_threshold=2, recovery_timeout=60)
    fake_llm = FakeChatLLM(error=RuntimeError("boom"))
    client = _make_client(fake_llm)

    with pytest.raises(RuntimeError):
        await client.chat("hello")

    state = await redis.hgetall("llm:circuit_breaker:chat")
    assert state["state"] == "CLOSED"
    assert state["failure_count"] == "1"


async def test_chat_failure_reaches_threshold_opens_breaker() -> None:
    redis = FakeRedis()
    set_circuit_breaker(cast(Redis, redis), failure_threshold=1, recovery_timeout=60)
    fake_llm = FakeChatLLM(error=RuntimeError("boom"))
    client = _make_client(fake_llm)

    with pytest.raises(RuntimeError):
        await client.chat("hello")

    state = await redis.hgetall("llm:circuit_breaker:chat")
    assert state["state"] == "OPEN"
    assert state["failure_count"] == "1"


async def test_structured_output_circuit_open_raises() -> None:
    redis = FakeRedis()
    set_circuit_breaker(cast(Redis, redis), failure_threshold=1, recovery_timeout=60)
    await redis.hset(
        "llm:circuit_breaker:chat",
        mapping={
            "state": "OPEN",
            "failure_count": "1",
            "last_failure_time": str(time.time()),
        },
    )
    fake_llm = FakeChatLLM()
    client = _make_client(fake_llm)

    with pytest.raises(CircuitOpen):
        await client.structured_output("decide", _DECISION_SCHEMA)

    assert fake_llm.calls == 0


async def test_structured_output_success_records_usage() -> None:
    redis = FakeRedis()
    set_budget_manager(cast(Redis, redis), daily_budget_usd=10.0)
    fake_llm = FakeChatLLM()
    client = _make_client(fake_llm)

    result = await client.structured_output("decide", _DECISION_SCHEMA)

    assert result == {"action": "move", "reason": "test"}
    usage = await redis.hgetall(_today_key())
    assert usage["count"] == "1"
    assert int(usage["tokens"]) > 0


async def test_chat_with_usage_returns_real_tokens() -> None:
    fake_llm = FakeChatLLM(
        response=FakeChatResponse(
            "hi",
            metadata={"token_usage": {"prompt_tokens": 10, "completion_tokens": 5}},
        )
    )
    client = _make_client(fake_llm)

    content, usage = await client.chat_with_usage("hello")

    assert content == "hi"
    assert usage.prompt_tokens == 10
    assert usage.completion_tokens == 5
    assert usage.total_tokens == 15
    assert usage.cost > 0


async def test_structured_output_with_usage_returns_real_tokens() -> None:
    fake_llm = FakeChatLLM()
    client = _make_client(fake_llm)

    result, usage = await client.structured_output_with_usage("decide", _DECISION_SCHEMA)

    assert result == {"action": "move", "reason": "test"}
    assert usage.total_tokens == 15
    assert usage.cost > 0


async def test_structured_output_parse_failure_retries_once(monkeypatch: MonkeyPatch) -> None:
    """解析失败时同 prompt 重试一次，二次成功正常返回。"""
    from pydantic import BaseModel

    import src.llm.client as client_module

    class _Parsed(BaseModel):
        action: str = "move"
        reason: str = "test"

    attempts: list[int] = []

    async def fake_invoke(pool: Any, fn: Any) -> tuple[Any, int]:
        del pool, fn
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("structured_output_parse_failed: bad json")
        raw = SimpleNamespace(
            usage=SimpleNamespace(
                prompt_tokens=10,
                completion_tokens=5,
                total_tokens=15,
                prompt_tokens_details=SimpleNamespace(cached_tokens=0),
            )
        )
        return (_Parsed(), raw, settings.model_chat), 0

    monkeypatch.setattr(client_module, "invoke_with_fallback", fake_invoke)
    fake_llm = FakeChatLLM()
    client = _make_client(fake_llm)

    result, usage = await client.structured_output_with_usage("decide", _DECISION_SCHEMA)

    assert len(attempts) == 2
    assert result == {"action": "move", "reason": "test"}
    assert usage.total_tokens == 15


async def test_structured_output_second_parse_failure_propagates(monkeypatch: MonkeyPatch) -> None:
    """连续两次解析失败时如实抛出，不无限重试。"""
    import src.llm.client as client_module

    async def always_fail(pool: Any, fn: Any) -> tuple[Any, int]:
        del pool, fn
        raise RuntimeError("structured_output_parse_failed: bad json")

    monkeypatch.setattr(client_module, "invoke_with_fallback", always_fail)
    fake_llm = FakeChatLLM()
    client = _make_client(fake_llm)

    with pytest.raises(RuntimeError, match="structured_output_parse_failed"):
        await client.structured_output_with_usage("decide", _DECISION_SCHEMA)


def _llm_call_total(model: str, status: str) -> float:
    value = REGISTRY.get_sample_value("ai_town_llm_call_total", {"model": model, "status": status})
    return value or 0.0


def _chat_call_total(status: str) -> float:
    """档位体系收敛后 metrics label 统一为 settings.model_chat"""
    return _llm_call_total(settings.model_chat, status)


async def test_multimodal_structured_budget_exceeded_raises_and_skips_llm() -> None:
    """：多模态结构化输出调用前必须过日预算检查"""
    redis = FakeRedis()
    set_budget_manager(cast(Redis, redis), daily_budget_usd=1.0)
    # 预置已用成本 = 预算（used >= budget）
    await redis.hset(_today_key(), mapping={"tokens": "1000", "cost": "1.0", "count": "1"})
    fake_llm = FakeChatLLM()
    client = _make_client(fake_llm)

    with pytest.raises(BudgetExceeded):
        await client.multimodal_structured_output("看看这张图", _DECISION_SCHEMA)

    assert fake_llm.calls == 0


async def test_multimodal_structured_success_records_usage_and_counters() -> None:
    """：成功路径入账预算账本并递增 LLM 调用计数"""
    redis = FakeRedis()
    set_budget_manager(cast(Redis, redis), daily_budget_usd=10.0)
    calls_before = _chat_call_total("success")
    fake_llm = FakeChatLLM()
    client = _make_client(fake_llm)

    result = await client.multimodal_structured_output("看看这张图", _DECISION_SCHEMA)

    assert result == {"action": "move", "reason": "test"}
    usage = await redis.hgetall(_today_key())
    # include_raw 替身回传真实用量 10+5，证明走的是真实用量而非 char//2 估算
    assert usage["tokens"] == "15"
    assert usage["count"] == "1"
    assert float(usage["cost"]) > 0
    assert _chat_call_total("success") == calls_before + 1


async def test_multimodal_structured_failure_traces_langfuse_error(monkeypatch: MonkeyPatch) -> None:
    """：失败路径记熔断失败并上报 Langfuse 错误追踪"""
    import src.llm.client as client_module
    import src.observability.langfuse_tracing as tracing_module

    redis = FakeRedis()
    set_circuit_breaker(cast(Redis, redis), failure_threshold=2, recovery_timeout=60)
    errors: list[dict[str, Any]] = []

    def fake_trace_llm_error(**kwargs: Any) -> None:
        errors.append(kwargs)

    async def raise_boom(pool: Any, fn: Any) -> tuple[dict[str, Any], int]:
        raise RuntimeError("boom")

    monkeypatch.setattr(tracing_module, "trace_llm_error", fake_trace_llm_error)
    # 结构化路径经 with_structured_output 调用，FakeChatLLM.error 不生效，直接在源池调用处注入异常
    monkeypatch.setattr(client_module, "invoke_with_fallback", raise_boom)
    failed_before = _chat_call_total("failed")
    fake_llm = FakeChatLLM(error=RuntimeError("boom"))
    client = _make_client(fake_llm)

    with pytest.raises(RuntimeError):
        await client.multimodal_structured_output("看看这张图", _DECISION_SCHEMA)

    assert len(errors) == 1
    assert errors[0]["model"] == settings.model_chat
    assert isinstance(errors[0]["error"], RuntimeError)
    assert _chat_call_total("failed") == failed_before + 1
    state = await redis.hgetall("llm:circuit_breaker:chat")
    assert state["failure_count"] == "1"


async def test_chat_with_usage_essential_bypasses_budget_exceeded() -> None:
    """：超预算时用户对话路径（essential=True）放行，小镇不停摆"""
    redis = FakeRedis()
    set_budget_manager(cast(Redis, redis), daily_budget_usd=1.0)
    await redis.hset(_today_key(), mapping={"tokens": "1000", "cost": "1.0", "count": "1"})
    fake_llm = FakeChatLLM(
        response=FakeChatResponse(
            "hi",
            metadata={"token_usage": {"prompt_tokens": 10, "completion_tokens": 5}},
        )
    )
    client = _make_client(fake_llm)

    content, usage = await client.chat_with_usage("hello")

    assert content == "hi"
    assert usage.total_tokens == 15
    assert fake_llm.calls == 1


async def test_chat_non_essential_blocks_when_budget_exceeded() -> None:
    """：超预算时后台路径（chat, essential=False）仍拒绝"""
    redis = FakeRedis()
    set_budget_manager(cast(Redis, redis), daily_budget_usd=1.0)
    await redis.hset(_today_key(), mapping={"tokens": "1000", "cost": "1.0", "count": "1"})
    fake_llm = FakeChatLLM(response=FakeChatResponse("hi"))
    client = _make_client(fake_llm)

    with pytest.raises(BudgetExceeded):
        await client.chat("hello")

    assert fake_llm.calls == 0


async def test_budget_tier_warning_reported() -> None:
    """：check_budget 返回分级 tier 供 Tick 循环降频"""
    redis = FakeRedis()
    set_budget_manager(cast(Redis, redis), daily_budget_usd=10.0, warning_threshold=0.8)
    await redis.hset(_today_key(), mapping={"tokens": "1000", "cost": "8.0", "count": "1"})

    from src.cost_control import get_budget_manager

    status = await get_budget_manager().check_budget()

    assert status["tier"] == "warning"
    assert status["warning"] is True
    assert status["exceeded"] is False

    await redis.hset(_today_key(), mapping={"tokens": "1000", "cost": "10.0", "count": "1"})
    status = await get_budget_manager().check_budget()
    assert status["tier"] == "exceeded"
