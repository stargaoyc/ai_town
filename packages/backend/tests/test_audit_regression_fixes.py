"""全面审查回归测试。

覆盖连接池安全、加速时钟睡时整合、工具情绪锚定、空记忆跳过嵌入、Mock 关系评价与多角色 RBAC 登录。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest
from fastapi import HTTPException
from redis.asyncio import Redis

import src.core.character.perception as perception_module
import src.core.character.tick as tick_module
import src.memory.sleep_consolidation as sleep_module
from src.actions import ActionRegistry, DecisionResult
from src.actions.base import Action, ActionCategory
from src.api.system import auth_me, login
from src.auth.jwt_handler import decode_token
from src.config import settings
from src.core.character.tick import CharacterTickEngine
from src.core.clock import WORLD_TIMEZONE
from src.db.session import db as db_singleton
from src.llm import LLMClient, PromptTemplates
from src.llm.client import _parse_model_prices
from src.memory.person_memory_service import PersonMemoryService
from src.memory.sleep_consolidation import SleepConsolidationService
from src.modules.schedule.system import ScheduleSystem

_CHAR_ID = UUID("01964000-0000-7000-8000-0000000000aa")


class _StubRedis:
    def __init__(self) -> None:
        self.hset_calls: list[tuple[str, dict[str, Any]]] = []

    async def hset(self, key: str, mapping: dict[str, Any] | None = None, **kwargs: Any) -> int:
        del kwargs
        self.hset_calls.append((key, dict(mapping or {})))
        return len(mapping or {})


def _make_engine(redis: _StubRedis) -> CharacterTickEngine:
    registry = ActionRegistry()
    registry.register(Action(id="wait", name="等待", category=ActionCategory.SOCIAL))
    return CharacterTickEngine(
        redis=cast(Redis, redis),
        registry=registry,
        llm=cast(LLMClient, None),
        prompts=PromptTemplates(),
    )


class TestToolMoodAndInventorySafety:
    async def test_tool_inventory_delta_does_not_mutate_original_dict(self) -> None:
        redis = _StubRedis()
        engine = _make_engine(redis)
        original_inv = {"coffee": 1}
        context: dict[str, Any] = {"state": {"inventory": original_inv}}

        await engine._apply_tool_deltas(_CHAR_ID, {"inventory_delta": {"coffee": 2}}, context)

        assert original_inv == {"coffee": 1}
        assert context["state"]["inventory"] == {"coffee": 3}

    async def test_tool_mood_delta_anchors_continuous_emotion_evolution(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "continuous_emotion_enabled", True, raising=False)
        captured_updates: list[dict[str, Any]] = []

        class _FakeActionRepo:
            def __init__(self, session: Any) -> None:
                del session

            async def add(self, record: Any) -> Any:
                return record

        class _FakeCharRepo:
            def __init__(self, session: Any) -> None:
                del session

            async def update_state(self, character_id: UUID, **kwargs: Any) -> None:
                del character_id
                captured_updates.append(kwargs)

        @asynccontextmanager
        async def _fake_session() -> Any:
            class _S:
                def add(self, obj: Any) -> None:
                    del obj

            yield _S()

        monkeypatch.setattr(tick_module, "ActionRepository", _FakeActionRepo)
        monkeypatch.setattr(tick_module, "CharacterRepository", _FakeCharRepo)
        monkeypatch.setattr(db_singleton, "session", _fake_session)

        redis = _StubRedis()
        engine = _make_engine(redis)
        # 初始处于愤怒态（负效价），随后工具将其切为 happy
        context: dict[str, Any] = {
            "character": SimpleNamespace(id=_CHAR_ID, name="小春", traits={"personality": ["温和"]}),
            "state": {
                "location": "home",
                "stamina": 80,
                "satiety": 80,
                "money": 100,
                "mood": "angry",
                "mood_valence": -0.75,
                "mood_arousal": 0.85,
            },
            "world": {},
        }
        await engine._apply_tool_deltas(_CHAR_ID, {"mood_delta": "happy"}, context)
        assert context.get("tool_mood_override") == "happy"

        await engine._execute_action(_CHAR_ID, DecisionResult(action="wait", reason="放松一下"), context)

        assert len(captured_updates) == 1
        assert captured_updates[0]["mood_valence"] is not None
        assert float(captured_updates[0]["mood_valence"]) > 0.0
        assert captured_updates[0]["mood"] != "angry"
        assert "tool_mood_override" not in context


class TestSleepConsolidationAcceleratedWindow:
    async def test_window_seconds_and_newest_first_forwarded_to_repo(self, monkeypatch: pytest.MonkeyPatch) -> None:
        recorded_calls: list[dict[str, Any]] = []

        class _FakeMemRepo:
            def __init__(self, session: Any) -> None:
                del session

            async def get_by_character_and_time_range(
                self,
                character_id: UUID,
                start_date: datetime,
                end_date: datetime,
                limit: int = 100,
                *,
                newest_first: bool = False,
            ) -> list[Any]:
                recorded_calls.append(
                    {
                        "character_id": character_id,
                        "span_seconds": (end_date - start_date).total_seconds(),
                        "limit": limit,
                        "newest_first": newest_first,
                    }
                )
                return []

        class _FakeCharRepo:
            def __init__(self, session: Any) -> None:
                del session

            async def get_active_characters(self) -> list[Any]:
                return [SimpleNamespace(id=_CHAR_ID, name="早睡君", traits={"schedule": "early_bird"})]

        @asynccontextmanager
        async def _factory() -> Any:
            yield object()

        monkeypatch.setattr(sleep_module, "MemoryRepository", _FakeMemRepo)
        monkeypatch.setattr(sleep_module, "CharacterRepository", _FakeCharRepo)
        monkeypatch.setattr(settings, "sleep_consolidation_enabled", True, raising=False)

        svc = SleepConsolidationService(
            session_factory=_factory,
            redis=None,
            llm=SimpleNamespace(),
            prompts=PromptTemplates(),
        )
        # 20x 加速下 1 虚拟日 = 4320 真实秒
        await svc.consolidate_sleeping_characters(
            world_now=datetime(2026, 7, 1, 23, 0, tzinfo=WORLD_TIMEZONE),
            schedule_system=ScheduleSystem(),
            window_seconds=4320.0,
        )

        assert len(recorded_calls) == 1
        assert recorded_calls[0]["newest_first"] is True
        assert 4315.0 <= recorded_calls[0]["span_seconds"] <= 4325.0


class TestPersonMemoryEmbedShortCircuit:
    async def test_skips_embedding_when_no_rows_or_no_vectors(self) -> None:
        embed_calls: list[str] = []

        class _SpyLLM:
            async def embed(self, text: str) -> list[float]:
                embed_calls.append(text)
                return [0.1, 0.2]

        class _FakeResult:
            def __init__(self, rows: list[tuple[Any, ...]]) -> None:
                self._rows = rows

            def scalars(self) -> Any:
                return SimpleNamespace(first=lambda: None)

            def all(self) -> list[tuple[Any, ...]]:
                return self._rows

        stored_rows: list[tuple[Any, ...]] = []

        @asynccontextmanager
        async def _factory() -> Any:
            class _S:
                async def execute(self, stmt: Any) -> _FakeResult:
                    del stmt
                    return _FakeResult(stored_rows)

            yield _S()

        svc = PersonMemoryService(session_factory=_factory, llm_client=_SpyLLM())

        # 1. 空条目不触发 embed
        ctx_empty = await svc.get_relevant_context(_CHAR_ID, "u1", query_hint="你好呀")
        assert ctx_empty == "（初次与该用户交流）"
        assert embed_calls == []

        # 2. 有文本条目但均无向量时不触发 embed，直接走 bigram 回退
        stored_rows = [("用户喜欢乌龙茶", None, "user_claimed")]
        ctx_novec = await svc.get_relevant_context(_CHAR_ID, "u1", query_hint="今天想喝乌龙茶")
        assert "乌龙茶" in ctx_novec
        assert embed_calls == []

        # 3. 存在已向量化条目时正常调用一次 embed
        stored_rows = [("用户喜欢乌龙茶", [0.1, 0.2], "user_claimed")]
        ctx_vec = await svc.get_relevant_context(_CHAR_ID, "u1", query_hint="乌龙茶")
        assert "乌龙茶" in ctx_vec
        assert embed_calls == ["乌龙茶"]


class TestPerceptionEmbedOutsideDbSession:
    async def test_embed_runs_before_opening_retrieval_db_session(self, monkeypatch: pytest.MonkeyPatch) -> None:
        events: list[str] = []
        active_sessions = 0

        @asynccontextmanager
        async def _tracking_session() -> Any:
            nonlocal active_sessions
            active_sessions += 1
            events.append("db_enter")
            try:

                class _S:
                    async def rollback(self) -> None:
                        pass

                yield _S()
            finally:
                active_sessions -= 1
                events.append("db_exit")

        class _FakePlanRepo:
            def __init__(self, session: Any) -> None:
                del session

            async def get_active_plans(self, *args: Any, **kwargs: Any) -> list[Any]:
                del args, kwargs
                return []

        class _FakeRetrievalService:
            def __init__(self, llm: Any, repo: Any) -> None:
                del llm, repo

            async def search_with_vec(self, *args: Any, **kwargs: Any) -> list[Any]:
                del args, kwargs
                return []

        class _FakeLLM:
            async def embed(self, text: str) -> list[float]:
                del text
                assert active_sessions == 0, "llm.embed must not run inside an active DB session"
                events.append("llm_embed")
                return [0.5, 0.5]

        monkeypatch.setattr(db_singleton, "session", _tracking_session)
        monkeypatch.setattr(perception_module, "PlanRepository", _FakePlanRepo)
        monkeypatch.setattr(perception_module, "RetrievalService", _FakeRetrievalService)
        monkeypatch.setattr(
            perception_module,
            "WorldEventRepository",
            lambda s: SimpleNamespace(get_recent_notable=lambda *_a, **_k: _async_val([])),
        )
        monkeypatch.setattr(
            perception_module,
            "ReflectionRepository",
            lambda s: SimpleNamespace(
                search_semantic=lambda *_a, **_k: _async_val([]),
                get_by_character=lambda *_a, **_k: _async_val([]),
            ),
        )
        monkeypatch.setattr(
            perception_module,
            "DiaryRepository",
            lambda s: SimpleNamespace(get_latest=lambda *_a, **_k: _async_val(None)),
        )
        monkeypatch.setattr(
            perception_module,
            "MemoryRepository",
            lambda s: SimpleNamespace(fetch_recent_gossip=lambda *_a, **_k: _async_val([])),
        )
        monkeypatch.setattr(
            perception_module,
            "RelationRepository",
            lambda s: SimpleNamespace(get_relations=lambda *_a, **_k: _async_val([])),
        )
        monkeypatch.setattr(
            perception_module,
            "CharacterRepository",
            lambda s: SimpleNamespace(get_characters_by_location=lambda *_a, **_k: _async_val([])),
        )
        monkeypatch.setattr(
            perception_module,
            "PersonMemoryService",
            lambda **_k: SimpleNamespace(get_top_users_context=lambda *_a, **_kw: _async_val("")),
        )

        engine = CharacterTickEngine(
            redis=cast(Redis, _StubRedis()),
            registry=ActionRegistry(),
            llm=cast(LLMClient, _FakeLLM()),
            prompts=PromptTemplates(),
        )
        base = {
            "character": SimpleNamespace(id=_CHAR_ID, name="小艾", traits={}),
            "state": {"location": "cafe", "mood": "calm"},
            "world": {"tick_id": "1", "world_time": "2026-07-01T10:00:00+08:00"},
        }
        await engine._enrich_perception(_CHAR_ID, base)
        assert "llm_embed" in events
        embed_idx = events.index("llm_embed")
        assert events[embed_idx - 1] == "db_exit"


async def _async_val(val: Any) -> Any:
    return val


class TestLLMMockAndPriceCache:
    def test_mock_structured_payload_supports_asymmetric_chat_quality(self) -> None:
        schema = {
            "type": "object",
            "properties": {
                "delta_a": {"type": "integer"},
                "delta_b": {"type": "integer"},
                "reason": {"type": "string"},
                "note_a": {"type": "string"},
                "note_b": {"type": "string"},
            },
        }
        payload = LLMClient._mock_structured_payload(schema)
        assert payload["delta_a"] == 2
        assert payload["delta_b"] == 2
        assert payload["note_a"] != "mock"
        assert payload["note_b"] != "mock"

    def test_parse_model_prices_uses_lru_cache(self) -> None:
        _parse_model_prices.cache_clear()
        raw = '{"demo-m": {"input": 1.0, "output": 2.0}}'
        first = _parse_model_prices(raw)
        second = _parse_model_prices(raw)
        assert first == second == {"demo-m": {"input": 1.0, "output": 2.0}}
        assert _parse_model_prices.cache_info().hits >= 1


class TestMultiRoleLoginAndAuthMe:
    async def test_login_distinguishes_admin_and_resident_accounts(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "admin_username", "admin", raising=False)
        monkeypatch.setattr(settings, "admin_password", "secret-admin", raising=False)
        monkeypatch.setattr(settings, "rbac_roles", "", raising=False)
        monkeypatch.setattr(
            settings,
            "user_accounts",
            "resident:res-pass:viewer,ops:ops-pass:operator",
            raising=False,
        )

        admin_res = await login({"username": "admin", "password": "secret-admin"})
        assert admin_res["role"] == "admin"
        assert decode_token(admin_res["token"])["role"] == "admin"

        res_res = await login({"username": "resident", "password": "res-pass"})
        assert res_res["role"] == "viewer"
        assert decode_token(res_res["token"])["role"] == "viewer"

        ops_res = await login({"username": "ops", "password": "ops-pass"})
        assert ops_res["role"] == "operator"
        assert decode_token(ops_res["token"])["role"] == "operator"

        with pytest.raises(HTTPException) as exc_info:
            await login({"username": "resident", "password": "wrong"})
        assert exc_info.value.status_code == 401

    async def test_auth_me_returns_principal_role(self) -> None:
        me = await auth_me({"user_id": "resident", "role": "viewer", "auth_method": "jwt"})
        assert me == {"user_id": "resident", "role": "viewer", "auth_method": "jwt"}


class TestWorldEventZombieAndTimezoneFixes:
    async def test_event_evolution_deletes_expired_hash_fields_when_new_event_starts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import json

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

        # 2026-04-05 触发樱花祭，同时过期条目 old-expired 必须已从 Redis Hash HDEL
        assert "old-expired" not in redis.hashes[EVENTS_KEY]
        assert "2026-04-05" in redis.hashes[EVENTS_KEY]
        assert [e["id"] for e in res["active_events"]] == ["2026-04-05"]

    def test_initial_world_time_is_timezone_aware(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from src.core.world.evolutions.time_evolution import _get_initial_world_time

        monkeypatch.setattr(settings, "world_initial_time", "", raising=False)
        dt = _get_initial_world_time()
        assert dt.tzinfo == WORLD_TIMEZONE


class TestTTSPoolAndLLMResilience:
    async def test_tts_shared_client_reused_and_closed(self) -> None:
        from src.voice.tts import _get_shared_http_client, close_tts_client

        await close_tts_client()
        c1 = _get_shared_http_client()
        c2 = _get_shared_http_client()
        assert c1 is c2
        assert not c1.is_closed
        await close_tts_client()
        assert c1.is_closed

    async def test_multimodal_structured_output_honors_mock_mode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "llm_mock_enabled", True, raising=False)
        client = LLMClient()
        try:
            out = await client.multimodal_structured_output(
                "describe",
                {"type": "object", "properties": {"delta_a": {"type": "integer"}, "delta_b": {"type": "integer"}}},
            )
            assert out == {"delta_a": 2, "delta_b": 2}
        finally:
            await client.close()

    async def test_structured_output_does_not_retry_non_parse_runtime_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import src.llm.client as llm_mod

        calls = 0

        async def _boom(pool: Any, fn: Any) -> Any:
            nonlocal calls
            del pool, fn
            calls += 1
            raise RuntimeError("all_sources_exhausted")

        monkeypatch.setattr(settings, "llm_mock_enabled", False, raising=False)
        monkeypatch.setattr(llm_mod, "invoke_with_fallback", _boom)

        client = LLMClient()
        try:
            with pytest.raises(RuntimeError, match="all_sources_exhausted"):
                await client.structured_output_with_usage(
                    "hi",
                    {"type": "object", "properties": {"action": {"type": "string"}}},
                )
            assert calls == 1
        finally:
            await client.close()


class TestWorldRetentionAndPlanDedupFixes:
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

    async def test_create_plans_deduplicates_within_same_batch_and_mixed_timezones(self) -> None:
        from src.core.character.plan_applier import PlanChangeApplier

        created: list[dict[str, Any]] = []

        class _FakePlanRepo:
            async def get_active_plans(self, character_id: UUID, world_time: datetime | None = None) -> list[Any]:
                del character_id, world_time
                # 返回一条无时区（naive）历史计划，验证与 aware 新计划比较不抛 TypeError
                return [SimpleNamespace(title="晚上去图书馆借诗集", deadline=datetime(2026, 7, 1, 20, 0))]

            async def create_plan(self, character_id: UUID, **fields: Any) -> Any:
                del character_id
                created.append(fields)
                return SimpleNamespace(title=fields["title"], deadline=fields.get("deadline"))

        count = await PlanChangeApplier.create_plans(
            cast(Any, _FakePlanRepo()),
            _CHAR_ID,
            [
                {"title": "晚上去图书馆借诗集", "type": "short_term", "deadline": "2026-07-01T21:00:00+08:00"},
                {"title": "去咖啡店品尝抹茶巴斯克", "type": "short_term"},
                {"title": "去咖啡店品尝抹茶巴斯克", "type": "short_term"},
            ],
        )
        assert count == 1
        assert [c["title"] for c in created] == ["去咖啡店品尝抹茶巴斯克"]


class TestLivingWorldFeaturesV5:
    def test_commitment_parsing_and_deadline_resolution(self) -> None:
        raw = (
            '{"facts": ["用户喜欢诗集"], "invalidate_ids": [], "preferences": {}, '
            '"commitments": [{"title": "去书店帮忙找旧诗集", "deadline_hint": "今晚"}]}'
        )
        facts, _prefs, _inv, commitments = PersonMemoryService._parse_memory_response_v3(raw)
        assert facts == ["用户喜欢诗集"]
        assert commitments == [{"title": "去书店帮忙找旧诗集", "description": "", "deadline_hint": "今晚"}]

        world_now = datetime(2026, 7, 1, 14, 0, tzinfo=WORLD_TIMEZONE)
        tonight = PersonMemoryService._resolve_commitment_deadline("今晚", world_now)
        tomorrow = PersonMemoryService._resolve_commitment_deadline("明天", world_now)
        assert tonight == "2026-07-01T23:00:00+08:00"
        assert tomorrow == "2026-07-02T22:00:00+08:00"

    def test_recent_actions_diversity_hint_and_character_boundaries(self) -> None:
        from src.core.character.decision_builder import format_personality_with_growth, format_recent_actions_text
        from src.core.character.social import _personality_text

        repeated = [
            {"action_id": "work_parttime_cafe", "action_name": "咖啡店打工", "location": "cafe"},
            {"action_id": "work_parttime_cafe", "action_name": "咖啡店打工", "location": "cafe"},
            {"action_id": "move", "action_name": "移动", "location": "cafe"},
        ]
        hint_text = format_recent_actions_text(repeated)
        assert "多样性提示" in hint_text
        assert "连续 2 次" in hint_text

        sleeping = [
            {"action_id": "sleep", "action_name": "睡觉", "location": "home"},
            {"action_id": "sleep", "action_name": "睡觉", "location": "home"},
        ]
        assert "多样性提示" not in format_recent_actions_text(sleeping)

        traits = {
            "personality": ["沉稳", "内敛"],
            "dislikes": ["浪费", "混乱"],
            "social_boundaries": ["不喜欢被人打断工作"],
        }
        decision_persona = format_personality_with_growth(traits)
        assert "浪费" in decision_persona and "不喜欢被人打断工作" in decision_persona

        social_persona = _personality_text(cast(Any, SimpleNamespace(traits=traits)))
        assert "讨厌：浪费、混乱" in social_persona and "底线：不喜欢被人打断工作" in social_persona

    async def test_town_digest_aggregates_events_bulletins_and_highlights(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import json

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
            SimpleNamespace(all=lambda: [(_CHAR_ID, "小春")]),
            SimpleNamespace(
                scalars=lambda: [
                    SimpleNamespace(
                        character_id=_CHAR_ID,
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
