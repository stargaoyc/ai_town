"""回归测试：启动时 PG→Redis 状态回灌

验证 rehydrate_states 的编排逻辑：
- 缺失的 char:{id}:state 从 PG 回灌，已存在的跳过
- 缺失的 world:state 从最新快照回灌，已存在的跳过
"""

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

from pytest import MonkeyPatch
from redis.asyncio import Redis

from src.core import rehydration

_CHAR_ID = UUID("01964000-0000-7000-8000-000000000001")


class FakeRedis:
    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, Any]] = {}
        self.hset_calls: list[tuple[str, dict[str, Any]]] = []
        self.sets: dict[str, set[str]] = {}
        self.deleted_keys: list[str] = []

    async def exists(self, key: str) -> int:
        return 1 if key in self.hashes else 0

    async def hset(self, key: str, mapping: dict[str, Any] | None = None, **kwargs: Any) -> None:
        self.hset_calls.append((key, mapping or {}))

    async def delete(self, *keys: str) -> int:
        for key in keys:
            self.deleted_keys.append(key)
            self.hashes.pop(key, None)
            self.sets.pop(key, None)
        return len(keys)

    async def sadd(self, key: str, *members: str) -> int:
        self.sets.setdefault(key, set()).update(members)
        return len(members)

    def pipeline(self, transaction: bool = False) -> "FakePipe":
        return FakePipe(self)


class FakePipe:
    """批量写直接落到 hashes/sets（不进 hset_calls，保持旧断言口径）"""

    def __init__(self, parent: FakeRedis) -> None:
        self._parent = parent
        self._ops: list[tuple[str, tuple[Any, ...]]] = []

    def delete(self, *keys: str) -> "FakePipe":
        self._ops.append(("delete", keys))
        return self

    def sadd(self, key: str, *members: str) -> "FakePipe":
        self._ops.append(("sadd", (key, members)))
        return self

    def hset(
        self,
        key: str,
        field: str | None = None,
        value: str | None = None,
        mapping: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> "FakePipe":
        if field is not None:
            mapping = {field: value or ""}
        self._ops.append(("hset", (key, mapping or {})))
        return self

    async def execute(self) -> list[int]:
        for name, args in self._ops:
            if name == "delete":
                await self._parent.delete(*args)
            elif name == "sadd":
                key, members = args
                await self._parent.sadd(key, *members)
            else:
                key, mapping = args
                self._parent.hashes.setdefault(key, {}).update(mapping)
        applied = len(self._ops)
        self._ops.clear()
        return [1] * applied


class FakeSession:
    pass


class FakeCtx:
    async def __aenter__(self) -> FakeSession:
        return FakeSession()

    async def __aexit__(self, *args: Any) -> bool:
        return False


class FakeSessionFactory:
    def __call__(self) -> FakeCtx:
        return FakeCtx()


def _fake_char_state(**overrides: Any) -> SimpleNamespace:
    base = {
        "character_id": _CHAR_ID,
        "location": "home",
        "stamina": 80,
        "satiety": 60,
        "mood": "calm",
        "money": 500,
        "inventory": {"coffee": 1},
        "current_action": None,
        "phone_battery": 75,
        "social_energy": 60,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _patch_repos(monkeypatch: MonkeyPatch, char_states: list[Any], snapshot: Any) -> None:
    class FakeCharRepo:
        def __init__(self, session: Any) -> None:
            pass

        async def get_all_states(self) -> list[Any]:
            return char_states

    class FakeSnapshotRepo:
        def __init__(self, session: Any) -> None:
            pass

        async def get_latest(self) -> Any:
            return snapshot

    monkeypatch.setattr(rehydration, "CharacterRepository", FakeCharRepo)
    monkeypatch.setattr(rehydration, "WorldSnapshotRepository", FakeSnapshotRepo)
    monkeypatch.setattr(rehydration, "db", SimpleNamespace(session=FakeSessionFactory()))


async def test_rehydrate_restores_missing_character_state(monkeypatch: MonkeyPatch) -> None:
    redis = FakeRedis()
    _patch_repos(monkeypatch, [_fake_char_state()], None)

    await rehydration.rehydrate_states(cast(Redis, redis))

    assert len(redis.hset_calls) == 1
    key, mapping = redis.hset_calls[0]
    assert key == f"char:{_CHAR_ID}:state"
    assert mapping["money"] == "500"
    assert mapping["inventory"] == '{"coffee": 1}'
    assert "current_action" not in mapping  # None 值不落 Redis


async def test_rehydrate_skips_existing_character_state(monkeypatch: MonkeyPatch) -> None:
    redis = FakeRedis()
    redis.hashes[f"char:{_CHAR_ID}:state"] = {"money": "999"}
    _patch_repos(monkeypatch, [_fake_char_state()], None)

    await rehydration.rehydrate_states(cast(Redis, redis))

    assert redis.hset_calls == []


async def test_rehydrate_restores_world_state_from_snapshot(monkeypatch: MonkeyPatch) -> None:
    redis = FakeRedis()
    snapshot = SimpleNamespace(
        tick_id=1234,
        world_time=datetime(2026, 8, 20, 12, 0, tzinfo=UTC),
        weather="rainy",
    )
    _patch_repos(monkeypatch, [], snapshot)

    await rehydration.rehydrate_states(cast(Redis, redis))

    # 同步回灌 world:state:time 与 world:state，并将 UTC TIMESTAMPTZ 归一化为 WORLD_TIMEZONE (+08:00)
    calls_by_key = dict(redis.hset_calls)
    assert set(calls_by_key) == {"world:state:time", "world:state"}
    time_mapping = calls_by_key["world:state:time"]
    assert time_mapping["tick_id"] == "1234"
    assert time_mapping["world_time"] == "2026-08-20T20:00:00+08:00"
    assert time_mapping["day_phase"] == "evening"
    assert time_mapping["season"] == "summer"

    state_mapping = calls_by_key["world:state"]
    assert state_mapping["tick_id"] == "1234"
    assert state_mapping["weather"] == "rainy"
    assert state_mapping["world_time"] == "2026-08-20T20:00:00+08:00"
    assert state_mapping["day_phase"] == "evening"
    assert state_mapping["season"] == "summer"


async def test_rehydrate_skips_existing_world_state(monkeypatch: MonkeyPatch) -> None:
    redis = FakeRedis()
    redis.hashes["world:state"] = {"tick_id": "999"}
    snapshot = SimpleNamespace(tick_id=1234, world_time=None, weather=None)
    _patch_repos(monkeypatch, [], snapshot)

    await rehydration.rehydrate_states(cast(Redis, redis))

    assert redis.hset_calls == []


async def test_rehydrate_rebuilds_scene_occupancy(monkeypatch: MonkeyPatch) -> None:
    """：启动回灌必须从 PG location 重建场景占用三件套"""
    redis = FakeRedis()
    states = [
        _fake_char_state(location="cafe"),
        _fake_char_state(),
        _fake_char_state(character_id=UUID("01964000-0000-7000-8000-000000000002"), location="cafe"),
    ]
    _patch_repos(monkeypatch, states, None)

    await rehydration.rehydrate_states(cast(Redis, redis))

    visitors = redis.hashes.get("world:scene:visitors", {})
    assert visitors["cafe"] == "2"
    assert visitors["home"] == "1"
    cafe_members = redis.sets.get("scene:cafe:characters", set())
    assert len(cafe_members) == 2
    assert redis.hashes["scene:cafe:state"]["current_count"] == "2"
