"""全面审查回归测试。

覆盖连接池安全、加速时钟睡时整合、工具情绪锚定、空记忆跳过嵌入、Mock 关系评价与多角色 RBAC 登录。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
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


class TestDeepAuditV6Fixes:
    async def test_social_tools_auto_inject_character_id_and_accept_shop_items(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from src.tools import registry as reg_mod
        from src.tools.registry import ToolRegistry

        async def _all_enabled() -> set[str]:
            return set(reg_mod.TOOL_REGISTRY.keys())

        monkeypatch.setattr(reg_mod, "get_enabled_tools", _all_enabled)
        registry = ToolRegistry()
        target_id = "01964000-0000-7000-8000-0000000000bb"
        ctx = {
            "character_id": str(_CHAR_ID),
            "state": {"inventory": {"coffee": 2}, "mood": "happy"},
            "relations": {target_id: 50},
        }

        # 商店商品 coffee 可直接通过 social.give_gift 赠送且自动注入 character_id
        gift_res = await registry.call_tool_with_context(
            "social.give_gift", {"target_id": target_id, "item_id": "coffee"}, ctx
        )
        assert gift_res["success"] is True
        assert gift_res["result"]["success"] is True
        assert gift_res["result"]["character_id"] == str(_CHAR_ID)
        assert gift_res["result"]["item_name"] == "咖啡"

        date_res = await registry.call_tool_with_context(
            "social.invite_date", {"target_id": target_id, "scene_id": "cafe"}, ctx
        )
        assert date_res["success"] is True
        assert date_res["result"]["success"] is True
        assert date_res["result"]["character_id"] == str(_CHAR_ID)

        conflict_res = await registry.call_tool_with_context(
            "social.resolve_conflict", {"target_id": target_id, "conflict_type": "misunderstanding"}, ctx
        )
        assert conflict_res["success"] is True
        assert conflict_res["result"]["success"] is True
        assert conflict_res["result"]["character_id"] == str(_CHAR_ID)

    async def test_gossip_exhausted_check_skips_cross_partition_refetch(self) -> None:
        from datetime import UTC

        from src.db.models import MemoryEpisode
        from src.memory.gossip_service import GossipService

        class _NoExecuteSession:
            def __init__(self) -> None:
                self.scalar_calls = 0

            async def execute(self, stmt: Any) -> Any:
                del stmt
                raise AssertionError("Should not re-query MemoryEpisode by id without partition key")

            async def scalar(self, stmt: Any) -> int:
                del stmt
                self.scalar_calls += 1
                return 0

        sess = _NoExecuteSession()
        svc = GossipService(cast(Any, sess), cast(Any, object()))
        source = MemoryEpisode(character_id=_CHAR_ID, content="重大事件", importance=8, timestamp=datetime.now(UTC))
        exhausted = await svc._source_listeners_exhausted(source, datetime.now(UTC))
        assert exhausted is False
        assert sess.scalar_calls == 1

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

    async def test_group_activity_defers_redis_flush_until_post_commit(self) -> None:
        from src.memory.group_activity_service import GroupActivityService

        redis_writes: list[tuple[str, dict[str, str]]] = []

        class _FakeRedis:
            async def set(self, key: str, value: str, nx: bool = False, ex: int | None = None) -> bool:
                del key, value, nx, ex
                return True

            async def hset(self, key: str, mapping: dict[str, str] | None = None, **kwargs: Any) -> int:
                del kwargs
                redis_writes.append((key, dict(mapping or {})))
                return len(mapping or {})

            async def expire(self, key: str, ttl: int) -> bool:
                del key, ttl
                return True

        class _FakeSession:
            async def execute(self, stmt: Any) -> Any:
                del stmt
                return SimpleNamespace(first=lambda: (40, "好朋友"))

        class _FakeEpSvc:
            async def create_episode(self, *args: Any, **kwargs: Any) -> Any:
                del args, kwargs
                return object()

        char_b = UUID("01964000-0000-7000-8000-0000000000bb")
        redis = _FakeRedis()
        svc = GroupActivityService(cast(Any, _FakeSession()), cast(Any, _FakeEpSvc()))
        await svc.persist(
            initiator_id=_CHAR_ID,
            participants=[{"id": str(_CHAR_ID), "name": "小春"}, {"id": str(char_b), "name": "春树"}],
            location="cafe",
            narrative="一起喝了下午茶",
            redis=redis,
            defer_redis=True,
        )
        # 事务提交前不写入 Redis 关系缓存
        assert redis_writes == []

        flushed = await svc.flush_pending_redis(redis)
        assert flushed == 2
        assert all(mapping["notes"] == "好朋友" for _k, mapping in redis_writes)

    def test_nginx_csp_allows_tts_blob_and_proxies_a2a_card(self) -> None:
        from src.paths import find_project_root

        nginx_conf = (find_project_root() / "packages" / "frontend" / "nginx.conf").read_text(encoding="utf-8")
        assert "media-src 'self' blob:" in nginx_conf
        assert "location = /.well-known/agent.json" in nginx_conf
        assert "proxy_http_version 1.1;" in nginx_conf


class TestSecurityAndReliabilityAuditRound2:
    async def test_rate_limit_dep_returns_429_without_unbound_local_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from starlette.requests import Request

        import src.security.rate_limit_dep as rl_mod

        class _RejectLimiter:
            async def check(self, key: str, max_requests: int, window_seconds: int) -> bool:
                del key, max_requests, window_seconds
                return False

        class _BrokenLimiter:
            async def check(self, key: str, max_requests: int, window_seconds: int) -> bool:
                del key, max_requests, window_seconds
                raise RuntimeError("redis down")

        req = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/api/v1/auth/login",
                "headers": [],
                "query_string": b"",
                "client": ("127.0.0.1", 12345),
            }
        )

        # 此前 HTTPException 仅在 if fail_closed 分支内局部导入，命中限流必抛 UnboundLocalError
        monkeypatch.setattr(rl_mod, "get_rate_limiter", lambda: _RejectLimiter())
        dep_open = rl_mod.rate_limit("login", 5, 60, fail_closed=False)
        with pytest.raises(HTTPException) as exc_429:
            await dep_open(req)
        assert exc_429.value.status_code == 429

        # Redis 故障时 fail_closed=True 返回 503，fail_closed=False 降级放行
        monkeypatch.setattr(rl_mod, "get_rate_limiter", lambda: _BrokenLimiter())
        dep_closed = rl_mod.rate_limit("login", 5, 60, fail_closed=True)
        with pytest.raises(HTTPException) as exc_503:
            await dep_closed(req)
        assert exc_503.value.status_code == 503

        await dep_open(req)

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

    async def test_api_key_revoked_on_another_replica_rejected_locally(self) -> None:
        from src.auth.api_keys import APIKeyManager

        class _SharedRedis:
            def __init__(self) -> None:
                self.hashes: dict[str, dict[str, str]] = {}

            async def hset(self, key: str, field: str, value: str) -> int:
                self.hashes.setdefault(key, {})[field] = value
                return 1

            async def hget(self, key: str, field: str) -> str | None:
                return self.hashes.get(key, {}).get(field)

            async def hdel(self, key: str, field: str) -> int:
                bucket = self.hashes.get(key, {})
                return 1 if bucket.pop(field, None) is not None else 0

        shared_redis = _SharedRedis()
        replica_a = APIKeyManager()
        replica_b = APIKeyManager()

        key = await replica_a.generate_key_async("ops-bot", role="operator", redis=shared_redis)
        assert await replica_a.validate_key_async(key, redis=shared_redis) is not None
        assert await replica_b.validate_key_async(key, redis=shared_redis) is not None

        # 副本 B 撤销后，副本 A 不得继续命中过期的本地内存缓存
        assert await replica_b.revoke_key_async(key, redis=shared_redis) is True
        assert await replica_a.validate_key_async(key, redis=shared_redis) is None

    async def test_fetch_notifications_unread_only_scans_past_read_head(self) -> None:
        import json

        from src.runtime import fetch_notifications, notification_index_key, notification_items_key

        user_id = "alice"
        items: dict[str, str] = {
            "n1": json.dumps({"id": "n1", "read": True, "title": "old-read"}),
            "n2": json.dumps({"id": "n2", "read": True, "title": "recent-read"}),
            "n3": json.dumps({"id": "n3", "read": False, "title": "earlier-unread"}),
        }
        # 时间倒序：n2（已读）、n1（已读）、n3（未读）
        zset_desc = ["n2", "n1", "n3"]

        class _NotifRedis:
            async def zrevrange(self, key: str, start: int, end: int) -> list[str]:
                assert key == notification_index_key(user_id)
                return zset_desc[start : end + 1]

            async def hmget(self, key: str, fields: list[str]) -> list[str | None]:
                assert key == notification_items_key(user_id)
                return [items.get(f) for f in fields]

        # limit=1 且 unread_only=True 时必须越过顶部已读条目找到 n3
        unread = await fetch_notifications(_NotifRedis(), user_id, limit=1, unread_only=True)
        assert [n["id"] for n in unread] == ["n3"]

    async def test_relation_graph_cached_empty_notes_decodes_to_none(self) -> None:
        from src.modules.relation.graph import RelationGraph

        target_id = UUID("01964000-0000-7000-8000-0000000000bb")

        class _CacheRedis:
            async def hgetall(self, key: str) -> dict[str, str]:
                del key
                return {
                    "relationship_type": "friend",
                    "strength": "55",
                    "notes": "",
                    "last_interaction_at": "",
                }

        graph = RelationGraph(cast(Any, object()), cast(Redis, _CacheRedis()))
        snap = await graph.get_relation(_CHAR_ID, target_id)
        assert snap is not None
        assert snap.notes is None
        assert snap.strength == 55


class TestNextGenCognitionWakeupAndTelemetry:
    async def test_relation_graph_defer_cache_flushes_only_after_commit(self) -> None:
        from src.db.models.relation import Relation
        from src.modules.relation.graph import RelationGraph

        target_id = UUID("01964000-0000-7000-8000-0000000000cc")
        redis_writes: list[str] = []

        class _SpyRedis:
            async def hset(self, key: str, mapping: dict[str, str] | None = None, **kwargs: Any) -> int:
                del mapping, kwargs
                redis_writes.append(key)
                return 1

            async def expire(self, key: str, ttl: int) -> bool:
                del key, ttl
                return True

        class _FakeRelRepo:
            def __init__(self) -> None:
                self.data: dict[tuple[UUID, UUID], Relation] = {}

            async def get_or_create(self, cid: UUID, tid: UUID) -> Relation:
                if (cid, tid) not in self.data:
                    self.data[(cid, tid)] = Relation(
                        character_id=cid,
                        target_id=tid,
                        strength=20,
                        relationship_type="acquaintance",
                    )
                return self.data[(cid, tid)]

            async def update_relation(self, cid: UUID, tid: UUID, **fields: Any) -> None:
                rel = self.data[(cid, tid)]
                for k, v in fields.items():
                    setattr(rel, k, v)

        graph = RelationGraph(cast(Any, object()), cast(Redis, _SpyRedis()), defer_cache=True)
        graph.repo = cast(Any, _FakeRelRepo())

        await graph.update_on_interaction(_CHAR_ID, target_id, strength_delta=5)
        # 事务提交前不得写入 Redis（防回滚产生幽灵脏缓存）
        assert redis_writes == []

        flushed = await graph.flush_cache()
        assert flushed >= 2
        assert len(redis_writes) == flushed
        assert await graph.flush_cache() == 0

    async def test_character_fact_service_bitemporal_supersede_and_graph_context(self) -> None:
        from src.db.models import CharacterFact
        from src.memory.fact_ledger_service import CharacterFactService

        stored: list[CharacterFact] = []
        superseded_calls: list[Any] = []

        class _FakeFactSession:
            def add(self, obj: Any) -> None:
                if getattr(obj, "id", None) is None:
                    obj.id = UUID(int=len(stored) + 1)
                stored.append(obj)

            async def flush(self) -> None:
                pass

            async def execute(self, stmt: Any) -> Any:
                sql = str(stmt)
                if sql.startswith("UPDATE"):
                    superseded_calls.append(sql)
                    for row in stored[:-1]:
                        if row.invalidated_at is None:
                            row.invalidated_at = datetime.now(UTC)
                            row.superseded_by = stored[-1].id
                    return SimpleNamespace(rowcount=1)
                active = [r for r in stored if r.invalidated_at is None]
                return SimpleNamespace(scalars=lambda: list(reversed(active)), all=lambda: [])

        svc = CharacterFactService(cast(Any, _FakeFactSession()))
        f1 = await svc.upsert_fact(
            _CHAR_ID, subject="咖啡店", predicate="营业状态", content="咖啡店今天推出限定抹茶蛋糕"
        )
        assert f1 is not None
        f2 = await svc.upsert_fact(_CHAR_ID, subject="咖啡店", predicate="营业状态", content="咖啡店今天装修临时停业")
        assert f2 is not None and f2.id != f1.id
        assert len(superseded_calls) == 1
        assert f1.invalidated_at is not None and f1.superseded_by == f2.id

        lines = await svc.build_graph_context(_CHAR_ID, focus_names=["咖啡店"], limit=4)
        assert any("装修临时停业" in ln for ln in lines)
        assert all("抹茶蛋糕" not in ln for ln in lines)

    async def test_event_driven_wakeup_schedule_and_interrupt(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from src.core.wakeup import (
            filter_due_characters,
            schedule_character_wakeup,
            trigger_immediate_wakeup,
        )

        class _ZSetRedis:
            def __init__(self) -> None:
                self.zsets: dict[str, dict[str, float]] = {}

            async def zadd(self, key: str, mapping: dict[str, float]) -> int:
                self.zsets.setdefault(key, {}).update(mapping)
                return len(mapping)

            async def zscore(self, key: str, member: str) -> float | None:
                return self.zsets.get(key, {}).get(member)

            async def zrange(self, key: str, start: int, end: int) -> list[str]:
                items = sorted(self.zsets.get(key, {}).items(), key=lambda p: p[1])
                members = [m for m, _s in items]
                return members[start:] if end == -1 else members[start : end + 1]

            async def zrangebyscore(self, key: str, min_s: Any, max_s: float) -> list[str]:
                del min_s
                items = sorted(self.zsets.get(key, {}).items(), key=lambda p: p[1])
                return [m for m, score in items if score <= max_s]

        monkeypatch.setattr(settings, "event_driven_wakeup_enabled", True, raising=False)
        redis = _ZSetRedis()
        c_busy = UUID("01964000-0000-7000-8000-0000000000c1")
        c_new = UUID("01964000-0000-7000-8000-0000000000c2")

        # 登记 c_busy 在 t=1000 后 60 虚拟分钟（20x 下约 180 真实秒）唤醒
        wakeup_ts = await schedule_character_wakeup(
            redis, c_busy, duration_minutes=60, clock_multiplier=1 / 3, now_ts=1000.0
        )
        assert wakeup_ts is not None and wakeup_ts > 1050.0

        # t=1010 时仅未登记的 c_new 到期，c_busy 被跳过
        due = await filter_due_characters(redis, [c_busy, c_new], now_ts=1010.0)
        assert due == [c_new]

        # 收到高优先级中断后，c_busy 立即唤醒
        await trigger_immediate_wakeup(redis, c_busy)
        due_after = await filter_due_characters(redis, [c_busy, c_new], now_ts=1010.0)
        assert due_after == [c_busy, c_new]

    def test_emergence_telemetry_calculations(self) -> None:
        from src.observability.emergence import (
            compute_action_entropy,
            compute_commitment_fulfillment_rate,
            compute_relation_dispersion,
            compute_scene_gini,
        )

        # 完全均匀 4 动作 -> 归一化熵 1.0
        uniform = compute_action_entropy({"move": 10, "chat_with": 10, "eat": 10, "read_book": 10})
        assert uniform.normalized_entropy == 1.0
        assert uniform.shannon_entropy == 2.0

        # 单一动作机械循环 -> 熵 0.0
        monotone = compute_action_entropy({"relax": 50})
        assert monotone.normalized_entropy == 0.0
        assert monotone.dominant_action == "relax"

        # 场景人数完全均匀 vs 全员扎堆 1 处
        assert compute_scene_gini({"cafe": 4, "park": 4, "library": 4}) == 0.0
        assert compute_scene_gini({"cafe": 12, "park": 0, "library": 0}) > 0.6

        # 关系分化度与承诺履约率
        disp = compute_relation_dispersion([20, 45, 75, 95])
        assert disp.total_edges == 4
        assert disp.best_friend_ratio == 0.25
        assert disp.std_strength > 20.0
        assert compute_commitment_fulfillment_rate(4, 3) == 0.75
        assert compute_commitment_fulfillment_rate(0, 0) == 1.0

    async def test_media_tools_opt_in_and_a2a_feature_flag(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from starlette.requests import Request

        import src.api.interop as interop_mod
        from src.tools.registry import get_enabled_tools, invalidate_enabled_cache

        invalidate_enabled_cache()
        monkeypatch.setattr(settings, "media_tools_enabled", False, raising=False)
        monkeypatch.setattr("src.tools.registry._get_redis", lambda: None)
        tools_off = await get_enabled_tools()
        assert "media.draw_image" not in tools_off
        assert "shop.buy_item" in tools_off

        invalidate_enabled_cache()
        monkeypatch.setattr(settings, "media_tools_enabled", True, raising=False)
        tools_on = await get_enabled_tools()
        assert "media.draw_image" in tools_on

        monkeypatch.setattr(settings, "a2a_enabled", False, raising=False)
        req = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/.well-known/agent.json",
                "scheme": "http",
                "server": ("testserver", 80),
                "headers": [],
                "query_string": b"",
            }
        )
        with pytest.raises(HTTPException) as exc_404:
            await interop_mod.get_town_agent_card(req)
        assert exc_404.value.status_code == 404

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
        # c3 已经聊过，且 c3 与 c1 关系强度 75（熟人引荐），推荐列表应把未聊过的 c1 / c2 排在最前并标注 c1 由小春引荐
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

    async def test_commitment_followup_delivers_and_clears_binding(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import json

        import src.messaging.proactive_sharing as ps_mod
        import src.runtime as rt_mod

        plan_id = UUID("01964000-0000-7000-8000-000000000201")
        delivered_targets: list[tuple[str, str]] = []

        class _KeyRedis:
            def __init__(self) -> None:
                self.kv = {
                    f"plan:commitment_user:{plan_id}": json.dumps(
                        {"user_id": "resident", "title": "去书店找旧诗集"}, ensure_ascii=False
                    )
                }

            async def get(self, key: str) -> str | None:
                return self.kv.get(key)

            async def delete(self, *keys: str) -> int:
                return sum(1 for k in keys if self.kv.pop(k, None) is not None)

        async def _fake_send(**kwargs: Any) -> dict[str, Any]:
            delivered_targets.append((kwargs["user_id"], kwargs["plan_title"]))
            return {"sent": True, "user_id": kwargs["user_id"], "content": "ok"}

        redis = _KeyRedis()
        monkeypatch.setattr(rt_mod, "get_redis", lambda: redis)
        monkeypatch.setattr(ps_mod, "send_commitment_followup", _fake_send)

        sent = await ps_mod.run_commitment_followup_if_any(
            character_id=_CHAR_ID,
            completed_plans=[(plan_id, "去书店找旧诗集")],
            action_summary="在书店找到了那本旧诗集",
        )
        assert sent == 1
        assert delivered_targets == [("resident", "去书店找旧诗集")]
        assert f"plan:commitment_user:{plan_id}" not in redis.kv


class TestConsolidatedMigrationsAndShortTxn:
    def test_consolidated_alembic_migrations_form_single_clean_chain(self) -> None:
        import importlib.util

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
            # alembic_version.version_num 为 VARCHAR(32)
            assert len(rev) <= 32, f"revision {rev} exceeds 32 chars"
            assert callable(mod.upgrade) and callable(mod.downgrade)
            revisions[rev] = down

        assert revisions == {
            "0001_core_world_characters": None,
            "0002_memory_and_cognition": "0001_core_world_characters",
            "0003_social_and_messaging": "0002_memory_and_cognition",
        }

    async def test_reflection_short_txn_executes_llm_outside_db_session(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import src.memory.reflection_service as ref_mod

        active_sessions = 0
        events: list[str] = []
        ep_id = UUID("01964000-0000-7000-8000-000000000301")

        @asynccontextmanager
        async def _tracking_factory() -> Any:
            nonlocal active_sessions
            active_sessions += 1
            events.append("db_open")
            try:
                yield SimpleNamespace(add=lambda _x: None, flush=lambda: _async_val(None))
            finally:
                active_sessions -= 1
                events.append("db_close")

        class _FakeMemRepo:
            def __init__(self, session: Any) -> None:
                self.session = session

            async def count_unreflected(self, cid: UUID) -> int:
                del cid
                return 25

            async def fetch_unreflected(self, cid: UUID, limit: int = 20) -> list[Any]:
                del limit
                return [
                    SimpleNamespace(id=ep_id, character_id=cid, timestamp=datetime.now(UTC), content="去咖啡店喝了拿铁")
                ]

            async def mark_reflected(self, ids: list[UUID]) -> None:
                events.append(f"mark_reflected:{len(ids)}")

        class _FakeRefRepo:
            def __init__(self, session: Any) -> None:
                self.session = session

            async def find_paraphrase_duplicate(self, cid: UUID, emb: list[float]) -> bool:
                del cid, emb
                return False

            async def add(self, obj: Any) -> Any:
                obj.id = UUID("01964000-0000-7000-8000-000000000302")
                events.append("ref_add")
                return obj

            async def count_recent(self, cid: UUID, since: datetime, tier: int | None = None) -> int:
                del cid, since, tier
                return 0

        class _SpyLLM:
            async def structured_output(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
                del prompt, schema
                assert active_sessions == 0, "reflection structured_output must run outside DB session"
                events.append("llm_reflect")
                return {"reflections": [{"summary": "咖啡习惯", "detail": "偏爱静谧咖啡店", "memory_ids": [1]}]}

            async def embed(self, text: str) -> list[float]:
                del text
                assert active_sessions == 0, "reflection embed must run outside DB session"
                events.append("llm_embed")
                return [0.1, 0.2]

        monkeypatch.setattr(ref_mod, "MemoryRepository", _FakeMemRepo)
        monkeypatch.setattr(ref_mod, "ReflectionRepository", _FakeRefRepo)
        monkeypatch.setattr(settings, "reflection_threshold", 20, raising=False)

        saved = await ref_mod.ReflectionService.run_reflection_short_txn(
            session_factory=_tracking_factory,
            llm=cast(Any, _SpyLLM()),
            character_id=_CHAR_ID,
            prompts=SimpleNamespace(render=lambda *_a, **_k: "prompt"),
            redis=None,
        )
        assert saved is not None
        assert (
            events.index("db_close") < events.index("llm_reflect") < events.index("llm_embed") < events.index("ref_add")
        )

    async def test_person_memory_debounce_merges_rapid_turns(self) -> None:
        import asyncio

        from src.memory.person_memory_service import (
            _debounce_buffers,
            _debounce_tasks,
            schedule_debounced_person_memory_update,
        )

        calls: list[dict[str, Any]] = []

        class _SpyPMService:
            async def update_memory(self, **kwargs: Any) -> dict[str, int]:
                calls.append(kwargs)
                return {"appended": 1, "invalidated": 0, "commitments": 0}

        svc = cast(Any, _SpyPMService())
        _debounce_buffers.clear()
        _debounce_tasks.clear()

        schedule_debounced_person_memory_update(
            service=svc,
            character_id=_CHAR_ID,
            character_name="小艾",
            user_id="resident",
            platform="web",
            user_message="我最近迷上乌龙茶",
            character_reply="听起来很不错",
            debounce_seconds=0.05,
        )
        t2 = schedule_debounced_person_memory_update(
            service=svc,
            character_id=_CHAR_ID,
            character_name="小艾",
            user_id="resident",
            platform="web",
            user_message="周末还想去书店",
            character_reply="我也常去那里",
            debounce_seconds=0.05,
        )
        await asyncio.wait_for(t2, timeout=2.0)

        assert len(calls) == 1
        assert "乌龙茶" in calls[0]["user_message"] and "书店" in calls[0]["user_message"]

    async def test_list_character_commitments_enforces_ownership(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import src.api.memory as mem_api

        fake_plan = SimpleNamespace(
            id=UUID("01964000-0000-7000-8000-000000000401"),
            title="去书店找旧诗集",
            description="回应约定",
            status="active",
            progress=40,
            deadline=None,
            created_at=datetime(2026, 12, 21, 10, 0, tzinfo=UTC),
            updated_at=datetime(2026, 12, 21, 11, 0, tzinfo=UTC),
        )

        @asynccontextmanager
        async def _fake_session() -> Any:
            class _S:
                async def execute(self, stmt: Any) -> Any:
                    del stmt
                    return SimpleNamespace(scalars=lambda: [fake_plan])

            yield _S()

        monkeypatch.setattr(mem_api.db, "session", _fake_session)

        # 非本人 viewer 访问他人承诺 -> 403
        with pytest.raises(HTTPException) as exc_403:
            await mem_api.list_character_commitments(
                str(_CHAR_ID),
                {"user_id": "resident", "role": "viewer"},
                user_id="someone_else",
                limit=20,
            )
        assert exc_403.value.status_code == 403

        # 本人查询返回承诺清单
        res = await mem_api.list_character_commitments(
            str(_CHAR_ID),
            {"user_id": "resident", "role": "viewer"},
            user_id=None,
            limit=20,
        )
        assert res["total"] == 1
        assert res["data"][0]["title"] == "去书店找旧诗集"

    async def test_embed_multimodal_mock_and_heavy_ops_default_off(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from src.config import Settings

        defaults = Settings.model_fields
        assert defaults["partition_scheduler_enabled"].default is False
        assert defaults["hnsw_reindex_enabled"].default is False
        assert defaults["media_tools_enabled"].default is False
        assert defaults["redundant_readonly_tools_enabled"].default is False
        assert defaults["a2a_enabled"].default is False

        monkeypatch.setattr(settings, "llm_mock_enabled", True, raising=False)
        client = LLMClient()
        try:
            vec = await client.embed_multimodal("樱花树下的咖啡店", image_url="https://example.invalid/a.png")
            assert len(vec) == settings.embedding_dim
        finally:
            await client.close()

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
        states = [cast(Any, SimpleNamespace(character_id=_CHAR_ID, location="cafe"))]
        count = await reh_mod.rebuild_scene_occupancy(cast(Any, _FakeRedis()), states=states)
        assert count == 1
        assert ("delete", ("scene:old_empty_scene:characters",)) in ops
        assert ("hset", ("scene:old_empty_scene:state", "current_count", "0")) in ops
        assert ("hset", ("scene:cafe:state", "current_count", "1")) in ops

    async def test_outbox_relay_batches_redis_calls_with_pipeline(self) -> None:
        from src.core.outbox_relay import OutboxRelay

        pipe_calls: list[str] = []
        executed = 0

        class _Pipe:
            def xadd(self, *args: Any, **kwargs: Any) -> None:
                del args, kwargs
                pipe_calls.append("xadd")

            def publish(self, *args: Any, **kwargs: Any) -> None:
                del args, kwargs
                pipe_calls.append("publish")

            async def execute(self) -> list[Any]:
                nonlocal executed
                executed += 1
                return []

        class _PipeRedis:
            def pipeline(self, transaction: bool = False) -> _Pipe:
                del transaction
                return _Pipe()

        ev1 = SimpleNamespace(
            id=UUID("01964000-0000-7000-8000-000000000501"),
            event_type="share.created",
            aggregate_type="character",
            aggregate_id=str(_CHAR_ID),
            payload={"ok": True},
            created_at=datetime(2026, 12, 22, 8, 0, tzinfo=UTC),
        )
        ev2 = SimpleNamespace(
            id=UUID("01964000-0000-7000-8000-000000000502"),
            event_type="share.created",
            aggregate_type="character",
            aggregate_id=str(_CHAR_ID),
            payload={"ok": True},
            created_at=datetime(2026, 12, 22, 8, 1, tzinfo=UTC),
        )
        session_calls = 0

        @asynccontextmanager
        async def _factory() -> Any:
            class _S:
                async def execute(self, stmt: Any) -> Any:
                    nonlocal session_calls
                    del stmt
                    session_calls += 1
                    if session_calls == 1:
                        return SimpleNamespace(scalars=lambda: [ev1, ev2])
                    return SimpleNamespace(rowcount=2)

            yield _S()

        relay = OutboxRelay(session_factory=_factory, redis=cast(Any, _PipeRedis()))
        published = await relay.publish_batch()
        assert published == 2
        assert executed == 1
        assert pipe_calls == ["xadd", "publish", "xadd", "publish"]

    def test_memory_retention_conditions_protect_hot_accessed_episodes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from src.db.repositories.memory_repo import MemoryRepository

        monkeypatch.setattr(settings, "memory_hot_access_threshold", 5, raising=False)
        now = datetime(2026, 12, 22, 10, 0, tzinfo=UTC)
        low_cond, mid_cond = MemoryRepository.retention_tier_conditions(now, now)
        assert "access_count" in str(low_cond)
        assert "access_count" in str(mid_cond)

    async def test_sleep_consolidation_newest_first_selects_latest_in_chronological_order(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import src.memory.sleep_consolidation as sleep_mod

        captured_prompts: list[str] = []

        # 模拟真实 MemoryRepository.get_by_character_and_time_range(..., newest_first=True) 契约：
        # 截取最新 limit 条后按时间正序（ASC）返回，index 0 最旧、index -1 最新
        base_ts = datetime(2026, 12, 22, 8, 0, tzinfo=UTC)
        episodes_asc = [
            SimpleNamespace(
                content=f"事件-{i}",
                related_characters=[],
                timestamp=base_ts.replace(hour=8 + i // 2, minute=(i % 2) * 30),
            )
            for i in range(20)
        ]

        class _FakeMemRepo:
            def __init__(self, session: Any) -> None:
                del session

            async def get_by_character_and_time_range(
                self, *args: Any, newest_first: bool = False, **kwargs: Any
            ) -> list[Any]:
                del args, kwargs
                assert newest_first is True
                return episodes_asc

        class _SpyLLM:
            async def chat(self, prompt: str, model: str = "utility") -> str:
                del model
                captured_prompts.append(prompt)
                return '{"digest": "充实的一天", "partner_note": ""}'

        class _FakeEpSvc:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                del args, kwargs

            async def create_episode(self, **kwargs: Any) -> Any:
                del kwargs
                return SimpleNamespace(id=UUID("01964000-0000-7000-8000-000000000601"))

        @asynccontextmanager
        async def _factory() -> Any:
            yield object()

        monkeypatch.setattr(sleep_mod, "MemoryRepository", _FakeMemRepo)
        monkeypatch.setattr(sleep_mod, "EpisodeService", _FakeEpSvc)

        svc = sleep_mod.SleepConsolidationService(session_factory=_factory, redis=None, llm=_SpyLLM(), prompts=None)
        res = await svc.consolidate_character(
            _CHAR_ID,
            "小艾",
            world_now=datetime(2026, 12, 22, 23, 30, tzinfo=WORLD_TIMEZONE),
        )
        assert res["consolidated"] is True
        prompt = captured_prompts[0]
        # 最新事件-19 必须入 Prompt，最旧事件-0 必须被截断，且按正序（事件-5 早于 事件-19）
        assert "事件-19" in prompt
        assert "事件-5" in prompt
        assert "事件-0" not in prompt
        assert prompt.index("事件-5") < prompt.index("事件-19")

    async def test_embedding_worker_lease_runs_embed_batch_outside_db_session(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import src.memory.embedding_worker as ew_mod

        active_sessions = 0
        events: list[str] = []
        ep_id = UUID("01964000-0000-7000-8000-000000000701")

        @asynccontextmanager
        async def _tracking_factory() -> Any:
            nonlocal active_sessions
            active_sessions += 1
            events.append("db_open")
            try:
                yield SimpleNamespace(commit=lambda: _async_val(None))
            finally:
                active_sessions -= 1
                events.append("db_close")

        class _LeaseRepo:
            def __init__(self, session: Any) -> None:
                del session

            async def claim_unmaterialized(self, limit: int = 20) -> list[Any]:
                del limit
                events.append("claim")
                return [
                    SimpleNamespace(
                        id=ep_id,
                        character_id=_CHAR_ID,
                        content="午后在公园散步",
                        timestamp=datetime(2026, 12, 22, 14, 0, tzinfo=UTC),
                        fail_count=0,
                    )
                ]

            async def find_paraphrase_duplicate(self, **kwargs: Any) -> bool:
                del kwargs
                return False

            async def update_embedding(self, **kwargs: Any) -> None:
                del kwargs
                events.append("write_emb")

        class _SpyEmbedLLM:
            async def embed_batch(self, texts: list[str]) -> list[list[float]]:
                assert active_sessions == 0, "embed_batch must run outside DB session"
                events.append(f"embed:{len(texts)}")
                return [[0.1, 0.2]]

        monkeypatch.setattr(ew_mod, "MemoryRepository", _LeaseRepo)
        worker = ew_mod.EmbeddingWorker(session_factory=_tracking_factory, llm_client=cast(Any, _SpyEmbedLLM()))
        count = await worker._process_batch()
        assert count == 1
        assert events.index("claim") < events.index("db_close") < events.index("embed:1") < events.index("write_emb")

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
        # 用户已聊过小春（c_friend），且小春与春树关系 65 -> 春树应带有「小春」引荐标记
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

    async def test_reset_world_time_preserves_monotonic_tick_id(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import src.api.admin as admin_mod

        hsets: list[tuple[str, dict[str, str]]] = []

        class _ResetRedis:
            async def hgetall(self, key: str) -> dict[str, str]:
                del key
                return {"world_time": "2026-12-20T08:00:00+08:00"}

            async def delete(self, *keys: str) -> int:
                return len(keys)

            async def hdel(self, key: str, *fields: str) -> int:
                del key
                return len(fields)

            async def hset(self, key: str, mapping: dict[str, str] | None = None, **kwargs: Any) -> int:
                del kwargs
                hsets.append((key, dict(mapping or {})))
                return len(mapping or {})

        fake_engine = SimpleNamespace(tick_id=420, _is_still_leader=lambda: _async_val(True))
        monkeypatch.setattr(admin_mod, "get_redis", lambda: _ResetRedis())
        monkeypatch.setattr(admin_mod, "get_world_engine", lambda: fake_engine)

        res = await admin_mod.reset_world_time({"user_id": "admin", "role": "admin"}, "2026-12-22T09:00:00+08:00")
        assert res["new_time"] == "2026-12-22T09:00:00+08:00"
        by_key = dict(hsets)
        assert by_key["world:state"]["tick_id"] == "420"
        assert by_key["world:state:time"]["tick_id"] == "420"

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

        # 当 WeatherEvolution 失败使 world_state["weather"] 保持为原始 dict 时，快照须安全解包而非写入整段 repr
        await engine._save_world_snapshot(loaded)
        assert len(saved_snapshots) == 1
        assert saved_snapshots[0].weather == "rainy"

    async def test_group_reply_commits_read_before_llm_and_uses_utility_model(self) -> None:
        from src.messaging.service import MessageService

        events: list[str] = []
        used_models: list[str] = []

        class _SpySession:
            async def commit(self) -> None:
                events.append("commit")

        class _SpyLLM:
            async def structured_output(
                self, prompt: str, schema: dict[str, Any], model: str = "chat"
            ) -> dict[str, Any]:
                del prompt, schema
                events.append("llm")
                used_models.append(model)
                return {"should_reply": True, "reason": "relevant"}

        svc = MessageService(
            session=cast(Any, _SpySession()),
            llm=cast(Any, _SpyLLM()),
            prompts=cast(Any, SimpleNamespace(render=lambda *_a, **_k: "judge_prompt")),
        )
        svc.character_repo = cast(
            Any,
            SimpleNamespace(
                get_by_id=lambda _cid: _async_val(SimpleNamespace(traits={"personality": ["友善"]}, backstory="背景"))
            ),
        )
        should, reason = await svc.should_reply_in_group(_CHAR_ID, "小雪", "今天图书馆有新书展览", "qq_1")
        assert should is True
        assert reason == "llm:relevant"
        assert used_models == ["utility"]
        assert events == ["commit", "llm"]

    def test_chat_prompt_puts_shared_rules_before_character_profile(self) -> None:
        prompts = PromptTemplates()
        sys_chat = prompts.system_templates.get("chat", "")
        assert sys_chat.find("[安全底线]") < sys_chat.find("[角色档案]")
        assert sys_chat.find("[严格约束]") < sys_chat.find("[角色档案]")
        assert "你是 {name}" not in sys_chat


class TestDeepAuditRound3Regressions:
    async def test_middleware_validate_api_key_async_respects_redis_revocation(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import src.auth.middleware as mw_mod
        from src.auth.api_keys import APIKeyManager

        class _SharedRedis:
            def __init__(self) -> None:
                self.hashes: dict[str, dict[str, str]] = {}

            async def hset(self, key: str, field: str, value: str) -> int:
                self.hashes.setdefault(key, {})[field] = value
                return 1

            async def hget(self, key: str, field: str) -> str | None:
                return self.hashes.get(key, {}).get(field)

            async def hdel(self, key: str, field: str) -> int:
                return 1 if self.hashes.get(key, {}).pop(field, None) is not None else 0

        shared_redis = _SharedRedis()
        mgr_a = APIKeyManager()
        mgr_b = APIKeyManager()
        monkeypatch.setattr(mw_mod, "api_key_manager", mgr_a)
        monkeypatch.setattr("src.runtime.get_redis", lambda: shared_redis)

        key = await mgr_a.generate_key_async("bot-1", role="operator", redis=shared_redis)
        assert await mw_mod._validate_api_key_async(key) is not None

        # 副本 B 撤销后，副本 A 经中间件异步校验必须拒绝（不得命中过期本地内存缓存）
        assert await mgr_b.revoke_key_async(key, redis=shared_redis) is True
        assert await mw_mod._validate_api_key_async(key) is None

    async def test_handle_user_message_excludes_current_turn_from_history(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from src.messaging.service import MessageService

        prev_id = UUID("01964000-0000-7000-8000-000000000901")
        curr_id = UUID("01964000-0000-7000-8000-000000000902")
        captured_history: list[Any] = []

        class _FakeSession:
            async def commit(self) -> None:
                pass

        svc = MessageService(
            session=cast(Any, _FakeSession()),
            llm=cast(Any, object()),
            prompts=PromptTemplates(),
            redis=None,
        )
        conv = SimpleNamespace(id=UUID("01964000-0000-7000-8000-000000000900"), user_id="resident", context=None)
        char = SimpleNamespace(id=_CHAR_ID, name="小艾", traits={"personality": ["温柔"]}, backstory="咖啡店员")
        state = SimpleNamespace(location="cafe", stamina=80, mood="calm")
        prev_msg = SimpleNamespace(id=prev_id, sender="character", content="欢迎光临")
        curr_msg = SimpleNamespace(id=curr_id, sender="user", content="今天有抹茶吗？")

        svc.conversation_repo = cast(
            Any,
            SimpleNamespace(
                get_or_create=lambda **_k: _async_val(conv),
                touch_last_message=lambda *_a, **_k: _async_val(None),
            ),
        )
        added_calls = 0

        async def _fake_add(**kwargs: Any) -> Any:
            nonlocal added_calls
            added_calls += 1
            if added_calls == 1:
                return curr_msg
            return SimpleNamespace(id=UUID("01964000-0000-7000-8000-000000000903"), **kwargs)

        svc.message_repo = cast(
            Any,
            SimpleNamespace(
                add=_fake_add,
                list_recent=lambda **_k: _async_val([prev_msg, curr_msg]),
                list_by_conversation=lambda **_k: _async_val([]),
            ),
        )
        svc.character_repo = cast(Any, SimpleNamespace(get_character_with_state=lambda _cid: _async_val((char, state))))

        async def _fake_build_context(**kwargs: Any) -> dict[str, Any]:
            del kwargs
            return {}

        async def _fake_generate_reply(**kwargs: Any) -> tuple[str, int, float, str | None]:
            captured_history.extend(kwargs["history"])
            return "有的，刚出炉！", 10, 0.0, None

        monkeypatch.setattr(svc, "_build_context", _fake_build_context)
        monkeypatch.setattr(svc, "_generate_reply", _fake_generate_reply)
        monkeypatch.setattr(
            "src.memory.person_memory_service.schedule_debounced_person_memory_update",
            lambda **_k: None,
        )

        res = await svc.handle_user_message(_CHAR_ID, "resident", "web", "今天有抹茶吗？")
        assert res["content"] == "有的，刚出炉！"
        assert [m.id for m in captured_history] == [prev_id]

    async def test_list_tool_servers_marks_partially_enabled_namespace_enabled(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from src.api.tools import list_tool_servers
        from src.tools.registry import invalidate_enabled_cache

        invalidate_enabled_cache()
        monkeypatch.setattr(settings, "redundant_readonly_tools_enabled", False, raising=False)
        monkeypatch.setattr(settings, "media_tools_enabled", False, raising=False)
        monkeypatch.setattr("src.tools.registry._get_redis", lambda: None)

        res = await list_tool_servers()
        by_name = {item["name"]: item for item in res["data"]}
        assert by_name["world"]["enabled"] is True
        assert by_name["self_info"]["enabled"] is True
        assert by_name["media"]["enabled"] is False
        invalidate_enabled_cache()

    async def test_budget_settle_avoids_extra_hgetall_rtt(self) -> None:
        from src.cost_control.budget_manager import BudgetManager

        class _SpyBudgetRedis:
            def __init__(self) -> None:
                self.hgetall_calls = 0

            async def eval(self, *args: Any) -> list[Any]:
                del args
                return [0, 0.035]

            async def hgetall(self, key: str) -> dict[str, str]:
                del key
                self.hgetall_calls += 1
                return {}

        redis = _SpyBudgetRedis()
        mgr = BudgetManager(cast(Redis, redis), daily_budget_usd=10.0)
        res = await mgr.settle(0.02, 0.015, 300)
        assert res["cost"] == pytest.approx(0.035)
        assert redis.hgetall_calls == 0


class TestBatch4ArchitectureAndMemoryUpgrades:
    async def test_unread_notifications_o1_scard_and_sync(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import src.api.notifications as notif_api
        import src.runtime as rt_mod

        class _SetHashRedis:
            def __init__(self) -> None:
                self.hashes: dict[str, dict[str, str]] = {}
                self.zsets: dict[str, dict[str, float]] = {}
                self.sets: dict[str, set[str]] = {}
                self.kv: dict[str, str] = {}
                self.hmget_calls = 0

            def pipeline(self, transaction: bool = False) -> Any:
                del transaction
                ops: list[tuple[str, tuple[Any, ...]]] = []
                parent = self

                class _P:
                    def hset(self, *a: Any) -> None:
                        ops.append(("hset", a))

                    def zadd(self, *a: Any) -> None:
                        ops.append(("zadd", a))

                    def sadd(self, *a: Any) -> None:
                        ops.append(("sadd", a))

                    def set(self, *a: Any) -> None:
                        ops.append(("set", a))

                    def exists(self, *a: Any) -> None:
                        ops.append(("exists", a))

                    def scard(self, *a: Any) -> None:
                        ops.append(("scard", a))

                    def delete(self, *a: Any) -> None:
                        ops.append(("delete", a))

                    async def execute(self) -> list[Any]:
                        out: list[Any] = []
                        for name, args in ops:
                            if name == "hset":
                                parent.hashes.setdefault(args[0], {})[args[1]] = args[2]
                                out.append(1)
                            elif name == "zadd":
                                parent.zsets.setdefault(args[0], {}).update(args[1])
                                out.append(1)
                            elif name == "sadd":
                                parent.sets.setdefault(args[0], set()).update(args[1:])
                                out.append(len(args) - 1)
                            elif name == "set":
                                parent.kv[args[0]] = args[1]
                                out.append(True)
                            elif name == "exists":
                                out.append(1 if args[0] in parent.kv else 0)
                            elif name == "scard":
                                out.append(len(parent.sets.get(args[0], set())))
                            elif name == "delete":
                                for k in args:
                                    parent.sets.pop(k, None)
                                out.append(1)
                        return out

                return _P()

            async def zcard(self, key: str) -> int:
                return len(self.zsets.get(key, {}))

            async def exists(self, key: str) -> int:
                return 1 if key in self.kv else 0

            async def scard(self, key: str) -> int:
                return len(self.sets.get(key, set()))

            async def hget(self, key: str, field: str) -> str | None:
                return self.hashes.get(key, {}).get(field)

            async def hset(self, key: str, field: str, value: str) -> int:
                self.hashes.setdefault(key, {})[field] = value
                return 1

            async def srem(self, key: str, *members: str) -> int:
                s = self.sets.get(key, set())
                before = len(s)
                s.difference_update(members)
                return before - len(s)

            async def hmget(self, key: str, fields: list[str]) -> list[str | None]:
                del key, fields
                self.hmget_calls += 1
                return []

        redis = _SetHashRedis()
        monkeypatch.setattr(rt_mod, "get_redis", lambda: redis)
        monkeypatch.setattr(notif_api, "get_redis", lambda: redis)

        n1 = await rt_mod.create_notification("alice", "share", "t1", "c1")
        await rt_mod.create_notification("alice", "share", "t2", "c2")

        assert await rt_mod.count_unread_notifications(redis, "alice") == 2
        assert redis.hmget_calls == 0

        await notif_api.mark_notification_read(n1["id"], {"user_id": "alice"})
        assert await rt_mod.count_unread_notifications(redis, "alice") == 1

    async def test_domain_event_stream_consumer_group_and_dedup(self) -> None:
        import json

        from src.messaging.event_subscriber import (
            CHANNEL_ADMIN_COMMAND,
            DomainEventSubscriber,
            publish_admin_command,
        )

        stream_entries: list[tuple[str, dict[str, str]]] = []
        acked: list[str] = []
        handled_commands: list[dict[str, Any]] = []

        class _StreamRedis:
            async def xadd(self, stream: str, fields: dict[str, Any], **kwargs: Any) -> str:
                del stream, kwargs
                msg_id = f"1-{len(stream_entries) + 1}"
                stream_entries.append((msg_id, dict(fields)))
                return msg_id

            async def publish(self, channel: str, data: str) -> int:
                del channel, data
                return 1

            async def xgroup_create(self, *args: Any, **kwargs: Any) -> bool:
                del args, kwargs
                return True

            async def xreadgroup(self, **kwargs: Any) -> list[Any]:
                del kwargs
                if not stream_entries:
                    return []
                batch = list(stream_entries)
                stream_entries.clear()
                return [("aitown:domain_events", batch)]

            async def xack(self, stream: str, group: str, *ids: str) -> int:
                del stream, group
                acked.extend(ids)
                return len(ids)

        redis = _StreamRedis()
        ev_id = await publish_admin_command(redis, {"command": "world.tick", "origin": "remote-api"})
        assert len(stream_entries) == 1

        sub = DomainEventSubscriber(cast(Redis, redis), handle_shares=False, handle_admin_commands=True)

        async def _fake_admin(payload: dict[str, Any]) -> bool:
            handled_commands.append(payload)
            return True

        sub._handle_admin_command = _fake_admin  # type: ignore[method-assign]
        processed = await sub.consume_stream_once()
        assert processed == 1
        assert acked == ["1-1"]
        assert len(handled_commands) == 1

        dup_raw = json.dumps({"id": ev_id, "payload": {"command": "world.tick", "origin": "remote-api"}})
        assert await sub.handle_message(CHANNEL_ADMIN_COMMAND, dup_raw) is False
        assert len(handled_commands) == 1

    async def test_character_fact_trust_precedence_and_procedural_habits(self) -> None:
        from src.db.models import CharacterFact
        from src.memory.admission import TrustLevel
        from src.memory.fact_ledger_service import PROCEDURAL_HABIT_PREDICATE, CharacterFactService

        rows: list[CharacterFact] = []
        src_char_id = UUID("01964000-0000-7000-8000-000000000950")

        class _FakeSession:
            def add(self, obj: Any) -> None:
                if getattr(obj, "id", None) is None:
                    obj.id = UUID(int=len(rows) + 1)
                rows.append(obj)

            async def flush(self) -> None:
                pass

            async def execute(self, stmt: Any) -> Any:
                sql = str(stmt)
                if "FROM characters" in sql:
                    return SimpleNamespace(all=lambda: [(src_char_id, "林汐")])
                if sql.startswith("UPDATE"):
                    return SimpleNamespace(rowcount=1)
                active = [r for r in rows if r.invalidated_at is None]
                return SimpleNamespace(scalars=lambda: list(reversed(active)), all=lambda: [])

        svc = CharacterFactService(cast(Any, _FakeSession()))
        observed = await svc.upsert_fact(
            _CHAR_ID,
            subject="咖啡店",
            predicate="营业状态",
            content="咖啡店今日正常营业",
            trust_level=TrustLevel.AGENT_OBSERVED.value,
            source_character_id=src_char_id,
        )
        assert observed is not None

        hearsay = await svc.upsert_fact(
            _CHAR_ID,
            subject="咖啡店",
            predicate="营业状态",
            content="听说咖啡店倒闭了",
            trust_level=TrustLevel.GOSSIP_HEARSAY.value,
        )
        assert hearsay is observed
        assert len(rows) == 1

        habit = await svc.upsert_fact(
            _CHAR_ID,
            subject="小艾·2026-12-22",
            predicate=PROCEDURAL_HABIT_PREDICATE,
            content="雨天傍晚咖啡店最安静，适合约林汐画画",
        )
        assert habit is not None

        lines = await svc.build_graph_context(_CHAR_ID, limit=6)
        assert any("[习得习惯]" in ln and "雨天傍晚咖啡店" in ln for ln in lines)
        assert any("来源：林汐" in ln for ln in lines)

    async def test_llm_embed_uses_cross_replica_redis_cache(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import json

        kv: dict[str, str] = {}

        class _CacheRedis:
            async def get(self, key: str) -> str | None:
                return kv.get(key)

            async def set(self, key: str, value: str, ex: int | None = None) -> bool:
                del ex
                kv[key] = value
                return True

        monkeypatch.setattr(settings, "llm_mock_enabled", False, raising=False)
        monkeypatch.setattr("src.runtime.get_redis", lambda: _CacheRedis())

        client = LLMClient()
        try:
            key = client._redis_embed_key("樱花小镇咖啡店")
            kv[key] = json.dumps([0.25, 0.75])
            vec = await client.embed("樱花小镇咖啡店")
            assert vec == [0.25, 0.75]
        finally:
            await client.close()

    def test_message_service_extract_memory_cues_filters_relevant_only(self) -> None:
        from src.messaging.service import MessageService

        context = {
            "person_memory": "- 用户最喜欢喝冰乌龙茶\n- 用户周末常去爬山",
            "recent_experiences": "- 下午在咖啡店刚烤好一批抹茶巴斯克蛋糕",
        }
        cues = MessageService._extract_memory_cues(
            context,
            "你最爱的冰乌龙茶我留了一杯，今天咖啡店还新出炉了抹茶巴斯克蛋糕呢！",
        )
        assert len(cues) == 2
        assert any("冰乌龙茶" in c for c in cues)
        assert any("抹茶巴斯克" in c for c in cues)


class TestArchitectureEvolutionBatch4:
    async def test_count_unread_notifications_uses_o1_scard_and_backfills_cold_data(self) -> None:
        import json

        from src.runtime import (
            count_unread_notifications,
            notification_index_key,
            notification_items_key,
            notification_unread_key,
            notification_unread_ready_key,
        )

        user_id = "resident"
        unread_set: set[str] = set()
        ready_kv: dict[str, str] = {}
        zrevrange_calls = 0
        scard_calls = 0

        items = {
            "n1": json.dumps({"id": "n1", "read": False, "title": "未读1"}),
            "n2": json.dumps({"id": "n2", "read": True, "title": "已读"}),
            "n3": json.dumps({"id": "n3", "read": False, "title": "未读2"}),
        }

        class _Pipe:
            def __init__(self) -> None:
                self._ops: list[tuple[str, tuple[Any, ...]]] = []

            def exists(self, key: str) -> None:
                self._ops.append(("exists", (key,)))

            def scard(self, key: str) -> None:
                self._ops.append(("scard", (key,)))

            def delete(self, key: str) -> None:
                self._ops.append(("delete", (key,)))

            def sadd(self, key: str, *vals: str) -> None:
                self._ops.append(("sadd", (key, *vals)))

            def set(self, key: str, val: str) -> None:
                self._ops.append(("set", (key, val)))

            async def execute(self) -> list[Any]:
                nonlocal scard_calls
                out: list[Any] = []
                for op, args in self._ops:
                    if op == "exists":
                        out.append(1 if args[0] in ready_kv else 0)
                    elif op == "scard":
                        scard_calls += 1
                        out.append(len(unread_set))
                    elif op == "delete":
                        unread_set.clear()
                        out.append(1)
                    elif op == "sadd":
                        unread_set.update(args[1:])
                        out.append(len(args) - 1)
                    elif op == "set":
                        ready_kv[args[0]] = args[1]
                        out.append(True)
                return out

        class _NotifRedis:
            def pipeline(self, transaction: bool = False) -> _Pipe:
                del transaction
                return _Pipe()

            async def exists(self, key: str) -> int:
                return 1 if key in ready_kv else 0

            async def scard(self, key: str) -> int:
                del key
                return len(unread_set)

            async def sadd(self, key: str, *vals: str) -> int:
                del key
                unread_set.update(vals)
                return len(vals)

            async def set(self, key: str, val: str) -> bool:
                ready_kv[key] = val
                return True

            async def zrevrange(self, key: str, start: int, end: int) -> list[str]:
                nonlocal zrevrange_calls
                assert key == notification_index_key(user_id)
                zrevrange_calls += 1
                return ["n3", "n2", "n1"][start : end + 1]

            async def hmget(self, key: str, fields: list[str]) -> list[str | None]:
                assert key == notification_items_key(user_id)
                return [items.get(f) for f in fields]

        redis = _NotifRedis()
        # 首次遇到历史冷数据：回填未读 Set 并返回 2
        assert await count_unread_notifications(redis, user_id) == 2
        assert zrevrange_calls == 1
        assert unread_set == {"n1", "n3"}
        assert notification_unread_ready_key(user_id) in ready_kv
        assert notification_unread_key(user_id) == "notifications:unread:resident"

        # 后续查询直接走 O(1) SCARD，不再扫描通知列表
        assert await count_unread_notifications(redis, user_id) == 2
        assert zrevrange_calls == 1
        assert scard_calls >= 2

    async def test_domain_event_subscriber_stream_consumer_group_and_dedup(self) -> None:
        import json

        from src.core.outbox_relay import OUTBOX_STREAM
        from src.messaging.event_subscriber import CHANNEL_SHARE_CREATED, DomainEventSubscriber

        acked: list[str] = []
        delivered: list[dict[str, Any]] = []
        envelope = {
            "id": "evt-stream-001",
            "event_type": "share.created",
            "payload": {
                "character_id": str(_CHAR_ID),
                "character_name": "小艾",
                "content": "咖啡店新品出炉啦",
                "user_ids": ["resident"],
                "origin": "remote-worker",
            },
        }
        serialized = json.dumps(envelope, ensure_ascii=False)

        class _StreamRedis:
            async def xgroup_create(self, stream: str, group: str, id: str = "$", mkstream: bool = True) -> bool:
                del stream, group, id, mkstream
                return True

            async def xreadgroup(self, **kwargs: Any) -> list[Any]:
                del kwargs
                return [(OUTBOX_STREAM, [("1-0", {"event_type": "share.created", "data": serialized})])]

            async def xack(self, stream: str, group: str, *ids: str) -> int:
                del stream, group
                acked.extend(ids)
                return len(ids)

        sub = DomainEventSubscriber(cast(Redis, _StreamRedis()), handle_shares=True)

        async def _spy_deliver(payload: dict[str, Any]) -> None:
            delivered.append(payload)

        sub._deliver_remote_share = _spy_deliver  # type: ignore[method-assign]

        count = await sub.consume_stream_once()
        assert count == 1
        assert acked == ["1-0"]
        assert len(delivered) == 1

        # 同一 event_id 再经 Pub/Sub 到达时必须幂等去重，不重复推送
        dup_consumed = await sub.handle_message(CHANNEL_SHARE_CREATED, serialized)
        assert dup_consumed is False
        assert len(delivered) == 1

    async def test_character_fact_trust_guard_attribution_and_procedural_habit(self) -> None:
        from src.db.models import CharacterFact
        from src.memory.admission import TrustLevel
        from src.memory.fact_ledger_service import PROCEDURAL_HABIT_PREDICATE, CharacterFactService

        source_char_id = UUID("01964000-0000-7000-8000-000000000951")
        stored: list[CharacterFact] = []

        class _FakeFactSession:
            def add(self, obj: Any) -> None:
                if getattr(obj, "id", None) is None:
                    obj.id = UUID(int=len(stored) + 1)
                stored.append(obj)

            async def flush(self) -> None:
                pass

            async def execute(self, stmt: Any) -> Any:
                sql = str(stmt)
                if "FROM characters" in sql:
                    return SimpleNamespace(all=lambda: [(source_char_id, "林汐")])
                if "FROM relations" in sql:
                    return SimpleNamespace(all=lambda: [])
                if sql.startswith("UPDATE"):
                    return SimpleNamespace(rowcount=1)
                active = [r for r in stored if r.invalidated_at is None]
                # 仅在 WHERE 条件含 character_facts.predicate = 时按 subject/predicate 过滤（模拟 upsert_fact 冲突查重）
                if "character_facts.predicate =" in sql:
                    compiled = stmt.compile()
                    params = compiled.params
                    subj = next((v for k, v in params.items() if "subject" in k), None)
                    pred = next((v for k, v in params.items() if "predicate" in k), None)
                    matched = [r for r in active if r.subject == subj and r.predicate == pred]
                    return SimpleNamespace(scalars=lambda: list(reversed(matched)), all=lambda: [])
                return SimpleNamespace(scalars=lambda: list(reversed(active)), all=lambda: [])

        svc = CharacterFactService(cast(Any, _FakeFactSession()))
        # 1. 高可信亲眼所见事实写入
        observed = await svc.upsert_fact(
            _CHAR_ID,
            subject="咖啡店",
            predicate="营业状态",
            content="咖啡店今天照常营业",
            trust_level=TrustLevel.AGENT_OBSERVED.value,
            source_character_id=source_char_id,
        )
        assert observed is not None
        # 2. 低可信谣言不得覆写高可信事实
        rumor_res = await svc.upsert_fact(
            _CHAR_ID,
            subject="咖啡店",
            predicate="营业状态",
            content="听说咖啡店倒闭了",
            trust_level=TrustLevel.GOSSIP_HEARSAY.value,
        )
        assert rumor_res is observed
        assert observed.invalidated_at is None
        # 3. 写入程序性生活习惯并验证图上下文渲染
        await svc.upsert_fact(
            _CHAR_ID,
            subject="小艾·2026-12-22",
            predicate=PROCEDURAL_HABIT_PREDICATE,
            content="雨天傍晚咖啡店靠窗位置安静适合看书",
        )
        lines = await svc.build_graph_context(_CHAR_ID, limit=6)
        assert any("[习得习惯]" in ln and "雨天傍晚" in ln for ln in lines)
        assert any("（来源：林汐）" in ln for ln in lines)

    async def test_llm_embed_uses_cross_replica_redis_cache(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import json

        kv: dict[str, str] = {}

        class _EmbedCacheRedis:
            async def get(self, key: str) -> str | None:
                return kv.get(key)

            async def set(self, key: str, value: str, ex: int | None = None) -> bool:
                del ex
                kv[key] = value
                return True

        monkeypatch.setattr(settings, "llm_mock_enabled", False, raising=False)
        monkeypatch.setattr("src.runtime.get_redis", lambda: _EmbedCacheRedis())

        client_a = LLMClient()
        client_b = LLMClient()
        try:
            vec = [0.25] * settings.embedding_dim
            kv[client_a._redis_embed_key("樱花小镇午后")] = json.dumps(vec)
            # 副本 B 进程内缓存为空，应直接命中 Redis 共享缓存，不触发上游 API
            got = await client_b.embed("樱花小镇午后")
            assert len(got) == settings.embedding_dim
            assert got[0] == pytest.approx(0.25)
        finally:
            await client_a.close()
            await client_b.close()

    def test_extract_memory_cues_filters_relevant_person_and_town_memories(self) -> None:
        from src.messaging.service import MessageService

        context = {
            "person_memory": "- 用户非常喜欢喝冰乌龙茶\n- 用户周末常去爬山",
            "recent_experiences": "- 下午在咖啡店试了新款抹茶巴斯克蛋糕\n- 早上整理了房间",
        }
        cues = MessageService._extract_memory_cues(
            context, "我记得你喜欢冰乌龙茶，今天店里还有刚出炉的抹茶巴斯克蛋糕哦！"
        )
        assert len(cues) == 2
        assert any("乌龙茶" in c for c in cues)
        assert any("抹茶巴斯克" in c for c in cues)

    async def test_has_daily_plan_on_applies_limit_one_for_multi_daily_plans(self) -> None:
        from datetime import date

        from src.db.repositories.plan_repo import PlanRepository

        captured_sql: list[str] = []

        class _CaptureSession:
            async def execute(self, stmt: Any) -> Any:
                captured_sql.append(str(stmt))
                return SimpleNamespace(scalar_one_or_none=lambda: UUID(int=1))

        repo = PlanRepository(cast(Any, _CaptureSession()))
        assert await repo.has_daily_plan_on(_CHAR_ID, date(2026, 12, 22)) is True
        assert "LIMIT" in captured_sql[0].upper()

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
        # 2026-12-26 为周六（weekday=5）：school 须闭馆，cafe 照常营业
        res_weekend = await evo.evolve(redis, 10, {"world_time": "2026-12-26T10:00:00+08:00"})
        assert res_weekend["locations"]["school"]["open"] is False
        assert res_weekend["locations"]["cafe"]["open"] is True
        # 2026-12-28 为周一（weekday=0）：两者均开放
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

    async def test_claim_unmaterialized_batches_lease_into_single_update(self) -> None:
        from src.db.repositories.memory_repo import MemoryRepository

        executed_sql: list[str] = []
        fake_eps = [SimpleNamespace(id=UUID(int=100 + i), character_id=_CHAR_ID) for i in range(5)]

        class _FakeSession:
            async def execute(self, stmt: Any) -> Any:
                executed_sql.append(str(stmt))
                return SimpleNamespace(scalars=lambda: fake_eps)

            async def flush(self) -> None:
                pass

        repo = MemoryRepository(cast(Any, _FakeSession()))
        claimed = await repo.claim_unmaterialized(limit=20, lease_seconds=90)
        assert len(claimed) == 5
        # 1 条 SELECT + 1 条批量 UPDATE（而非 5 条逐行 UPDATE）
        assert len(executed_sql) == 2
        assert executed_sql[1].upper().startswith("UPDATE")

    async def test_search_hybrid_global_rejects_false_allow_flag(self) -> None:
        from src.db.repositories.memory_repo import MemoryRepository

        repo = MemoryRepository(cast(Any, object()))
        with pytest.raises(ValueError, match="allow_cross_character"):
            await repo.search_hybrid_global([0.1, 0.2], top_k=5, allow_cross_character=False)

    async def test_stream_consumer_isolates_failed_entry_and_acks_healthy_ones(self) -> None:
        import json

        from src.core.outbox_relay import OUTBOX_STREAM
        from src.messaging.event_subscriber import DomainEventSubscriber

        acked: list[str] = []
        good_payload = json.dumps(
            {
                "id": "evt-good-1",
                "event_type": "share.created",
                "payload": {"character_id": str(_CHAR_ID), "content": "ok", "origin": "remote"},
            }
        )
        bad_payload = json.dumps(
            {
                "id": "evt-bad-1",
                "event_type": "share.created",
                "payload": {"character_id": str(_CHAR_ID), "content": "boom", "origin": "remote"},
            }
        )

        class _BatchStreamRedis:
            async def xgroup_create(self, *args: Any, **kwargs: Any) -> bool:
                del args, kwargs
                return True

            async def xreadgroup(self, **kwargs: Any) -> list[Any]:
                del kwargs
                return [
                    (
                        OUTBOX_STREAM,
                        [
                            ("1-0", {"event_type": "share.created", "data": bad_payload}),
                            ("2-0", {"event_type": "share.created", "data": good_payload}),
                        ],
                    )
                ]

            async def xack(self, stream: str, group: str, *ids: str) -> int:
                del stream, group
                acked.extend(ids)
                return len(ids)

        sub = DomainEventSubscriber(cast(Redis, _BatchStreamRedis()), handle_shares=True)

        async def _flaky_handle(channel: str, raw_data: str) -> bool:
            del channel
            if "boom" in raw_data:
                raise RuntimeError("transient handler failure")
            return True

        sub.handle_message = _flaky_handle  # type: ignore[method-assign]
        processed = await sub.consume_stream_once()
        assert processed == 1
        assert acked == ["2-0"]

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
        # 非法 world_time 不崩溃
        empty_res = await evo.evolve(
            cast(Redis, _CorruptEventRedis()), tick_id=1, world_state={"world_time": "invalid"}
        )
        assert empty_res == {"active_events": []}
        # 合法 world_time 自动驱逐坏日期事件并保留正常事件
        res = await evo.evolve(
            cast(Redis, _CorruptEventRedis()),
            tick_id=2,
            world_state={"world_time": "2026-12-23T10:00:00+08:00"},
        )
        assert len(res["active_events"]) == 1
        assert res["active_events"][0]["id"] == "good_ev"
        assert any("bad_end" in fields for _k, fields in deleted_fields)
