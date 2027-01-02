"""PG → Redis 单向缓存对账集成测试。

覆盖：
- Redis 键缺失 → 从 PG 回灌（pg_to_redis）
- Redis 缓存漂移 → 始终以 PG 权威行为准单向修正 Redis（绝不覆盖 PG）
- 场景在场人数与 current_count 同步校准
- 修复期间遵守角色 Tick 互斥锁（持锁跳过，无锁正常投影并释放锁）
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession
from uuid6 import uuid7

from src.core.reconcile import collect_drift, run_reconciliation
from src.core.rehydration import character_state_mapping
from src.core.state_codec import encode_state_mapping
from src.db.models import Character, CharacterState
from src.modules.town.loader import SceneLoader


@asynccontextmanager
async def _session_ctx(session: AsyncSession) -> AsyncIterator[AsyncSession]:
    yield session


async def _make_character(it_session: AsyncSession, **state_fields: object) -> CharacterState:
    char = Character(id=uuid7(), name="对账测试角色")
    state = CharacterState(character_id=char.id, **state_fields)
    it_session.add_all([char, state])
    await it_session.flush()
    return state


class TestCollectDrift:
    def test_no_drift_when_fields_match(self, it_session: AsyncSession) -> None:
        del it_session
        state = CharacterState(character_id=uuid7(), location="cafe", stamina=80, money=100)
        redis_hash = encode_state_mapping({"location": "cafe", "stamina": 80, "money": 100})
        assert collect_drift(state, redis_hash) == []

    def test_numeric_and_location_drift_detected(self, it_session: AsyncSession) -> None:
        del it_session
        state = CharacterState(character_id=uuid7(), location="cafe", stamina=80, money=100)
        redis_hash = encode_state_mapping({"location": "park", "stamina": 65, "money": 100})
        assert set(collect_drift(state, redis_hash)) == {"location", "stamina"}

    def test_redis_missing_non_empty_field_is_drift(self, it_session: AsyncSession) -> None:
        del it_session
        state = CharacterState(character_id=uuid7(), mood="happy", stamina=80)
        redis_hash = encode_state_mapping({"mood": "happy"})
        # PG 有非空 stamina=80 而 Redis 缺失，应触发漂移修复；PG 为 None/空的字段不要求落键
        assert collect_drift(state, redis_hash) == ["stamina"]


class TestUnidirectionalReconciliation:
    async def test_missing_redis_key_rehydrated_from_pg(self, it_session: AsyncSession, it_redis: Redis) -> None:
        state = await _make_character(it_session, location="library", stamina=70, money=250)

        stats = await run_reconciliation(it_redis, lambda: _session_ctx(it_session))

        assert stats["missing_keys"] == 1
        assert stats["repairs"] >= 1
        restored = await it_redis.hgetall(f"char:{state.character_id}:state")
        assert restored["location"] == "library"
        assert restored["stamina"] == "70"
        assert restored["money"] == "250"

    async def test_cache_drift_always_repairs_redis_from_pg(self, it_session: AsyncSession, it_redis: Redis) -> None:
        state = await _make_character(it_session, location="cafe", stamina=80, money=100, inventory={"coffee": 1})
        key = f"char:{state.character_id}:state"
        # 模拟陈旧或污染的 Redis 缓存：单向对账必须以 PG 为准覆盖 Redis，且不改动 PG
        await it_redis.hset(
            key,
            mapping=encode_state_mapping(  # type: ignore[arg-type]
                {"location": "park", "stamina": 55, "money": 320, "inventory": {"book": 2}}
            ),
        )

        stats = await run_reconciliation(it_redis, lambda: _session_ctx(it_session))

        assert stats["value_drift"] == 1
        redis_now = await it_redis.hgetall(key)
        assert redis_now["location"] == "cafe"
        assert redis_now["stamina"] == "80"
        assert redis_now["money"] == "100"
        await it_session.refresh(state)
        assert state.stamina == 80
        assert state.money == 100
        assert state.inventory == {"coffee": 1}

    async def test_no_drift_no_writes(self, it_session: AsyncSession, it_redis: Redis) -> None:
        state = await _make_character(it_session, location="park", stamina=90, money=500)
        key = f"char:{state.character_id}:state"
        await it_redis.hset(
            key,
            mapping=character_state_mapping(state),  # type: ignore[arg-type]
        )
        await it_redis.hset(SceneLoader.VISITORS_KEY, "park", "1")
        await it_redis.sadd(SceneLoader.SCENE_CHARACTERS_KEY.format(scene_id="park"), str(state.character_id))

        stats = await run_reconciliation(it_redis, lambda: _session_ctx(it_session))

        assert stats["repairs"] == 0
        assert stats["value_drift"] == 0
        assert stats["missing_keys"] == 0
        assert stats["scene_visitors_repairs"] == 0
        await it_session.refresh(state)
        assert state.stamina == 90


class TestPgToRedisRepairTickLock:
    async def test_repair_skipped_when_tick_lock_busy(self, it_session: AsyncSession, it_redis: Redis) -> None:
        state = await _make_character(it_session, location="park", stamina=80)
        key = f"char:{state.character_id}:state"
        await it_redis.hset(key, mapping=encode_state_mapping({"location": "cafe", "stamina": 80}))  # type: ignore[arg-type]
        await it_redis.set(f"char:tick:lock:{state.character_id}", "tick-owner", ex=30)

        stats = await run_reconciliation(it_redis, lambda: _session_ctx(it_session))

        assert stats["value_drift"] == 0
        redis_now = await it_redis.hgetall(key)
        assert redis_now["location"] == "cafe"

    async def test_repair_proceeds_and_releases_lock_when_free(self, it_session: AsyncSession, it_redis: Redis) -> None:
        state = await _make_character(it_session, location="park", stamina=80)
        key = f"char:{state.character_id}:state"
        await it_redis.hset(key, mapping=encode_state_mapping({"location": "cafe", "stamina": 80}))  # type: ignore[arg-type]

        stats = await run_reconciliation(it_redis, lambda: _session_ctx(it_session))

        assert stats["value_drift"] == 1
        redis_now = await it_redis.hgetall(key)
        assert redis_now["location"] == "park"
        assert not await it_redis.exists(f"char:tick:lock:{state.character_id}")
