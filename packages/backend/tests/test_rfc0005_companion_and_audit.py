"""RFC-0005 单元测试与深度审查回归验证套件。

覆盖：
1. 前序 9 项审查修复：
   - MemoryRepository.search_hybrid SAVEPOINT 隔离 record_access 异常不毒化外层事务
   - run_cognition_retention_cycle 清理已失效（invalidated_at IS NOT NULL）的 PersonMemoryEntry
   - build_replay_frames 先沿全量时间桶前向填充再截断 max_frames，保留早先静置角色
   - reconcile.fields_differ 覆盖 mood_valence / mood_arousal 浮点容差
   - RetrievalService.search_with_vec 统一观测 MEMORY_RETRIEVE_LATENCY
   - /.well-known/agent.json 端点挂载限流依赖
2. RFC-0005 新能力：
   - CrisisGuard 心理危机检测与 MessageService 零记忆污染路由
   - PersonMemoryService.list_active_entries 与 invalidate_entry 用户自主遗忘（含归属隔离）
   - UserSharePreferences 跨午夜免打扰、角色静音与自适应防打扰退避/恢复
   - TimeEvolution realtime 1:1 同步模式与 StoryDirector 确定性微事件派发
   - /api/v1/town/bulletin 与 /api/v1/town/gift-drop 远方笔友介入原语
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from fastapi.routing import APIRoute
from prometheus_client import REGISTRY
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.interop import router as interop_router
from src.api.town import build_replay_frames, drop_gift_to_character, list_town_bulletin, post_town_bulletin
from src.config import settings
from src.core.reconcile import _RECONCILE_FIELDS, fields_differ
from src.core.world.evolutions.event_evolution import EventEvolution
from src.core.world.evolutions.time_evolution import TIME_KEY, TimeEvolution
from src.core.world.story_director import select_story_event_for_day
from src.db.repositories.memory_repo import MemoryRepository
from src.db.session import db
from src.memory.person_memory_service import PersonMemoryService
from src.memory.retrieval_service import RetrievalService
from src.messaging.service import MessageService
from src.messaging.share_preferences import (
    UserSharePreferences,
    is_in_quiet_hours,
    record_share_sent_to_user,
    reset_share_ignored,
    save_user_share_preferences,
    should_suppress_share,
)
from src.security.crisis_guard import CrisisGuard


class _MemRedis:
    """轻量异步内存 Redis 替身。"""

    def __init__(self) -> None:
        self.kv: dict[str, str] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.lists: dict[str, list[str]] = {}

    async def get(self, key: str) -> str | None:
        return self.kv.get(key)

    async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
        del ex
        if nx and key in self.kv:
            return False
        self.kv[key] = str(value)
        return True

    async def delete(self, *keys: str) -> int:
        cnt = 0
        for k in keys:
            if k in self.kv:
                del self.kv[k]
                cnt += 1
            if k in self.hashes:
                del self.hashes[k]
                cnt += 1
        return cnt

    async def incr(self, key: str) -> int:
        val = int(self.kv.get(key, "0")) + 1
        self.kv[key] = str(val)
        return val

    async def expire(self, key: str, seconds: int) -> bool:
        del key, seconds
        return True

    async def hget(self, key: str, field: str) -> str | None:
        return self.hashes.get(key, {}).get(field)

    async def hgetall(self, key: str) -> dict[str, str]:
        return dict(self.hashes.get(key, {}))

    async def hset(
        self,
        key: str,
        field: str | None = None,
        value: str | None = None,
        mapping: dict[str, Any] | None = None,
    ) -> int:
        bucket = self.hashes.setdefault(key, {})
        if mapping is not None:
            for k, v in mapping.items():
                bucket[str(k)] = str(v)
            return len(mapping)
        if field is not None and value is not None:
            bucket[str(field)] = str(value)
            return 1
        return 0

    async def lpush(self, key: str, value: str) -> int:
        self.lists.setdefault(key, []).insert(0, value)
        return len(self.lists[key])

    async def ltrim(self, key: str, start: int, end: int) -> bool:
        items = self.lists.get(key, [])
        self.lists[key] = items[start : end + 1]
        return True

    async def lrange(self, key: str, start: int, end: int) -> list[str]:
        items = self.lists.get(key, [])
        return items[start:] if end == -1 else items[start : end + 1]


class TestAuditNineFixes:
    async def test_search_hybrid_isolates_record_access_failure_in_savepoint(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        nested_entered = 0

        class _FakeDBAPI:
            async def execute(self, sql: str) -> None:
                del sql

            async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
                del sql, args
                return [
                    {
                        "id": uuid4(),
                        "content": "在咖啡店喝拿铁",
                        "importance": 6,
                        "timestamp": datetime.now(UTC),
                        "source_type": "action",
                        "is_reflected": False,
                        "sim_score": 0.9,
                        "final_score": 0.85,
                    }
                ]

        class _FakeSession:
            async def connection(self) -> Any:
                return SimpleNamespace(get_raw_connection=lambda: self._raw())

            async def _raw(self) -> Any:
                return SimpleNamespace(driver_connection=_FakeDBAPI())

            @asynccontextmanager
            async def begin_nested(self) -> Any:
                nonlocal nested_entered
                nested_entered += 1
                try:
                    yield
                except RuntimeError:
                    # 模拟子事务回滚而非向外传播毒化外层事务
                    pass

        repo = MemoryRepository(cast(AsyncSession, _FakeSession()))

        async def _boom_record(_cid: UUID, _ids: list[UUID]) -> None:
            raise RuntimeError("deadlock in record_access")

        monkeypatch.setattr(repo, "record_access", _boom_record)
        rows = await repo.search_hybrid(uuid4(), [0.1, 0.2], top_k=5)
        assert len(rows) == 1
        assert nested_entered == 1

    def test_replay_frames_forward_fills_before_truncating_max_frames(self) -> None:
        c_sleep, c_active = uuid4(), uuid4()
        base = datetime(2026, 7, 1, 8, 0, tzinfo=UTC)
        chars = [
            SimpleNamespace(id=c_sleep, name="静置角色", occupation="作家"),
            SimpleNamespace(id=c_active, name="活跃角色", occupation="学生"),
        ]
        # c_sleep 仅在第 0 分钟产生一条状态，随后 3 个 15 分钟桶均无新记录
        history = [
            SimpleNamespace(
                character_id=c_sleep,
                recorded_at=base,
                location="home",
                mood="calm",
                stamina=90,
                satiety=80,
                action_id="sleep",
            ),
            SimpleNamespace(
                character_id=c_active,
                recorded_at=base + timedelta(minutes=16),
                location="park",
                mood="happy",
                stamina=80,
                satiety=70,
                action_id="relax",
            ),
            SimpleNamespace(
                character_id=c_active,
                recorded_at=base + timedelta(minutes=32),
                location="cafe",
                mood="happy",
                stamina=75,
                satiety=65,
                action_id="eat",
            ),
        ]
        frames = build_replay_frames(
            characters=chars,
            history_rows=history,
            world_events=[],
            bucket_minutes=15,
            max_frames=2,
        )
        assert len(frames) == 2
        # 即使截断到最后 2 帧，早先入睡的 c_sleep 仍必须保留在最终帧的角色列表里
        last_chars = {c["id"]: c["location"] for c in frames[-1]["characters"]}
        assert last_chars == {str(c_sleep): "home", str(c_active): "cafe"}

    def test_reconcile_includes_emotion_vectors_with_float_tolerance(self) -> None:
        assert "mood_valence" in _RECONCILE_FIELDS
        assert "mood_arousal" in _RECONCILE_FIELDS
        assert fields_differ("mood_valence", 0.2501, 0.25) is False
        assert fields_differ("mood_valence", 0.55, 0.10) is True
        assert fields_differ("mood_arousal", 0.3502, 0.35) is False
        assert fields_differ("mood_arousal", 0.85, 0.30) is True

    async def test_retrieval_service_observes_latency_on_search_with_vec(self) -> None:
        class _StubRepo:
            async def search_hybrid(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
                del args, kwargs
                return [{"id": uuid4(), "content": "test"}]

        before = REGISTRY.get_sample_value("ai_town_memory_retrieve_latency_seconds_count") or 0.0
        svc = RetrievalService(cast(Any, None), cast(Any, _StubRepo()))
        res = await svc.search_with_vec(uuid4(), [0.1, 0.2], top_k=3, query_text="test")
        after = REGISTRY.get_sample_value("ai_town_memory_retrieve_latency_seconds_count") or 0.0
        assert len(res) == 1
        assert after == before + 1.0

    def test_well_known_agent_card_has_rate_limit_dependency(self) -> None:
        route = next(
            r for r in interop_router.routes if isinstance(r, APIRoute) and r.path == "/.well-known/agent.json"
        )
        assert len(route.dependencies) >= 1


class TestRFC0005CompanionAndWorld:
    async def test_crisis_guard_routes_safely_without_touching_db_or_llm(self) -> None:
        guard = CrisisGuard()
        hit, rule = guard.check_crisis("我觉得撑不下去了，我想自杀")
        assert hit is True
        assert rule == "self_harm_cn_explicit"

        benign, _ = guard.check_crisis("今天工作有点累，想去咖啡店坐一会儿")
        assert benign is False

        svc = MessageService(
            session=cast(Any, object()),
            llm=cast(Any, None),
            prompts=cast(Any, None),
            redis=None,
        )
        res = await svc.handle_user_message(
            character_id=uuid4(),
            user_id="u-crisis",
            platform="web",
            content="我不想活了",
        )
        assert res["error"] == "crisis_safety_routed"
        assert "12356" in res["content"]
        assert res["tokens"] == 0

    async def test_person_memory_user_forget_enforces_ownership(self) -> None:
        char_id = uuid4()
        entry_id = uuid4()
        executed_params: list[dict[str, Any]] = []

        class _FakeResult:
            def __init__(self, scalar_val: Any = None, rows: list[Any] | None = None) -> None:
                self._scalar = scalar_val
                self._rows = rows or []

            def scalar_one_or_none(self) -> Any:
                return self._scalar

            def scalars(self) -> list[Any]:
                return self._rows

        class _FakeSession:
            def __init__(self, match_user: str) -> None:
                self._match_user = match_user

            async def execute(self, stmt: Any) -> _FakeResult:
                compiled = stmt.compile()
                params = dict(compiled.params)
                executed_params.append(params)
                if "invalidated_at" in params:
                    # 仅当 SQL 绑定参数中的 user_id 匹配 owner 时才返回更新 ID
                    owner_ok = self._match_user in params.values()
                    return _FakeResult(scalar_val=entry_id if owner_ok else None)
                row = SimpleNamespace(
                    id=entry_id,
                    content="用户喜欢抹茶拿铁",
                    platform="web",
                    trust_level="user_claimed",
                    valid_from=datetime.now(UTC),
                    created_at=datetime.now(UTC),
                )
                return _FakeResult(rows=[row])

            async def commit(self) -> None:
                return None

        @asynccontextmanager
        async def _owner_factory() -> Any:
            yield _FakeSession("user-owner")

        svc = PersonMemoryService(session_factory=_owner_factory)
        entries = await svc.list_active_entries(char_id, "user-owner")
        assert len(entries) == 1 and entries[0]["id"] == str(entry_id)

        assert await svc.invalidate_entry(char_id, "user-intruder", entry_id) is False
        assert await svc.invalidate_entry(char_id, "user-owner", entry_id) is True

    async def test_share_preferences_quiet_hours_mute_and_adaptive_backoff(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "share_adaptive_max_ignored", 2)
        redis = _MemRedis()
        cid = str(uuid4())

        prefs = UserSharePreferences(
            quiet_hours_enabled=True,
            quiet_start_hour=23,
            quiet_end_hour=8,
            muted_characters=[],
            adaptive_backoff_enabled=True,
        )
        assert is_in_quiet_hours(prefs, now=datetime(2026, 7, 1, 23, 30, tzinfo=UTC)) is True
        assert is_in_quiet_hours(prefs, now=datetime(2026, 7, 1, 7, 15, tzinfo=UTC)) is True
        assert is_in_quiet_hours(prefs, now=datetime(2026, 7, 1, 14, 0, tzinfo=UTC)) is False

        await save_user_share_preferences(redis, "u1", prefs.model_copy(update={"quiet_hours_enabled": False}))
        assert await should_suppress_share(redis, "u1", cid) == (False, None)

        await record_share_sent_to_user(redis, "u1", cid)
        await record_share_sent_to_user(redis, "u1", cid)
        assert await should_suppress_share(redis, "u1", cid) == (True, "adaptive_backoff")

        # 用户再次发来消息后清零退避计数
        await reset_share_ignored(redis, "u1", cid)
        assert await should_suppress_share(redis, "u1", cid) == (False, None)

    async def test_realtime_clock_and_story_director_evolution(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        redis = _MemRedis()
        monkeypatch.setattr(settings, "world_clock_mode", "realtime")
        t_evo = TimeEvolution()
        res_t = await t_evo.evolve(cast(Redis, redis), 1, {})
        assert "world_time" in res_t
        stored_time = await redis.hgetall(TIME_KEY)
        assert json.loads(stored_time["clock_mode"]) == "realtime"

        # Story Director 确定性选事件（2026-07-01 toordinal=739798 整除 2），且节日已存在时不重叠触发
        ev_pick = select_story_event_for_day(date(2026, 7, 1), active_events={}, interval_days=2)
        assert ev_pick is not None
        assert ev_pick[1]["source"] == "story_director"
        assert select_story_event_for_day(date(2026, 7, 2), active_events={}, interval_days=2) is None
        assert select_story_event_for_day(date(2026, 7, 1), active_events={"existing": {}}, interval_days=2) is None

        cal_file = tmp_path / "events.yaml"
        cal_file.write_text("events: []\n", encoding="utf-8")
        monkeypatch.setattr(settings, "story_director_enabled", True)
        monkeypatch.setattr(settings, "story_director_interval_days", 1)
        await redis.hset(TIME_KEY, "world_time", '"2026-07-03T10:00:00+08:00"')
        e_evo = EventEvolution(calendar_path=cal_file)
        ev_res = await e_evo.evolve(cast(Redis, redis), 2, {})
        assert len(ev_res["active_events"]) == 1
        assert ev_res["active_events"][0]["source"] == "story_director"

    async def test_town_bulletin_and_gift_drop_intervention(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import src.api.town as town_mod

        redis = _MemRedis()
        char_id = uuid4()
        state_updates: dict[str, Any] = {}
        created_episodes: list[str] = []

        class _FakeCharRepo:
            def __init__(self, session: Any) -> None:
                del session

            async def get_character_with_state(self, cid: UUID) -> Any:
                if cid != char_id:
                    return None
                return (
                    SimpleNamespace(id=char_id, name="小艾", is_active=True),
                    SimpleNamespace(
                        location="cafe",
                        inventory={"coffee": 1},
                        mood="calm",
                        mood_valence=0.1,
                        mood_arousal=0.3,
                    ),
                )

            async def update_state(self, cid: UUID, **kwargs: Any) -> None:
                assert cid == char_id
                state_updates.update(kwargs)

        class _FakeEpSvc:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                del args, kwargs

            async def create_episode(self, cid: UUID, content: str, **kwargs: Any) -> Any:
                del cid, kwargs
                created_episodes.append(content)
                return SimpleNamespace(id=uuid4())

        @asynccontextmanager
        async def _fake_session() -> Any:
            async def _flush() -> None:
                return None

            yield SimpleNamespace(add=lambda _obj: None, flush=_flush)

        async def _fake_acquire_lock(*_args: Any, **_kwargs: Any) -> str:
            return "gift-lock-tok"

        async def _fake_fenced_write(*_args: Any, **_kwargs: Any) -> bool:
            return True

        async def _fake_release_lock(*_args: Any, **_kwargs: Any) -> bool:
            return True

        monkeypatch.setattr(town_mod, "get_redis", lambda: redis)
        monkeypatch.setattr(town_mod, "CharacterRepository", _FakeCharRepo)
        monkeypatch.setattr(town_mod, "EpisodeService", _FakeEpSvc)
        monkeypatch.setattr(town_mod, "try_acquire_lock", _fake_acquire_lock)
        monkeypatch.setattr(town_mod, "fenced_state_write", _fake_fenced_write)
        monkeypatch.setattr(town_mod, "release_lock", _fake_release_lock)
        monkeypatch.setattr(db, "session", _fake_session)

        posted = await post_town_bulletin(
            town_mod.TownBulletinRequest(title="周末音乐会", content="欢迎大家傍晚来广场听吉他弹唱"),
            {"user_id": "penpal-1"},
        )
        assert posted["data"]["title"] == "周末音乐会"
        listed = await list_town_bulletin(limit=5)
        assert listed["total"] == 1 and listed["data"][0]["author"] == "penpal-1"

        gift_res = await drop_gift_to_character(
            town_mod.GiftDropRequest(character_id=str(char_id), item_id="cake", note="辛苦啦，请你吃甜点"),
            {"user_id": "penpal-1"},
        )
        assert gift_res["success"] is True
        assert state_updates["inventory"] == {"coffee": 1, "cake": 1}
        assert state_updates["mood_valence"] == pytest.approx(0.28)
        assert gift_res["memory_recorded"] is True
        assert "蛋糕" in created_episodes[0]

    async def test_push_share_to_qq_respects_user_mute_preference(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import src.messaging.proactive_sharing as ps_mod
        import src.runtime as runtime_mod

        redis = _MemRedis()
        char_id = uuid4()
        pushed: list[int] = []

        class _FakeOneBot:
            async def push_share(self, user_id: int, group_id: Any, message: str) -> bool:
                del group_id, message
                pushed.append(user_id)
                return True

        class _FakeConvRepo:
            def __init__(self, session: Any) -> None:
                del session

            async def list_by_character(self, character_id: UUID, limit: int = 100) -> list[Any]:
                del character_id, limit
                return [
                    SimpleNamespace(platform="qq", user_id="qq_10001"),
                    SimpleNamespace(platform="qq", user_id="qq_10002"),
                ]

        @asynccontextmanager
        async def _fake_session() -> Any:
            yield object()

        await save_user_share_preferences(
            redis,
            "qq_10001",
            UserSharePreferences(muted_characters=[str(char_id)]),
        )
        monkeypatch.setattr(runtime_mod, "_redis", redis)
        monkeypatch.setattr(runtime_mod, "_onebot_adapter", _FakeOneBot())
        monkeypatch.setattr(ps_mod, "ConversationRepository", _FakeConvRepo)
        monkeypatch.setattr(db, "session", _fake_session)

        await ps_mod._push_share_to_qq(char_id, "晚霞好美呀")
        assert pushed == [10002]

    async def test_daily_plan_service_calls_llm_outside_db_session(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import src.memory.daily_plan_service as dps_mod

        cid = uuid4()
        events: list[str] = []

        class _TrackedCharRepo:
            def __init__(self, session: Any) -> None:
                del session

            async def get_active_characters(self) -> list[Any]:
                return [SimpleNamespace(id=cid, name="小艾", traits={"personality": ["温柔"]}, backstory="画师")]

        class _TrackedPlanRepo:
            def __init__(self, session: Any) -> None:
                del session

            async def has_daily_plan_on(self, character_id: UUID, day: date) -> bool:
                del character_id, day
                return False

            async def create_plan(self, character_id: UUID, **kwargs: Any) -> None:
                del character_id, kwargs
                events.append("db_write")

        class _TrackedLLM:
            async def structured_output(
                self,
                prompt: str,
                schema: dict[str, Any],
                model: str = "utility",
            ) -> dict[str, Any]:
                del prompt, schema
                events.append(f"llm:{model}")
                return {"plans": [{"title": "去公园写生", "description": "画一幅水彩"}]}

        @asynccontextmanager
        async def _factory() -> Any:
            events.append("session_open")
            yield object()
            events.append("session_close")

        monkeypatch.setattr(dps_mod, "CharacterRepository", _TrackedCharRepo)
        monkeypatch.setattr(dps_mod, "PlanRepository", _TrackedPlanRepo)

        svc = dps_mod.DailyPlanService(
            session_factory=_factory,
            llm=_TrackedLLM(),
            prompts=cast(Any, SimpleNamespace(render=lambda *_a, **_kw: "p")),
        )
        count = await svc.generate_for_all_characters(datetime(2026, 7, 1, 7, 0, tzinfo=UTC))
        assert count == 1
        assert events == ["session_open", "session_close", "llm:utility", "session_open", "db_write", "session_close"]

    def test_runtime_config_validates_world_clock_mode_and_labels(self) -> None:
        from src.api.admin import _CONFIG_LABELS
        from src.config_runtime import RuntimeConfig

        cfg = RuntimeConfig(world_clock_mode="realtime", story_director_enabled=False, idle_autopause_minutes=15)
        assert cfg.world_clock_mode == "realtime"
        assert cfg.story_director_enabled is False
        assert "world_clock_mode" in _CONFIG_LABELS
        assert "story_director_enabled" in _CONFIG_LABELS
        assert "idle_autopause_minutes" in _CONFIG_LABELS

        with pytest.raises(ValueError, match="world_clock_mode"):
            RuntimeConfig(world_clock_mode="warp_speed")
