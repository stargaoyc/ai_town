"""世界演化、时钟重置、数据库迁移与小镇社会接口审计回归测试。"""

from __future__ import annotations

import importlib.util
import json
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest
from redis.asyncio import Redis

from src.config import settings
from src.core.clock import WORLD_TIMEZONE
from tests.regressions.helpers import CHAR_ID, async_val


class TestWorldEvolutionAndMigrationsRegressions:
    async def test_event_evolution_deletes_expired_hash_fields_when_new_event_starts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from src.core.world.evolutions.event_evolution import EVENTS_KEY, EventEvolution
        from src.core.world.evolutions.time_evolution import TIME_KEY

        class _MemHashRedis:
            def __init__(self) -> None:
                self.hashes: dict[str, dict[str, str]] = {
                    TIME_KEY: {"world_time": json.dumps("2026-04-05T08:00:00+08:00")},
                    EVENTS_KEY: {
                        "old-expired": json.dumps(
                            {
                                "id": "old-expired",
                                "name": "过期微事件",
                                "start_date": "2026-04-01",
                                "end_date": "2026-04-02",
                            }
                        )
                    },
                }

            async def hgetall(self, key: str) -> dict[str, str]:
                return dict(self.hashes.get(key, {}))

            async def hset(self, key: str, mapping: dict[str, str] | None = None, **kwargs: Any) -> int:
                del kwargs
                self.hashes.setdefault(key, {}).update(mapping or {})
                return len(mapping or {})

            async def hdel(self, key: str, *fields: str) -> int:
                removed = 0
                bucket = self.hashes.get(key, {})
                for f in fields:
                    if f in bucket:
                        del bucket[f]
                        removed += 1
                return removed

            async def delete(self, key: str) -> int:
                return 1 if self.hashes.pop(key, None) is not None else 0

        monkeypatch.setattr(settings, "story_director_enabled", False, raising=False)
        redis = _MemHashRedis()
        evo = EventEvolution()
        res = await evo.evolve(cast(Redis, redis), tick_id=10, world_state={})

        assert "old-expired" not in redis.hashes[EVENTS_KEY]
        assert "2026-04-05" in redis.hashes[EVENTS_KEY]
        assert [e["id"] for e in res["active_events"]] == ["2026-04-05"]

    def test_initial_world_time_is_timezone_aware(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from src.core.world.evolutions.time_evolution import _get_initial_world_time

        monkeypatch.setattr(settings, "world_initial_time", "", raising=False)
        dt = _get_initial_world_time()
        assert dt.tzinfo == WORLD_TIMEZONE

    async def test_world_retention_zero_days_preserves_world_events(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from src.scheduler.loops import run_world_retention_cycle

        executed_stmts: list[Any] = []

        @asynccontextmanager
        async def _factory() -> Any:
            class _S:
                async def execute(self, stmt: Any) -> Any:
                    executed_stmts.append(stmt)
                    return SimpleNamespace(rowcount=0)

            yield _S()

        monkeypatch.setattr(settings, "world_events_retention_days", 0, raising=False)
        monkeypatch.setattr(settings, "world_snapshots_keep_latest", 0, raising=False)

        deleted_events, deleted_snapshots = await run_world_retention_cycle(session_factory=_factory)
        assert (deleted_events, deleted_snapshots) == (0, 0)
        assert executed_stmts == []

    def test_collect_changed_events_unwraps_raw_dict_weather_and_quoted_time(self) -> None:
        from src.core.world.engine import collect_changed_events

        raw_state = {
            "time": {"world_time": '"2026-07-01T10:00:00+08:00"'},
            "weather": {"weather": '"rainy"', "temperature": "15"},
            "scenes": {},
            "resources": {},
            "events": {},
        }
        events, baseline = collect_changed_events(raw_state, {}, tick_id=5)
        by_type = {e.event_type: e.payload for e in events}
        assert by_type["time"]["virtual_time"] == "2026-07-01T10:00:00+08:00"
        assert by_type["weather"]["weather"] == "rainy"
        assert baseline["weather"] == "rainy"

    async def test_partition_retention_zero_months_keeps_all_partitions(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from src.scheduler.partition_scheduler import drop_old_partitions

        executed: list[Any] = []

        class _SpySession:
            async def execute(self, stmt: Any, params: Any = None) -> Any:
                executed.append((stmt, params))
                return SimpleNamespace(rowcount=0)

        monkeypatch.setattr(settings, "action_records_retention_months", 0, raising=False)
        monkeypatch.setattr(settings, "state_history_retention_months", 0, raising=False)

        dropped, deleted_default = await drop_old_partitions(cast(Any, _SpySession()))
        assert (dropped, deleted_default) == (0, 0)
        assert executed == []

    def test_consolidated_alembic_migrations_form_single_clean_chain(self) -> None:
        from src.paths import find_project_root

        versions_dir = find_project_root() / "packages" / "backend" / "alembic" / "versions"
        files = sorted(p for p in versions_dir.glob("*.py") if p.name != "__init__.py")
        assert [p.name for p in files] == [
            "0001_core_world_characters.py",
            "0002_memory_and_cognition.py",
            "0003_social_and_messaging.py",
        ]

        revisions: dict[str, str | None] = {}
        for path in files:
            spec = importlib.util.spec_from_file_location(path.stem, path)
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            rev = str(mod.revision)
            down = mod.down_revision
            assert len(rev) <= 32, f"revision {rev} exceeds 32 chars"
            assert callable(mod.upgrade) and callable(mod.downgrade)
            revisions[rev] = down

        assert revisions == {
            "0001_core_world_characters": None,
            "0002_memory_and_cognition": "0001_core_world_characters",
            "0003_social_and_messaging": "0002_memory_and_cognition",
        }

    async def test_rebuild_scene_occupancy_clears_stale_empty_scenes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import src.core.rehydration as reh_mod
        import src.runtime as rt_mod

        class _Pipe:
            def __init__(self, ops: list[tuple[str, tuple[Any, ...]]]) -> None:
                self._ops = ops

            def delete(self, *args: Any) -> None:
                self._ops.append(("delete", args))

            def sadd(self, *args: Any) -> None:
                self._ops.append(("sadd", args))

            def hset(self, *args: Any) -> None:
                self._ops.append(("hset", args))

            async def execute(self) -> list[Any]:
                return []

        ops: list[tuple[str, tuple[Any, ...]]] = []

        class _FakeRedis:
            async def hgetall(self, key: str) -> dict[str, str]:
                del key
                return {"old_empty_scene": "2"}

            def pipeline(self, transaction: bool = False) -> _Pipe:
                del transaction
                return _Pipe(ops)

        monkeypatch.setattr(rt_mod, "get_scene_loader", lambda: None)
        states = [cast(Any, SimpleNamespace(character_id=CHAR_ID, location="cafe"))]
        count = await reh_mod.rebuild_scene_occupancy(cast(Any, _FakeRedis()), states=states)
        assert count == 1
        assert ("delete", ("scene:old_empty_scene:characters",)) in ops
        assert ("hset", ("scene:old_empty_scene:state", "current_count", "0")) in ops
        assert ("hset", ("scene:cafe:state", "current_count", "1")) in ops

    async def test_reset_world_time_preserves_tick_id_and_clears_wakeup_schedule(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import src.api.admin as admin_mod
        from src.core.wakeup import WAKEUP_SCHEDULE_KEY

        hsets: list[tuple[str, dict[str, str]]] = []
        deleted_keys: list[str] = []

        class _ResetRedis:
            async def hgetall(self, key: str) -> dict[str, str]:
                del key
                return {"world_time": "2026-12-20T08:00:00+08:00"}

            async def delete(self, *keys: str) -> int:
                deleted_keys.extend(keys)
                return len(keys)

            async def hdel(self, key: str, *fields: str) -> int:
                del key
                return len(fields)

            async def hset(self, key: str, mapping: dict[str, str] | None = None, **kwargs: Any) -> int:
                del kwargs
                hsets.append((key, dict(mapping or {})))
                return len(mapping or {})

        fake_engine = SimpleNamespace(tick_id=420, _is_still_leader=lambda: async_val(True))
        monkeypatch.setattr(admin_mod, "get_redis", lambda: _ResetRedis())
        monkeypatch.setattr(admin_mod, "get_world_engine", lambda: fake_engine)

        res = await admin_mod.reset_world_time({"user_id": "admin", "role": "admin"}, "2026-12-22T09:00:00+08:00")
        assert res["new_time"] == "2026-12-22T09:00:00+08:00"
        by_key = dict(hsets)
        assert by_key["world:state"]["tick_id"] == "420"
        assert by_key["world:state:time"]["tick_id"] == "420"
        assert WAKEUP_SCHEDULE_KEY in deleted_keys

    async def test_runtime_config_clock_pace_update_clears_wakeup_schedule(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import src.config_runtime as cfg_mod
        from src.core.wakeup import WAKEUP_SCHEDULE_KEY

        deleted_keys: list[str] = []
        saved_kv: dict[str, str] = {}

        class _CfgRedis:
            async def set(self, key: str, value: str) -> bool:
                saved_kv[key] = value
                return True

            async def delete(self, *keys: str) -> int:
                deleted_keys.extend(keys)
                return len(keys)

            async def publish(self, channel: str, payload: str) -> int:
                del channel, payload
                return 1

        orig_minutes = settings.world_tick_minutes
        monkeypatch.setattr(cfg_mod, "_instance", cfg_mod.RuntimeConfig())
        redis = cast(Redis, _CfgRedis())
        try:
            updated = await cfg_mod.update_runtime_config(redis, {"world_tick_minutes": 15})
            assert updated == {"world_tick_minutes": 15}
            assert settings.world_tick_minutes == 15
            assert WAKEUP_SCHEDULE_KEY in deleted_keys

            deleted_keys.clear()
            await cfg_mod.reset_runtime_config(redis, "world_tick_minutes")
            assert WAKEUP_SCHEDULE_KEY in deleted_keys
        finally:
            settings.world_tick_minutes = orig_minutes

    async def test_world_engine_snapshot_unwraps_dict_weather_and_pipelines_load(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import src.core.world.engine as world_mod

        pipe_executed = 0

        class _WorldPipe:
            def __init__(self) -> None:
                self.keys: list[str] = []

            def hgetall(self, key: str) -> None:
                self.keys.append(key)

            async def execute(self) -> list[dict[str, str]]:
                nonlocal pipe_executed
                pipe_executed += 1
                return [{"world_time": "2026-12-22T10:00:00+08:00"}, {"weather": "rainy"}, {}, {}, {}]

        class _PipeRedis:
            def pipeline(self, transaction: bool = False) -> _WorldPipe:
                del transaction
                return _WorldPipe()

        saved_snapshots: list[Any] = []

        class _FakeSnapRepo:
            def __init__(self, session: Any) -> None:
                del session

            async def add(self, snap: Any) -> Any:
                saved_snapshots.append(snap)
                return snap

        @asynccontextmanager
        async def _fake_session() -> Any:
            yield object()

        monkeypatch.setattr(world_mod.db, "session", _fake_session)
        monkeypatch.setattr(world_mod, "WorldSnapshotRepository", _FakeSnapRepo)

        engine = world_mod.WorldEngine(cast(Redis, _PipeRedis()))
        engine.tick_id = 1000
        loaded = await engine._load_world_state()
        assert pipe_executed == 1
        assert loaded["weather"] == {"weather": "rainy"}

        await engine._save_world_snapshot(loaded)
        assert len(saved_snapshots) == 1
        assert saved_snapshots[0].weather == "rainy"

    async def test_scene_evolution_respects_workday_only_on_weekends(self) -> None:
        from src.core.world.evolutions.scene_evolution import SceneEvolution

        class _FakeSceneRedis:
            def __init__(self) -> None:
                self.store: dict[str, dict[str, str]] = {}

            async def hgetall(self, key: str) -> dict[str, str]:
                return dict(self.store.get(key, {}))

            async def hset(self, key: str, mapping: dict[str, Any] | None = None, **kwargs: Any) -> None:
                del kwargs
                self.store.setdefault(key, {}).update({k: str(v) for k, v in (mapping or {}).items()})

        evo = SceneEvolution(
            scenes={
                "school": {"open_hours": (8, 17), "capacity": 50, "workday_only": True},
                "cafe": {"open_hours": (7, 22), "capacity": 20, "workday_only": False},
            }
        )
        redis = cast(Redis, _FakeSceneRedis())
        res_weekend = await evo.evolve(redis, 10, {"world_time": "2026-12-26T10:00:00+08:00"})
        assert res_weekend["locations"]["school"]["open"] is False
        assert res_weekend["locations"]["cafe"]["open"] is True
        res_workday = await evo.evolve(redis, 11, {"world_time": "2026-12-28T10:00:00+08:00"})
        assert res_workday["locations"]["school"]["open"] is True
        assert res_workday["locations"]["cafe"]["open"] is True

    async def test_weather_evolution_handles_unknown_cached_weather_gracefully(self) -> None:
        from src.core.world.evolutions.weather_evolution import WEATHER_IMPACT, WeatherEvolution

        class _CorruptWeatherRedis:
            async def hgetall(self, key: str) -> dict[str, str]:
                del key
                return {"weather": '"foggy_legacy"', "season": '"spring"', "last_updated_tick": "10"}

        evo = WeatherEvolution()
        res = await evo.evolve(cast(Redis, _CorruptWeatherRedis()), tick_id=15, world_state={})
        assert res["weather"] == "foggy_legacy"
        assert res["weather_impact"] == WEATHER_IMPACT["sunny"]

    async def test_event_evolution_evicts_corrupted_event_and_handles_invalid_time(self) -> None:
        from src.core.world.evolutions.event_evolution import EventEvolution

        deleted_fields: list[tuple[str, tuple[str, ...]]] = []

        class _CorruptEventRedis:
            async def hgetall(self, key: str) -> dict[str, str]:
                del key
                return {
                    "bad_end": '{"id":"bad_end","name":"坏日期","end_date":"not-a-date"}',
                    "good_ev": '{"id":"good_ev","name":"正常活动","end_date":"2026-12-30"}',
                }

            async def hdel(self, key: str, *fields: str) -> int:
                deleted_fields.append((key, fields))
                return len(fields)

            async def hset(self, key: str, mapping: dict[str, Any] | None = None, **kwargs: Any) -> int:
                del key, mapping, kwargs
                return 1

        evo = EventEvolution()
        empty_res = await evo.evolve(
            cast(Redis, _CorruptEventRedis()), tick_id=1, world_state={"world_time": "invalid"}
        )
        assert empty_res == {"active_events": []}
        res = await evo.evolve(
            cast(Redis, _CorruptEventRedis()),
            tick_id=2,
            world_state={"world_time": "2026-12-23T10:00:00+08:00"},
        )
        assert len(res["active_events"]) == 1
        assert res["active_events"][0]["id"] == "good_ev"
        assert any("bad_end" in fields for _k, fields in deleted_fields)


class TestTownEndpointsRegressions:
    async def test_town_digest_aggregates_events_bulletins_and_highlights(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import src.api.town as town_mod
        from src.core.world.evolutions.event_evolution import EVENTS_KEY

        class _DigestRedis:
            async def hgetall(self, key: str) -> dict[str, str]:
                if key == "world:state":
                    return {"world_time": "2026-07-01T15:00:00+08:00", "weather": "sunny", "day_phase": "afternoon"}
                if key == EVENTS_KEY:
                    return {
                        "ev-1": json.dumps(
                            {
                                "id": "ev-1",
                                "name": "咖啡店限定抹茶巴斯克",
                                "description": "限时限量供应",
                                "scene": "cafe",
                                "source": "story_director",
                            },
                            ensure_ascii=False,
                        )
                    }
                return {}

            async def lrange(self, key: str, start: int, end: int) -> list[str]:
                del key, start, end
                return [
                    json.dumps(
                        {
                            "id": "b1",
                            "author": "resident",
                            "title": "海边晚霞",
                            "content": "听说今晚海岸很美",
                            "created_at": "2026-07-01T14:00:00+00:00",
                        },
                        ensure_ascii=False,
                    )
                ]

        exec_results = [
            SimpleNamespace(all=lambda: [(CHAR_ID, "小春")]),
            SimpleNamespace(
                scalars=lambda: [
                    SimpleNamespace(
                        character_id=CHAR_ID,
                        action_id="chat_with",
                        location="cafe",
                        result="聊起抹茶蛋糕",
                        reason="闲聊",
                        timestamp=datetime(2026, 7, 1, 14, 30, tzinfo=WORLD_TIMEZONE),
                    )
                ]
            ),
            SimpleNamespace(scalars=lambda: []),
            SimpleNamespace(scalars=lambda: []),
        ]
        result_iter = iter(exec_results)

        @asynccontextmanager
        async def _fake_session() -> Any:
            class _S:
                async def execute(self, stmt: Any) -> Any:
                    del stmt
                    return next(result_iter)

            yield _S()

        monkeypatch.setattr(town_mod, "get_redis", lambda: _DigestRedis())
        monkeypatch.setattr(town_mod, "get_scene_loader", lambda: None)
        monkeypatch.setattr(town_mod.db, "session", _fake_session)

        digest = await town_mod.get_town_digest(hours=24)
        assert digest["weather"] == "sunny"
        assert len(digest["active_events"]) == 1
        assert digest["bulletins_count"] == 1
        assert digest["recent_interactions_count"] == 1
        kinds = [h["kind"] for h in digest["highlights"]]
        assert kinds == ["event", "bulletin", "interaction"]

    async def test_recommended_characters_prioritizes_unmet_and_diverse(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import src.api.town as town_mod

        c1 = UUID("01964000-0000-7000-8000-0000000000d1")
        c2 = UUID("01964000-0000-7000-8000-0000000000d2")
        c3 = UUID("01964000-0000-7000-8000-0000000000d3")

        rows = [
            (
                SimpleNamespace(
                    id=c1,
                    name="春树",
                    age=17,
                    occupation="高中生",
                    traits={"personality": ["热情"], "favorite_color": "sunset_orange", "mbti": "ENFJ"},
                    avatar_url=None,
                ),
                SimpleNamespace(location="cafe", mood="happy"),
            ),
            (
                SimpleNamespace(
                    id=c2,
                    name="莲",
                    age=23,
                    occupation="木匠",
                    traits={"personality": ["沉稳"], "favorite_color": "forest_green", "mbti": "ISTJ"},
                    avatar_url=None,
                ),
                SimpleNamespace(location="plaza", mood="calm"),
            ),
            (
                SimpleNamespace(
                    id=c3,
                    name="小春",
                    age=16,
                    occupation="甜品师",
                    traits={"personality": ["活泼"], "favorite_color": "sky_blue", "mbti": "ENFP"},
                    avatar_url=None,
                ),
                SimpleNamespace(location="home", mood="happy"),
            ),
        ]
        results = iter(
            [
                SimpleNamespace(all=lambda: rows),
                SimpleNamespace(all=lambda: [(c3,)]),
                SimpleNamespace(all=lambda: [(c3, c1, 75)]),
            ]
        )

        @asynccontextmanager
        async def _fake_session() -> Any:
            class _S:
                async def execute(self, stmt: Any) -> Any:
                    del stmt
                    return next(results)

            yield _S()

        monkeypatch.setattr(town_mod.db, "session", _fake_session)
        monkeypatch.setattr(town_mod, "get_scene_loader", lambda: None)

        res = await town_mod.get_recommended_characters({"user_id": "resident"}, limit=2)
        assert res["total"] == 2
        ids = [item["id"] for item in res["data"]]
        assert set(ids) == {str(c1), str(c2)}
        assert all(item["has_chatted"] is False for item in res["data"])
        c1_item = next(item for item in res["data"] if item["id"] == str(c1))
        assert c1_item["referred_by"] == "小春"
        assert "小春" in c1_item["reason"]

    async def test_recommended_characters_surfaces_friend_referral(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import src.api.town as town_mod

        c_friend = UUID("01964000-0000-7000-8000-000000000801")
        c_referred = UUID("01964000-0000-7000-8000-000000000802")

        rows = [
            (
                SimpleNamespace(
                    id=c_friend,
                    name="小春",
                    age=16,
                    occupation="甜品师",
                    traits={"personality": ["活泼"], "favorite_color": "sky_blue", "mbti": "ENFP"},
                    avatar_url=None,
                ),
                SimpleNamespace(location="cafe", mood="happy"),
            ),
            (
                SimpleNamespace(
                    id=c_referred,
                    name="春树",
                    age=17,
                    occupation="高中生",
                    traits={"personality": ["热情"], "favorite_color": "sunset_orange", "mbti": "ENFJ"},
                    avatar_url=None,
                ),
                SimpleNamespace(location="plaza", mood="happy"),
            ),
        ]
        results = iter(
            [
                SimpleNamespace(all=lambda: rows),
                SimpleNamespace(all=lambda: [(c_friend,)]),
                SimpleNamespace(all=lambda: [(c_friend, c_referred, 65)]),
            ]
        )

        @asynccontextmanager
        async def _fake_session() -> Any:
            class _S:
                async def execute(self, stmt: Any) -> Any:
                    del stmt
                    return next(results)

            yield _S()

        monkeypatch.setattr(town_mod.db, "session", _fake_session)
        monkeypatch.setattr(town_mod, "get_scene_loader", lambda: None)

        res = await town_mod.get_recommended_characters({"user_id": "resident"}, limit=2)
        assert res["data"][0]["id"] == str(c_referred)
        assert res["data"][0]["referred_by"] == "小春"
        assert "小春" in res["data"][0]["reason"]

    async def test_drop_old_partitions_cleans_both_action_and_history_default_partitions(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from src.scheduler.partition_scheduler import drop_old_partitions

        executed_sql: list[str] = []

        class _SpySession:
            async def execute(self, stmt: Any, params: Any = None) -> Any:
                del params
                sql = str(stmt)
                executed_sql.append(sql)
                if "pg_inherits" in sql:
                    return []
                return SimpleNamespace(rowcount=2)

        monkeypatch.setattr(settings, "action_records_retention_months", 12, raising=False)
        monkeypatch.setattr(settings, "state_history_retention_months", 6, raising=False)

        dropped, deleted_default = await drop_old_partitions(cast(Any, _SpySession()))
        assert dropped == 0
        assert deleted_default == 4
        assert any("DELETE FROM action_records_default" in s for s in executed_sql)
        assert any("DELETE FROM character_state_history_default" in s for s in executed_sql)

    async def test_scene_loader_get_all_scenes_runtime_uses_single_pipeline(self) -> None:
        from src.modules.town.loader import SceneLoader
        from src.modules.town.schema import Scene, SceneType

        pipe_exec_count = 0

        class _Pipe:
            def __init__(self) -> None:
                self._ops: list[tuple[str, str]] = []

            def hget(self, key: str, field: str) -> None:
                del field
                self._ops.append(("hget", key))

            def smembers(self, key: str) -> None:
                self._ops.append(("smembers", key))

            async def execute(self) -> list[Any]:
                nonlocal pipe_exec_count
                pipe_exec_count += 1
                out: list[Any] = []
                for op, key in self._ops:
                    if op == "hget":
                        out.append("2" if "cafe" in key else "0")
                    else:
                        out.append({"c1", "c2"} if "cafe" in key else set())
                return out

        class _PipeRedis:
            def pipeline(self, transaction: bool = False) -> _Pipe:
                del transaction
                return _Pipe()

        loader = SceneLoader(cast(Redis, _PipeRedis()))
        loader._scenes = {
            "cafe": Scene(id="cafe", name="咖啡店", type=SceneType.INDOOR, open_hours=(7, 22), capacity=10),
            "park": Scene(id="park", name="公园", type=SceneType.OUTDOOR, open_hours=(0, 24), capacity=20),
        }
        runtime = await loader.get_all_scenes_runtime()
        assert pipe_exec_count == 1
        assert runtime["cafe"][0] == pytest.approx(0.2)
        assert set(runtime["cafe"][1]) == {"c1", "c2"}
        assert runtime["park"] == (0.0, [])

    async def test_admin_metrics_tail_reader_and_retrieval_cache_snapshot(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import src.api.admin_metrics as am_mod
        from src.observability.metrics import MEMORY_RETRIEVE_CACHE_TOTAL

        log_file = tmp_path / "backend.log"
        # 写入 >128KB 日志验证反向分块 seek 跨越多个 64KB 块仍精确返回末尾行
        lines = [json.dumps({"event": f"evt_{i}", "level": "info", "pad": "x" * 200}) for i in range(800)]
        log_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        monkeypatch.setattr(am_mod, "_ensure_log_dir", lambda: tmp_path)

        res = await am_mod.read_recent_log_entries(lines=5, level="info")
        assert res["total"] == 5
        assert [row["event"] for row in res["data"]] == ["evt_799", "evt_798", "evt_797", "evt_796", "evt_795"]

        MEMORY_RETRIEVE_CACHE_TOTAL.labels(outcome="hit_local").inc()
        snap = am_mod.parse_prometheus_snapshot()
        assert snap["memory"]["retrieval_cache"]["hit_local"] >= 1

    async def test_world_engine_leader_failover_syncs_latest_tick_id_from_redis(self) -> None:
        import asyncio

        from src.core.world.engine import FENCE_EPOCH_KEY, WorldEngine

        class _FailoverRedis:
            def __init__(self) -> None:
                self.epoch = 5

            async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
                del key, value, ex, nx
                return True

            async def hget(self, key: str, field: str) -> str | None:
                if key == "world:state" and field == "tick_id":
                    return "500"
                return None

            async def hgetall(self, key: str) -> dict[str, str]:
                if key == WorldEngine.BASELINE_KEY:
                    return {"time": "2026-12-25T08:00:00+08:00", "weather": "sunny"}
                return {}

            async def incr(self, key: str) -> int:
                assert key == FENCE_EPOCH_KEY
                self.epoch += 1
                return self.epoch

            async def hset(self, key: str, *args: Any, **kwargs: Any) -> int:
                del key, args, kwargs
                return 1

            async def eval(self, *args: Any) -> int:
                del args
                return 1

        engine = WorldEngine(cast(Redis, _FailoverRedis()))
        assert engine.tick_id == 0
        engine.LOCK_RENEW_INTERVAL = 3600
        task = asyncio.create_task(engine._leader_loop())
        await asyncio.sleep(0.05)
        engine._stop_event.set()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

        assert engine.is_leader is True
        assert engine.tick_id == 500
        assert engine._last_persisted_state["weather"] == "sunny"

    def test_daily_plan_poll_interval_strictly_shorter_than_morning_window(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from src.scheduler.loops import DAILY_PLAN_POLL_INTERVAL_SECONDS

        monkeypatch.setattr(settings, "world_tick_seconds", 30, raising=False)
        monkeypatch.setattr(settings, "world_tick_minutes", 10.0, raising=False)
        morning_window_real_seconds = 3 * 60 * settings.world_tick_seconds / settings.world_tick_minutes
        assert DAILY_PLAN_POLL_INTERVAL_SECONDS < morning_window_real_seconds
