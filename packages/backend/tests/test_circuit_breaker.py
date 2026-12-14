"""原子熔断器与按能力隔离单元测试。"""

from __future__ import annotations

import time
from typing import Any, cast

import pytest
from redis.asyncio import Redis

from src.cost_control.circuit_breaker import (
    _LUA_CAN_EXECUTE,
    _LUA_RECORD_FAILURE,
    _LUA_RECORD_SUCCESS,
    CircuitBreaker,
    CircuitState,
    get_circuit_breaker,
    reset_circuit_breakers,
    set_circuit_breaker,
)


class FakeCircuitRedis:
    """精确模拟熔断器三个原子 Lua 脚本的内存 Redis 替身。"""

    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, str]] = {}

    async def hgetall(self, key: str) -> dict[str, str]:
        return dict(self.hashes.get(key, {}))

    async def hset(self, key: str, mapping: dict[str, str] | None = None, **kwargs: Any) -> None:
        self.hashes.setdefault(key, {}).update(mapping or {})

    async def eval(self, script: str, numkeys: int, *args: Any) -> list[Any]:
        key = str(args[0])
        argv = args[numkeys:]
        store = self.hashes.setdefault(key, {})

        if script == _LUA_CAN_EXECUTE:
            now = float(argv[0])
            recovery_timeout = float(argv[1])
            probe_timeout = float(argv[2])
            state = store.get("state", "CLOSED")
            failures = int(store.get("failure_count", "0"))
            last_fail = float(store.get("last_failure_time", "0"))
            if state == "CLOSED":
                return [1, "CLOSED", failures, 0]

            def _try_probe() -> int:
                raw = store.get("half_open_probe")
                if raw is not None and (now - float(raw)) < probe_timeout:
                    return 0
                store["half_open_probe"] = str(now)
                return 1

            if state == "OPEN":
                if (now - last_fail) >= recovery_timeout:
                    store["state"] = "HALF_OPEN"
                    store["failure_count"] = str(failures)
                    store["last_failure_time"] = str(last_fail)
                    return [_try_probe(), "HALF_OPEN", failures, 1]
                return [0, "OPEN", failures, 0]
            return [_try_probe(), "HALF_OPEN", failures, 0]

        if script == _LUA_RECORD_SUCCESS:
            state = store.get("state", "CLOSED")
            failures = int(store.get("failure_count", "0"))
            if state == "HALF_OPEN":
                store["state"] = "CLOSED"
                store["failure_count"] = "0"
                store.pop("half_open_probe", None)
                return [1, "CLOSED", 1]
            if state == "CLOSED" and failures != 0:
                store["failure_count"] = "0"
                return [1, "CLOSED", 0]
            return [0, state, 0]

        if script == _LUA_RECORD_FAILURE:
            now_str = str(argv[0])
            threshold = int(argv[1])
            state = store.get("state", "CLOSED")
            failures = int(store.get("failure_count", "0")) + 1
            store["failure_count"] = str(failures)
            store["last_failure_time"] = now_str
            if state == "HALF_OPEN":
                store["state"] = "OPEN"
                store.pop("half_open_probe", None)
                return ["OPEN", failures, 1]
            if state == "OPEN":
                return ["OPEN", failures, 0]
            if failures >= threshold:
                store["state"] = "OPEN"
                return ["OPEN", failures, 1]
            store["state"] = "CLOSED"
            return ["CLOSED", failures, 0]

        raise NotImplementedError("unsupported lua script")


@pytest.fixture(autouse=True)
def _clean_registry() -> Any:
    reset_circuit_breakers()
    yield
    reset_circuit_breakers()


@pytest.mark.asyncio
async def test_closed_to_open_then_half_open_recovery() -> None:
    redis = FakeCircuitRedis()
    cb = CircuitBreaker(cast(Redis, redis), failure_threshold=2, recovery_timeout=60, probe_timeout=120)

    assert await cb.can_execute() is True
    await cb.record_failure()
    assert (await cb.snapshot())[0] == CircuitState.CLOSED
    await cb.record_failure()
    assert (await cb.snapshot())[0] == CircuitState.OPEN
    assert await cb.can_execute() is False

    # 模拟超过 recovery_timeout：首个调用者转 HALF_OPEN 并拿到唯一试探名额，并发调用被拒
    redis.hashes[cb.key]["last_failure_time"] = str(time.time() - 120)
    assert await cb.can_execute() is True
    assert await cb.can_execute() is False

    # 试探成功 → 恢复 CLOSED
    await cb.record_success()
    state, count, _ = await cb.snapshot()
    assert state == CircuitState.CLOSED
    assert count == 0


@pytest.mark.asyncio
async def test_half_open_probe_self_expires_when_holder_crashes() -> None:
    redis = FakeCircuitRedis()
    cb = CircuitBreaker(cast(Redis, redis), failure_threshold=1, recovery_timeout=10, probe_timeout=30)

    await cb.record_failure()
    redis.hashes[cb.key]["last_failure_time"] = str(time.time() - 20)
    assert await cb.can_execute() is True
    assert await cb.can_execute() is False

    # 模拟持有者崩溃超过 probe_timeout
    redis.hashes[cb.key]["half_open_probe"] = str(time.time() - 45)
    assert await cb.can_execute() is True


@pytest.mark.asyncio
async def test_capability_isolation_embed_outage_does_not_trip_chat() -> None:
    redis = FakeCircuitRedis()
    set_circuit_breaker(cast(Redis, redis), failure_threshold=2, recovery_timeout=60)

    embed_cb = get_circuit_breaker("embed")
    chat_cb = get_circuit_breaker("chat")
    media_cb = get_circuit_breaker("media")
    assert embed_cb is not None and chat_cb is not None and media_cb is not None

    await embed_cb.record_failure()
    await embed_cb.record_failure()

    assert await embed_cb.can_execute() is False
    assert await chat_cb.can_execute() is True
    assert await media_cb.can_execute() is True
