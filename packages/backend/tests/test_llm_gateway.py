"""原生 AsyncOpenAI 统一网关、按能力隔离熔断与跨零点预算测试。"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
from redis.asyncio import Redis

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
from src.llm.client import LLMClient, bind_cost_scope, clear_cost_scope
from src.llm.fallback import ModelSource


@pytest.fixture(autouse=True)
def _reset_singletons() -> Iterator[None]:
    import src.cost_control.budget_manager as bm

    bm._budget_manager = None
    reset_circuit_breakers()
    clear_cost_scope()
    yield
    bm._budget_manager = None
    reset_circuit_breakers()
    clear_cost_scope()


class FakeCostRedis:
    """精确模拟预算与熔断器原子 Lua 脚本的内存 Redis 替身。"""

    def __init__(self) -> None:
        self.data: dict[str, dict[str, str]] = {}

    async def hgetall(self, key: str) -> dict[str, str]:
        return dict(self.data.get(key, {}))

    async def hset(self, key: str, mapping: dict[str, str] | None = None, **kwargs: Any) -> None:
        self.data.setdefault(key, {}).update(mapping or {})

    async def eval(self, script: str, numkeys: int, *args: Any) -> list[Any]:
        keys = [str(k) for k in args[:numkeys]]
        argv = list(args[numkeys:])
        if script == _LUA_RESERVE:
            return self._lua_reserve(keys, argv)
        if script == _LUA_SETTLE:
            return self._lua_settle(keys, argv)
        if script == _LUA_RELEASE:
            return self._lua_release(keys, argv)
        if script == _LUA_CAN_EXECUTE:
            return self._lua_cb_can(keys[0], argv)
        if script == _LUA_RECORD_SUCCESS:
            return self._lua_cb_success(keys[0])
        if script == _LUA_RECORD_FAILURE:
            return self._lua_cb_failure(keys[0], argv)
        raise NotImplementedError("unsupported lua script")

    def _inuse(self, key: str) -> tuple[float, float]:
        store = self.data.get(key, {})
        return float(store.get("cost", "0")), float(store.get("reserved", "0"))

    def _bump(self, key: str, field: str, delta: float) -> float:
        store = self.data.setdefault(key, {})
        new = float(store.get(field, "0")) + delta
        store[field] = str(int(new)) if field in ("tokens", "count") else str(new)
        return new

    def _lua_reserve(self, keys: list[str], argv: list[Any]) -> list[Any]:
        gkey, skey = keys[0], keys[1]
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

    def _lua_settle(self, keys: list[str], argv: list[Any]) -> list[Any]:
        gkey, skey = keys[0], keys[1]
        estimated, actual, tokens, sbudget = float(argv[0]), float(argv[1]), int(float(argv[2])), float(argv[3])
        for target in (gkey, skey) if sbudget > 0 else (gkey,):
            cur_r = max(0.0, float(self.data.get(target, {}).get("reserved", "0")) - estimated)
            self.data.setdefault(target, {})["reserved"] = str(cur_r)
            self._bump(target, "cost", actual)
            self._bump(target, "tokens", tokens)
            self._bump(target, "count", 1)
        return [0, float(self.data[gkey]["cost"])]

    def _lua_release(self, keys: list[str], argv: list[Any]) -> list[Any]:
        gkey, skey = keys[0], keys[1]
        estimated, sbudget = float(argv[0]), float(argv[1])

        def _rel(key: str) -> float:
            cur = max(0.0, float(self.data.get(key, {}).get("reserved", "0")) - estimated)
            self.data.setdefault(key, {})["reserved"] = str(cur)
            return cur

        gr = _rel(gkey)
        sr = _rel(skey) if sbudget > 0 else 0.0
        return [0, gr, sr]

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
        state = store.get("state", "CLOSED")
        if state == "HALF_OPEN":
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


class FakeOpenAIClient:
    """原生 AsyncOpenAI 最小替身。"""

    def __init__(
        self,
        chat_content: str = "hi",
        chat_error: Exception | None = None,
        image_url: str = "https://img.example/1.png",
    ) -> None:
        self.calls = 0
        self._chat_content = chat_content
        self._chat_error = chat_error
        self._image_url = image_url

        async def create_chat(**kwargs: Any) -> Any:
            del kwargs
            self.calls += 1
            if self._chat_error:
                raise self._chat_error
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=self._chat_content))],
                usage=SimpleNamespace(
                    prompt_tokens=100,
                    completion_tokens=20,
                    total_tokens=120,
                    prompt_tokens_details=SimpleNamespace(cached_tokens=60),
                ),
            )

        async def create_embed(**kwargs: Any) -> Any:
            del kwargs
            self.calls += 1
            return SimpleNamespace(data=[SimpleNamespace(embedding=[0.1, 0.2, 0.3, 0.4])])

        async def generate_image(**kwargs: Any) -> Any:
            del kwargs
            self.calls += 1
            return SimpleNamespace(data=[SimpleNamespace(url=self._image_url, b64_json=None)])

        self.chat = SimpleNamespace(completions=SimpleNamespace(create=create_chat))
        self.embeddings = SimpleNamespace(create=create_embed)
        self.images = SimpleNamespace(generate=generate_image)

    async def close(self) -> None:
        return None


def _make_client(fake_openai: FakeOpenAIClient) -> LLMClient:
    client = LLMClient()
    src = ModelSource(api_key="sk-test", base_url="https://api.example/v1", model="test-chat")
    pool = cast(Any, SimpleNamespace())
    pool.ordered_candidates = lambda: [0]
    pool.get_client = lambda idx: fake_openai
    pool.source = lambda idx: src
    pool.mark_success = lambda idx: None
    pool.mark_failure = lambda idx: None

    async def _noop_close() -> None:
        return None

    pool.close = _noop_close
    client._source_pool = pool
    client._embed_pool = pool
    client.openai = cast(Any, fake_openai)
    return client


async def test_uninitialized_cost_control_skips_gracefully() -> None:
    fake = FakeOpenAIClient(chat_content="hello back")
    client = _make_client(fake)
    assert await client.chat("hi") == "hello back"
    assert fake.calls == 1


async def test_chat_circuit_open_does_not_block_embed() -> None:
    redis = FakeCostRedis()
    set_circuit_breaker(cast(Redis, redis), failure_threshold=1, recovery_timeout=60)
    await redis.hset(
        "llm:circuit_breaker:chat",
        mapping={"state": "OPEN", "failure_count": "1", "last_failure_time": str(time.time())},
    )

    fake = FakeOpenAIClient()
    client = _make_client(fake)
    with pytest.raises(CircuitOpen):
        await client.chat("hi")
    assert fake.calls == 0

    vec = await client.embed("test")
    assert len(vec) == 4


async def test_generate_image_enforces_media_budget() -> None:
    redis = FakeCostRedis()
    set_circuit_breaker(cast(Redis, redis), failure_threshold=1, recovery_timeout=60)
    set_budget_manager(cast(Redis, redis), daily_budget_usd=0.01)

    fake = FakeOpenAIClient()
    client = _make_client(fake)
    with pytest.raises(BudgetExceeded):
        await client.generate_image("cat")
    assert fake.calls == 0


async def test_structured_output_validates_nested_schema() -> None:
    payload = {
        "action": "move",
        "reason": "去咖啡店",
        "planChanges": [{"planId": "p1", "action": "update", "progress": 50}],
    }
    fake = FakeOpenAIClient(chat_content=json.dumps(payload, ensure_ascii=False))
    client = _make_client(fake)
    schema = {
        "type": "object",
        "properties": {
            "action": {"type": "string"},
            "reason": {"type": "string"},
            "planChanges": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "planId": {"type": "string"},
                        "action": {"type": "string", "enum": ["update", "complete", "abandon"]},
                        "progress": {"type": "integer"},
                    },
                    "required": ["planId"],
                },
            },
        },
        "required": ["action", "reason"],
    }

    parsed = await client.structured_output("decide", schema)
    assert parsed["planChanges"][0]["planId"] == "p1"
    assert parsed["planChanges"][0]["progress"] == 50


async def test_budget_settle_across_utc_midnight_clamps_reserved_non_negative() -> None:
    redis = FakeCostRedis()
    mgr = set_budget_manager(cast(Redis, redis), daily_budget_usd=10.0)
    bind_cost_scope(character_id="char-1")

    reserved, day1 = await mgr.reserve_with_date(0.05, scope="char", identifier="char-1")
    assert reserved == 0.05
    await mgr.settle(0.05, 0.02, 500, scope="char", identifier="char-1", date_str=day1)

    day_key = f"llm:cost:{day1}"
    assert float(redis.data[day_key]["reserved"]) == 0.0
    assert float(redis.data[day_key]["cost"]) == pytest.approx(0.02)
    today_key = f"llm:cost:{datetime.now(UTC).strftime('%Y-%m-%d')}"
    assert float(redis.data.get(today_key, {}).get("reserved", "0")) >= 0.0


async def test_embed_pool_does_not_inherit_chat_fallback_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.config import settings

    monkeypatch.setattr(
        settings,
        "llm_fallback_sources",
        json.dumps([{"api_key": "sk-chat-fb", "base_url": "https://chat-fb.example/v1", "model": "gpt-chat-fb"}]),
        raising=False,
    )
    client = LLMClient()
    try:
        assert len(client._source_pool) == 2
        assert len(client._embed_pool) == 1
    finally:
        await client.close()


async def test_embed_batch_empty_returns_empty_without_api_call() -> None:
    fake = FakeOpenAIClient()
    client = _make_client(fake)
    assert await client.embed_batch([]) == []
    assert fake.calls == 0


async def test_embed_lru_cache_evicts_least_recently_used() -> None:
    fake = FakeOpenAIClient()
    client = _make_client(fake)
    client._embed_cache_max = 2

    await client.embed("a")
    await client.embed("b")
    # 命中 "a" 刷新其 LRU 顺序，"b" 成为最久未使用项
    await client.embed("a")
    await client.embed("c")

    assert list(client._embed_cache.keys()) == ["a", "c"]
    assert fake.calls == 3
