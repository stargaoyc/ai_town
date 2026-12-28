"""LLM 调用熔断器：按能力隔离 + Redis Lua 原子状态机。

状态机：
- CLOSED:    正常放行，累计连续失败数；成功则清零。
- OPEN:      熔断中，拒绝调用；超过 recovery_timeout 后原子切换为 HALF_OPEN 并抢占试探名额。
- HALF_OPEN: 仅持有未过期试探名额的单个调用放行；成功 → CLOSED，失败 → OPEN。

按能力隔离（chat / embed / media）使用独立 Redis 键 ``llm:circuit_breaker:{capability}``，
避免 Embedding 或媒体上游抖动级联熔断核心对话链路。
"""

from __future__ import annotations

import time
from enum import StrEnum

from redis.asyncio import Redis
from structlog import get_logger

from src.observability.metrics import LLM_CIRCUIT_STATE

logger = get_logger(__name__)

_CB_KEY_PREFIX = "llm:circuit_breaker"
DEFAULT_CAPABILITY = "chat"


class CircuitState(StrEnum):
    """熔断器状态"""

    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


_STATE_GAUGE_VALUE: dict[CircuitState, float] = {
    CircuitState.CLOSED: 0.0,
    CircuitState.HALF_OPEN: 1.0,
    CircuitState.OPEN: 2.0,
}


class CircuitOpen(Exception):
    """熔断器处于 OPEN 状态或 HALF_OPEN 试探名额被占用时抛出。"""

    def __init__(
        self,
        state: str = "OPEN",
        failure_count: int = 0,
        last_failure_time: float = 0.0,
        capability: str = DEFAULT_CAPABILITY,
    ) -> None:
        self.state = state
        self.failure_count = failure_count
        self.last_failure_time = last_failure_time
        self.capability = capability
        super().__init__(
            f"Circuit breaker OPEN [{capability}]: failures={failure_count} last_failure_ts={last_failure_time}"
        )


# 原子检查并执行 OPEN -> HALF_OPEN 转换与试探名额抢占
# ARGV: [now, recovery_timeout, probe_timeout]
# 返回: {allowed(0|1), state_str, failure_count, transitioned_to_half_open(0|1)}
_LUA_CAN_EXECUTE = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local recovery_timeout = tonumber(ARGV[2])
local probe_timeout = tonumber(ARGV[3])

local state = redis.call('HGET', key, 'state') or 'CLOSED'
local failures = tonumber(redis.call('HGET', key, 'failure_count') or '0')
local last_fail = tonumber(redis.call('HGET', key, 'last_failure_time') or '0')

if state == 'CLOSED' then
  return {1, 'CLOSED', failures, 0}
end

local function try_take_probe()
  local v = redis.call('HGET', key, 'half_open_probe')
  if v then
    local ts = tonumber(v)
    if ts and (now - ts) < probe_timeout then
      return 0
    end
  end
  redis.call('HSET', key, 'half_open_probe', ARGV[1])
  return 1
end

if state == 'OPEN' then
  if (now - last_fail) >= recovery_timeout then
    redis.call(
      'HSET', key, 'state', 'HALF_OPEN',
      'failure_count', tostring(failures), 'last_failure_time', tostring(last_fail)
    )
    local ok = try_take_probe()
    return {ok, 'HALF_OPEN', failures, 1}
  end
  return {0, 'OPEN', failures, 0}
end

local ok = try_take_probe()
return {ok, 'HALF_OPEN', failures, 0}
"""

# 原子记录成功：HALF_OPEN -> CLOSED，CLOSED 清零失败计数
# 返回: {changed(0|1), new_state, recovered_from_half_open(0|1)}
_LUA_RECORD_SUCCESS = """
local key = KEYS[1]
local state = redis.call('HGET', key, 'state') or 'CLOSED'
local failures = tonumber(redis.call('HGET', key, 'failure_count') or '0')

if state == 'HALF_OPEN' then
  redis.call('HSET', key, 'state', 'CLOSED', 'failure_count', '0')
  redis.call('HDEL', key, 'half_open_probe')
  return {1, 'CLOSED', 1}
end

if state == 'CLOSED' and failures ~= 0 then
  redis.call('HSET', key, 'failure_count', '0')
  return {1, 'CLOSED', 0}
end

return {0, state, 0}
"""

# 原子记录失败：递增 failure_count，达阈值或 HALF_OPEN 失败时转 OPEN
# ARGV: [now, failure_threshold]
# 返回: {new_state, new_failure_count, opened_now(0|1)}
_LUA_RECORD_FAILURE = """
local key = KEYS[1]
local now = ARGV[1]
local threshold = tonumber(ARGV[2])

local state = redis.call('HGET', key, 'state') or 'CLOSED'
local failures = tonumber(redis.call('HGET', key, 'failure_count') or '0') + 1

if state == 'HALF_OPEN' then
  redis.call('HSET', key, 'state', 'OPEN', 'failure_count', tostring(failures), 'last_failure_time', now)
  redis.call('HDEL', key, 'half_open_probe')
  return {'OPEN', failures, 1}
end

if state == 'OPEN' then
  redis.call('HSET', key, 'failure_count', tostring(failures), 'last_failure_time', now)
  return {'OPEN', failures, 0}
end

if failures >= threshold then
  redis.call('HSET', key, 'state', 'OPEN', 'failure_count', tostring(failures), 'last_failure_time', now)
  return {'OPEN', failures, 1}
end

redis.call('HSET', key, 'state', 'CLOSED', 'failure_count', tostring(failures), 'last_failure_time', now)
return {'CLOSED', failures, 0}
"""


class CircuitBreaker:
    """按能力隔离的原子 Redis 熔断器。"""

    def __init__(
        self,
        redis: Redis,
        failure_threshold: int = 5,
        recovery_timeout: int = 60,
        probe_timeout: int = 120,
        capability: str = DEFAULT_CAPABILITY,
    ) -> None:
        self.redis = redis
        self.failure_threshold = failure_threshold
        self.recovery_timeout = recovery_timeout
        self.probe_timeout = probe_timeout
        self.capability = capability
        self.key = f"{_CB_KEY_PREFIX}:{capability}"

    @staticmethod
    def _decode_str(raw: object, default: str = "") -> str:
        if raw is None:
            return default
        return raw.decode("utf-8") if isinstance(raw, bytes | bytearray) else str(raw)

    async def snapshot(self) -> tuple[CircuitState, int, float]:
        """读取当前熔断器状态快照（只读）。"""
        raw = await self.redis.hgetall(self.key)
        if not raw:
            return CircuitState.CLOSED, 0, 0.0
        decoded = {self._decode_str(k): self._decode_str(v) for k, v in raw.items()}
        try:
            state = CircuitState(decoded.get("state", "CLOSED"))
        except ValueError:
            state = CircuitState.CLOSED
        try:
            failure_count = int(decoded.get("failure_count", "0") or 0)
        except (TypeError, ValueError):
            failure_count = 0
        try:
            last_failure_time = float(decoded.get("last_failure_time", "0.0") or 0.0)
        except (TypeError, ValueError):
            last_failure_time = 0.0
        return state, failure_count, last_failure_time

    def _observe_state(self, state_str: str) -> None:
        try:
            st = CircuitState(state_str)
        except ValueError:
            st = CircuitState.CLOSED
        LLM_CIRCUIT_STATE.labels(capability=self.capability).set(_STATE_GAUGE_VALUE[st])

    async def can_execute(self) -> bool:
        """原子判定当前是否允许执行调用。"""
        now = time.time()
        result = await self.redis.eval(
            _LUA_CAN_EXECUTE,
            1,
            self.key,
            str(now),
            str(self.recovery_timeout),
            str(self.probe_timeout),
        )
        allowed = bool(int(result[0]))
        state_str = self._decode_str(result[1], "CLOSED")
        failures = int(result[2])
        transitioned = bool(int(result[3]))
        self._observe_state(state_str)
        if transitioned and allowed:
            logger.info(
                "circuit_breaker_half_open",
                capability=self.capability,
                failure_count=failures,
                recovery_timeout=self.recovery_timeout,
            )
        return allowed

    async def record_success(self) -> None:
        """原子记录成功调用并在必要时恢复 CLOSED。"""
        result = await self.redis.eval(_LUA_RECORD_SUCCESS, 1, self.key)
        state_str = self._decode_str(result[1], "CLOSED")
        recovered = bool(int(result[2]))
        self._observe_state(state_str)
        if recovered:
            logger.info("circuit_breaker_recovered", capability=self.capability, state="CLOSED")

    async def record_failure(self) -> None:
        """原子递增失败计数，达阈值或半开试探失败时进入 OPEN。"""
        now = time.time()
        result = await self.redis.eval(
            _LUA_RECORD_FAILURE,
            1,
            self.key,
            str(now),
            str(self.failure_threshold),
        )
        state_str = self._decode_str(result[0], "CLOSED")
        new_count = int(result[1])
        opened_now = bool(int(result[2]))
        self._observe_state(state_str)
        if opened_now:
            logger.warning(
                "circuit_breaker_opened",
                capability=self.capability,
                failure_count=new_count,
                threshold=self.failure_threshold,
            )
        else:
            logger.info(
                "circuit_breaker_failure_recorded",
                capability=self.capability,
                state=state_str,
                failure_count=new_count,
                threshold=self.failure_threshold,
            )


# === 按能力隔离的熔断器注册表 ===

_breakers: dict[str, CircuitBreaker] = {}
_breaker_config: tuple[Redis, int, int, int] | None = None


def set_circuit_breaker(
    redis: Redis,
    failure_threshold: int = 5,
    recovery_timeout: int = 60,
    probe_timeout: int = 120,
) -> None:
    """初始化熔断器配置并预建核心能力实例（chat / embed / media）。"""
    global _breaker_config
    _breaker_config = (redis, failure_threshold, recovery_timeout, probe_timeout)
    _breakers.clear()
    for cap in ("chat", "embed", "media"):
        _breakers[cap] = CircuitBreaker(
            redis,
            failure_threshold=failure_threshold,
            recovery_timeout=recovery_timeout,
            probe_timeout=probe_timeout,
            capability=cap,
        )
        LLM_CIRCUIT_STATE.labels(capability=cap).set(0.0)


def get_circuit_breaker(capability: str = DEFAULT_CAPABILITY) -> CircuitBreaker | None:
    """获取指定能力的熔断器实例；未初始化时返回 None。"""
    if capability in _breakers:
        return _breakers[capability]
    if _breaker_config is None:
        return None
    redis, threshold, recovery, probe = _breaker_config
    cb = CircuitBreaker(
        redis,
        failure_threshold=threshold,
        recovery_timeout=recovery,
        probe_timeout=probe,
        capability=capability,
    )
    _breakers[capability] = cb
    return cb


def reset_circuit_breakers() -> None:
    """重置全局熔断器注册表（仅供测试隔离）。"""
    global _breaker_config
    _breakers.clear()
    _breaker_config = None
