"""角色 Tick、工具调用、商店稀缺经济与关系/唤醒域审计回归测试。"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest
from fastapi import HTTPException
from redis.asyncio import Redis

import src.core.character.perception as perception_module
import src.core.character.tick as tick_module
from src.actions import ActionRegistry, DecisionResult
from src.config import settings
from src.core.character.tick import CharacterTickEngine
from src.db.session import db as db_singleton
from src.llm import LLMClient, PromptTemplates
from tests.regressions.helpers import CHAR_ID, StubRedis, async_val, make_tick_engine


class TestToolMoodAndInventorySafety:
    async def test_tool_inventory_delta_does_not_mutate_original_dict(self) -> None:
        redis = StubRedis()
        engine = make_tick_engine(redis)
        original_inv = {"coffee": 1}
        context: dict[str, Any] = {"state": {"inventory": original_inv}}

        await engine._apply_tool_deltas(CHAR_ID, {"inventory_delta": {"coffee": 2}}, context)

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

        redis = StubRedis()
        engine = make_tick_engine(redis)
        context: dict[str, Any] = {
            "character": SimpleNamespace(id=CHAR_ID, name="小春", traits={"personality": ["温和"]}),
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
        await engine._apply_tool_deltas(CHAR_ID, {"mood_delta": "happy"}, context)
        assert context.get("tool_mood_override") == "happy"

        await engine._execute_action(CHAR_ID, DecisionResult(action="wait", reason="放松一下"), context)

        assert len(captured_updates) == 1
        assert captured_updates[0]["mood_valence"] is not None
        assert float(captured_updates[0]["mood_valence"]) > 0.0
        assert captured_updates[0]["mood"] != "angry"
        assert "tool_mood_override" not in context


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
            lambda s: SimpleNamespace(get_recent_notable=lambda *_a, **_k: async_val([])),
        )
        monkeypatch.setattr(
            perception_module,
            "ReflectionRepository",
            lambda s: SimpleNamespace(
                search_semantic=lambda *_a, **_k: async_val([]),
                get_by_character=lambda *_a, **_k: async_val([]),
            ),
        )
        monkeypatch.setattr(
            perception_module,
            "DiaryRepository",
            lambda s: SimpleNamespace(get_latest=lambda *_a, **_k: async_val(None)),
        )
        monkeypatch.setattr(
            perception_module,
            "MemoryRepository",
            lambda s: SimpleNamespace(fetch_recent_gossip=lambda *_a, **_k: async_val([])),
        )
        monkeypatch.setattr(
            perception_module,
            "RelationRepository",
            lambda s: SimpleNamespace(get_relations=lambda *_a, **_k: async_val([])),
        )
        monkeypatch.setattr(
            perception_module,
            "CharacterRepository",
            lambda s: SimpleNamespace(get_characters_by_location=lambda *_a, **_k: async_val([])),
        )
        monkeypatch.setattr(
            perception_module,
            "PersonMemoryService",
            lambda **_k: SimpleNamespace(get_top_users_context=lambda *_a, **_kw: async_val("")),
        )

        engine = CharacterTickEngine(
            redis=cast(Redis, StubRedis()),
            registry=ActionRegistry(),
            llm=cast(LLMClient, _FakeLLM()),
            prompts=PromptTemplates(),
        )
        base = {
            "character": SimpleNamespace(id=CHAR_ID, name="小艾", traits={}),
            "state": {"location": "cafe", "mood": "calm"},
            "world": {"tick_id": "1", "world_time": "2026-07-01T10:00:00+08:00"},
        }
        await engine._enrich_perception(CHAR_ID, base)
        assert "llm_embed" in events
        embed_idx = events.index("llm_embed")
        assert events[embed_idx - 1] == "db_exit"


class TestCharacterTickAndToolsRegressions:
    async def test_create_plans_deduplicates_within_same_batch_and_mixed_timezones(self) -> None:
        from src.core.character.plan_applier import PlanChangeApplier

        created: list[dict[str, Any]] = []

        class _FakePlanRepo:
            async def get_active_plans(self, character_id: UUID, world_time: datetime | None = None) -> list[Any]:
                del character_id, world_time
                return [SimpleNamespace(title="晚上去图书馆借诗集", deadline=datetime(2026, 7, 1, 20, 0))]

            async def create_plan(self, character_id: UUID, **fields: Any) -> Any:
                del character_id
                created.append(fields)
                return SimpleNamespace(title=fields["title"], deadline=fields.get("deadline"))

        count = await PlanChangeApplier.create_plans(
            cast(Any, _FakePlanRepo()),
            CHAR_ID,
            [
                {"title": "晚上去图书馆借诗集", "type": "short_term", "deadline": "2026-07-01T21:00:00+08:00"},
                {"title": "去咖啡店品尝抹茶巴斯克", "type": "short_term"},
                {"title": "去咖啡店品尝抹茶巴斯克", "type": "short_term"},
            ],
        )
        assert count == 1
        assert [c["title"] for c in created] == ["去咖啡店品尝抹茶巴斯克"]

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
            "character_id": str(CHAR_ID),
            "state": {"inventory": {"coffee": 2}, "mood": "happy"},
            "relations": {target_id: 50},
        }

        gift_res = await registry.call_tool_with_context(
            "social.give_gift", {"target_id": target_id, "item_id": "coffee"}, ctx
        )
        assert gift_res["success"] is True
        assert gift_res["result"]["success"] is True
        assert gift_res["result"]["character_id"] == str(CHAR_ID)
        assert gift_res["result"]["item_name"] == "咖啡"

        date_res = await registry.call_tool_with_context(
            "social.invite_date", {"target_id": target_id, "scene_id": "cafe"}, ctx
        )
        assert date_res["success"] is True
        assert date_res["result"]["success"] is True
        assert date_res["result"]["character_id"] == str(CHAR_ID)

        conflict_res = await registry.call_tool_with_context(
            "social.resolve_conflict", {"target_id": target_id, "conflict_type": "misunderstanding"}, ctx
        )
        assert conflict_res["success"] is True
        assert conflict_res["result"]["success"] is True
        assert conflict_res["result"]["character_id"] == str(CHAR_ID)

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
            initiator_id=CHAR_ID,
            participants=[{"id": str(CHAR_ID), "name": "小春"}, {"id": str(char_b), "name": "春树"}],
            location="cafe",
            narrative="一起喝了下午茶",
            redis=redis,
            defer_redis=True,
        )
        assert redis_writes == []

        flushed = await svc.flush_pending_redis(redis)
        assert flushed == 2
        assert all(mapping["notes"] == "好朋友" for _k, mapping in redis_writes)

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
        snap = await graph.get_relation(CHAR_ID, target_id)
        assert snap is not None
        assert snap.notes is None
        assert snap.strength == 55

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

        await graph.update_on_interaction(CHAR_ID, target_id, strength_delta=5)
        assert redis_writes == []

        flushed = await graph.flush_cache()
        assert flushed >= 2
        assert len(redis_writes) == flushed
        assert await graph.flush_cache() == 0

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

        wakeup_ts = await schedule_character_wakeup(
            redis, c_busy, duration_minutes=60, clock_multiplier=1 / 3, now_ts=1000.0
        )
        assert wakeup_ts is not None and wakeup_ts > 1050.0

        due = await filter_due_characters(redis, [c_busy, c_new], now_ts=1010.0)
        assert due == [c_new]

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

        uniform = compute_action_entropy({"move": 10, "chat_with": 10, "eat": 10, "read_book": 10})
        assert uniform.normalized_entropy == 1.0
        assert uniform.shannon_entropy == 2.0

        monotone = compute_action_entropy({"relax": 50})
        assert monotone.normalized_entropy == 0.0
        assert monotone.dominant_action == "relax"

        assert compute_scene_gini({"cafe": 4, "park": 4, "library": 4}) == 0.0
        assert compute_scene_gini({"cafe": 12, "park": 0, "library": 0}) > 0.6

        disp = compute_relation_dispersion([20, 45, 75, 95])
        assert disp.total_edges == 4
        assert disp.best_friend_ratio == 0.25
        assert disp.std_strength > 20.0
        assert compute_commitment_fulfillment_rate(4, 3) == 0.75
        assert compute_commitment_fulfillment_rate(0, 0) == 1.0

    async def test_media_tools_opt_in_and_a2a_feature_flag(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from fastapi import Response as FastAPIResponse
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
            await interop_mod.get_town_agent_card(req, FastAPIResponse())
        assert exc_404.value.status_code == 404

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

    async def test_has_daily_plan_on_applies_limit_one_for_multi_daily_plans(self) -> None:
        from src.db.repositories.plan_repo import PlanRepository

        captured_sql: list[str] = []

        class _CaptureSession:
            async def execute(self, stmt: Any) -> Any:
                captured_sql.append(str(stmt))
                return SimpleNamespace(scalar_one_or_none=lambda: UUID(int=1))

        repo = PlanRepository(cast(Any, _CaptureSession()))
        assert await repo.has_daily_plan_on(CHAR_ID, date(2026, 12, 22)) is True
        assert "LIMIT" in captured_sql[0].upper()

    async def test_shop_dynamic_market_pricing_and_limited_story_stock(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import src.tools.shop as shop_mod
        from src.core.world.evolutions.event_evolution import EVENTS_KEY
        from src.core.world.evolutions.resource_evolution import RESOURCES_KEY
        from src.core.world.story_director import DEFAULT_STORY_EVENTS, story_stock_key

        event_id = "story-2026-12-23-cafe_matcha_limited"
        matcha_event = dict(DEFAULT_STORY_EVENTS[0], id=event_id)

        class _MarketRedis:
            def __init__(self) -> None:
                self.hashes: dict[str, dict[str, str]] = {
                    RESOURCES_KEY: {
                        "coffee": json.dumps({"inventory": 2, "price": 50.0, "base_price": 25.0}),
                    },
                    EVENTS_KEY: {
                        event_id: json.dumps(matcha_event, ensure_ascii=False),
                    },
                }
                self.kv: dict[str, str] = {story_stock_key(event_id): "3"}

            async def hgetall(self, key: str) -> dict[str, str]:
                return dict(self.hashes.get(key, {}))

            async def hget(self, key: str, field: str) -> str | None:
                return self.hashes.get(key, {}).get(field)

            async def hset(self, key: str, field: str, value: str) -> int:
                self.hashes.setdefault(key, {})[field] = value
                return 1

            async def get(self, key: str) -> str | None:
                return self.kv.get(key)

            async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
                del ex
                if nx and key in self.kv:
                    return False
                self.kv[key] = value
                return True

        redis = _MarketRedis()
        monkeypatch.setattr(shop_mod, "get_redis", lambda: redis)

        # 1. 常规商品 coffee 联动 2.0x 宏观物价并同步扣减世界资源库存
        buy_coffee = await shop_mod.buy_item("coffee", 2, current_money=300)
        assert buy_coffee["success"] is True
        assert buy_coffee["unit_price"] >= 45
        assert buy_coffee["remaining_stock"] == 0
        # 库存耗尽后再买必须被拒绝
        sold_out_coffee = await shop_mod.buy_item("coffee", 1, current_money=300)
        assert sold_out_coffee["success"] is False
        assert "库存不足" in str(sold_out_coffee["error"])

        # 2. Story Director 限量活动商品 matcha_basque 每日限量 3 份，售罄即拒
        buy_lim_1 = await shop_mod.buy_item("matcha_basque", 2, current_money=500)
        assert buy_lim_1["success"] is True
        assert buy_lim_1["remaining_stock"] == 1

        buy_lim_overflow = await shop_mod.buy_item("matcha_basque", 2, current_money=500)
        assert buy_lim_overflow["success"] is False
        assert "仅剩 1 份" in str(buy_lim_overflow["error"])

        buy_lim_last = await shop_mod.buy_item("matcha_basque", 1, current_money=500)
        assert buy_lim_last["success"] is True
        assert buy_lim_last["remaining_stock"] == 0

        buy_lim_empty = await shop_mod.buy_item("matcha_basque", 1, current_money=500)
        assert buy_lim_empty["success"] is False
        assert "已售罄" in str(buy_lim_empty["error"])

    def test_mixin_mro_contains_no_not_implemented_shadowing(self) -> None:
        """防止 Mixin 类型桩遮蔽同级 Mixin 的真实方法实现（MRO 回归守卫）。"""
        import inspect

        from src.adapters.onebot import OneBotAdapter
        from src.messaging.service import MessageService

        for cls in (OneBotAdapter, CharacterTickEngine, LLMClient, MessageService):
            for name, member in inspect.getmembers(cls, predicate=inspect.isfunction):
                if name.startswith("__") and name.endswith("__"):
                    continue
                src = inspect.getsource(member)
                assert "raise NotImplementedError" not in src, (
                    f"{cls.__name__}.{name} resolved to a NotImplementedError stub (MRO shadowing)"
                )

    async def test_perception_injects_limited_event_stock_hints_and_uses_retrieval_cache(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from src.core.world.evolutions.event_evolution import EVENTS_KEY
        from src.core.world.story_director import DEFAULT_STORY_EVENTS, story_stock_key
        from src.memory.retrieval_service import invalidate_retrieval_cache

        invalidate_retrieval_cache()

        event_id = "story-2026-12-24-cafe_matcha_limited"
        matcha_event = {**DEFAULT_STORY_EVENTS[0], "id": event_id}
        stock_store: dict[str, str] = {story_stock_key(event_id): "1"}
        kv_store: dict[str, str] = {}
        search_calls = 0

        class _Pipe:
            def __init__(self, parent: Any) -> None:
                self._parent = parent
                self._ops: list[tuple[str, tuple[Any, ...]]] = []

            def hgetall(self, key: str) -> None:
                self._ops.append(("hgetall", (key,)))

            def lrange(self, key: str, start: int, end: int) -> None:
                self._ops.append(("lrange", (key, start, end)))

            def get(self, key: str) -> None:
                self._ops.append(("get", (key,)))

            async def execute(self) -> list[Any]:
                out: list[Any] = []
                for op, args in self._ops:
                    if op == "hgetall":
                        out.append(await self._parent.hgetall(args[0]))
                    elif op == "lrange":
                        out.append(await self._parent.lrange(args[0], args[1], args[2]))
                    elif op == "get":
                        out.append(await self._parent.get(args[0]))
                return out

        class _FullRedis:
            def pipeline(self, transaction: bool = False) -> _Pipe:
                del transaction
                return _Pipe(self)

            async def hgetall(self, key: str) -> dict[str, str]:
                if key == EVENTS_KEY:
                    return {event_id: json.dumps(matcha_event, ensure_ascii=False)}
                return {}

            async def lrange(self, key: str, start: int, end: int) -> list[str]:
                del key, start, end
                return []

            async def get(self, key: str) -> str | None:
                if key in stock_store:
                    return stock_store[key]
                return kv_store.get(key)

            async def set(self, key: str, value: str, ex: int | None = None) -> bool:
                del ex
                kv_store[key] = value
                return True

        class _FakeRetrievalSvc:
            def __init__(self, llm: Any, repo: Any) -> None:
                del llm, repo

            async def search_with_vec(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
                nonlocal search_calls
                del args, kwargs
                search_calls += 1
                return [{"id": CHAR_ID, "content": "上次在咖啡店喝到好喝的拿铁", "importance": 7}]

        class _FakeLLM:
            async def embed(self, text: str) -> list[float]:
                del text
                return [0.25, 0.75]

        @asynccontextmanager
        async def _fake_session() -> Any:
            class _S:
                async def rollback(self) -> None:
                    pass

                async def execute(self, stmt: Any) -> Any:
                    del stmt
                    return SimpleNamespace(scalars=lambda: [], all=lambda: [])

            yield _S()

        monkeypatch.setattr(settings, "memory_retrieval_cache_ttl_seconds", 20, raising=False)
        monkeypatch.setattr(db_singleton, "session", _fake_session)
        monkeypatch.setattr(
            perception_module,
            "PlanRepository",
            lambda s: SimpleNamespace(get_active_plans=lambda *_a, **_k: async_val([])),
        )
        monkeypatch.setattr(perception_module, "RetrievalService", _FakeRetrievalSvc)
        monkeypatch.setattr(
            perception_module,
            "WorldEventRepository",
            lambda s: SimpleNamespace(get_recent_notable=lambda *_a, **_k: async_val([])),
        )
        monkeypatch.setattr(
            perception_module,
            "ReflectionRepository",
            lambda s: SimpleNamespace(
                search_semantic=lambda *_a, **_k: async_val([]),
                get_by_character=lambda *_a, **_k: async_val([]),
            ),
        )
        monkeypatch.setattr(
            perception_module,
            "DiaryRepository",
            lambda s: SimpleNamespace(get_latest=lambda *_a, **_k: async_val(None)),
        )
        monkeypatch.setattr(
            perception_module,
            "MemoryRepository",
            lambda s: SimpleNamespace(fetch_recent_gossip=lambda *_a, **_k: async_val([])),
        )
        monkeypatch.setattr(
            perception_module,
            "RelationRepository",
            lambda s: SimpleNamespace(get_relations=lambda *_a, **_k: async_val([])),
        )
        monkeypatch.setattr(
            perception_module,
            "CharacterRepository",
            lambda s: SimpleNamespace(get_characters_by_location=lambda *_a, **_k: async_val([])),
        )
        monkeypatch.setattr(
            perception_module,
            "ActionRepository",
            lambda s: SimpleNamespace(get_by_character=lambda *_a, **_k: async_val([])),
        )
        monkeypatch.setattr(
            perception_module,
            "PersonMemoryService",
            lambda **_k: SimpleNamespace(get_top_users_context=lambda *_a, **_kw: async_val("")),
        )

        engine = CharacterTickEngine(
            redis=cast(Redis, _FullRedis()),
            registry=ActionRegistry(),
            llm=cast(LLMClient, _FakeLLM()),
            prompts=PromptTemplates(),
        )
        base = {
            "character": SimpleNamespace(id=CHAR_ID, name="小艾", traits={}),
            "state": {"location": "cafe", "mood": "calm"},
            "world": {"tick_id": "1", "world_time": "2026-12-24T10:00:00+08:00"},
        }

        # 首次感知：命中限量库存 1 份提示 + 执行 1 次向量检索并写入短 TTL 缓存
        ctx1 = await engine._enrich_perception(CHAR_ID, base)
        assert "仅剩最后 1 份" in ctx1["world_events"]
        assert "matcha_basque" in ctx1["world_events"]
        assert "就在你当前所在场景" in ctx1["world_events"]
        assert search_calls == 1
        assert len(ctx1["memories"]) == 1

        # 第二次同语义感知（清空 L1 验证跨副本 L2 Redis 检索缓存 + 实时展示「已售罄」）
        invalidate_retrieval_cache(CHAR_ID)
        stock_store[story_stock_key(event_id)] = "0"
        ctx2 = await engine._enrich_perception(CHAR_ID, base)
        assert search_calls == 1
        assert ctx2["memories"][0]["id"] == CHAR_ID
        assert "今日已售罄" in ctx2["world_events"]
        invalidate_retrieval_cache()

    async def test_social_tiers_unified_with_relation_graph_and_group_activity_batched_deferred_budget(self) -> None:
        from src.memory.group_activity_service import GroupActivityService
        from src.modules.relation.graph import RelationGraph
        from src.tools.social import _get_relation_tier

        # 1. tools/social.py 与 RelationGraph.UPGRADE_THRESHOLDS 全量 0..100 严格一致（单一真相源）
        graph = RelationGraph(cast(Any, None), cast(Any, None))
        for strength in range(0, 101):
            tier_name, _mult, _limit = _get_relation_tier(strength)
            assert tier_name == graph._determine_type(strength), f"strength={strength} 等级不一致"

        # 2. GroupActivityService(defer_redis=True) 单次批量预取全部关系边，且在提交前绝不写入 Redis 配额键
        char_a = UUID("01964000-0000-7000-8000-0000000000a1")
        char_b = UUID("01964000-0000-7000-8000-0000000000a2")
        char_c = UUID("01964000-0000-7000-8000-0000000000a3")
        set_calls: list[str] = []
        hset_calls: list[str] = []
        select_count = 0

        class _DeferredRedis:
            def __init__(self) -> None:
                self.occupied: set[str] = set()

            async def exists(self, key: str) -> int:
                return 1 if key in self.occupied else 0

            async def set(self, key: str, value: str, nx: bool = False, ex: int | None = None) -> bool:
                del value, ex
                set_calls.append(key)
                if nx and key in self.occupied:
                    return False
                self.occupied.add(key)
                return True

            async def hset(self, key: str, mapping: dict[str, str] | None = None) -> int:
                hset_calls.append(key)
                return len(mapping or {})

            async def expire(self, key: str, ttl: int) -> bool:
                del key, ttl
                return True

        class _BatchSession:
            async def execute(self, stmt: Any) -> Any:
                nonlocal select_count
                sql = str(stmt).upper()
                if sql.startswith("SELECT"):
                    select_count += 1
                    return SimpleNamespace(
                        all=lambda: [
                            (char_a, char_b, 40, "旧友"),
                            (char_b, char_a, 42, "默契"),
                        ]
                    )
                return SimpleNamespace(rowcount=1)

        class _EpStub:
            async def create_episode(self, *args: Any, **kwargs: Any) -> Any:
                del args, kwargs
                return object()

        redis = _DeferredRedis()
        svc = GroupActivityService(cast(Any, _BatchSession()), cast(Any, _EpStub()))
        await svc.persist(
            initiator_id=char_a,
            participants=[
                {"id": str(char_a), "name": "小艾"},
                {"id": str(char_b), "name": "林汐"},
                {"id": str(char_c), "name": "阿澄"},
            ],
            location="cafe",
            narrative="三人一起喝手冲咖啡",
            redis=redis,
            defer_redis=True,
        )
        # 3 人 6 条有向边仅触发 1 次批量 SELECT 预取，且事务提交前零 Redis 写（回滚不烧配额）
        assert select_count == 1
        assert set_calls == []
        assert hset_calls == []

        flushed = await svc.flush_pending_redis(redis)
        assert flushed == 6
        assert len(set_calls) == 6
        assert len(hset_calls) == 6

    async def test_piano_action_awareness_discrepancy_emotion_and_memory_feedback(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from src.actions import Action, ActionCategory, ActionRegistry, DecisionResult
        from src.core.character import tick as tick_mod
        from src.core.character.emotion import evolve_emotion
        from src.core.character.memory_pipeline import (
            build_memory_content,
            compute_action_importance,
            should_persist_memory,
        )
        from src.modules.movement.system import MovementResult
        from src.modules.town.schema import Scene, SceneType
        from src.observability.metrics import ACTION_DISCREPANCY_TOTAL

        # 1. 情绪动力学：相同状态下存在预期偏差时效价降低、唤醒度微升
        base_v, base_a, _ = evolve_emotion(0.3, 0.4, action_id="wait", discrepancy_severity=0.0)
        disc_v, disc_a, _ = evolve_emotion(0.3, 0.4, action_id="wait", discrepancy_severity=0.6)
        assert disc_v < base_v
        assert disc_a > base_a

        # 2. 记忆管道：预期偏差融入叙事、提升重要度至 >=6 且绕过普通 wait 显著性门禁
        discrepancies = [
            {
                "kind": "move_rejected",
                "intended_action": "move",
                "detail": "本想前往书店，但场景 bookstore 当前未开放",
                "severity": 0.55,
            }
        ]
        wait_decision = DecisionResult(action="wait", reason="原计划去书店买诗集")
        imp_plain = compute_action_importance(wait_decision)
        imp_disc = compute_action_importance(wait_decision, discrepancies=discrepancies)
        assert imp_disc >= 6 and imp_disc > imp_plain
        mem_text = build_memory_content("小艾", {"location": "home"}, wait_decision, discrepancies=discrepancies)
        assert "事与愿违" in mem_text and "书店" in mem_text
        assert should_persist_memory(
            wait_decision,
            {"state": {"location": "home"}, "post_state": {"location": "home"}, "action_discrepancies": discrepancies},
            importance=2,
        )

        # 3. 端到端 _execute_action：目标场景打烊导致 move 回退 wait，写偏差记录、累加指标并压低效价
        reg = ActionRegistry()
        reg.register(Action(id="move", name="移动", category=ActionCategory.MOVE, duration_minutes=5, energy_cost=2))
        reg.register(Action(id="wait", name="等待", category=ActionCategory.LIFE, duration_minutes=10, energy_cost=0))

        recorded_actions: list[Any] = []

        class _FakeActionRepo:
            def __init__(self, session: Any) -> None:
                del session

            async def add(self, record: Any) -> None:
                recorded_actions.append(record)

        class _FakeCharRepo:
            def __init__(self, session: Any) -> None:
                del session

            async def update_state(self, *args: Any, **kwargs: Any) -> bool:
                del args, kwargs
                return True

        class _FakePlanRepo:
            def __init__(self, session: Any) -> None:
                del session

            async def get_active_plans(self, *args: Any, **kwargs: Any) -> list[Any]:
                del args, kwargs
                return []

        class _FakeMovement:
            async def calculate_move(self, *args: Any, **kwargs: Any) -> MovementResult:
                del args, kwargs
                return MovementResult(success=False, path=[], total_minutes=5, reason="场景 bookstore 当前未开放")

        class _FakeLoader:
            def get_scene(self, scene_id: str) -> Scene | None:
                if scene_id == "bookstore":
                    return Scene(id="bookstore", name="书店", type=SceneType.INDOOR, open_hours=[9, 20], capacity=10)
                return None

        class _StubRedis:
            async def hset(self, *args: Any, **kwargs: Any) -> int:
                del args, kwargs
                return 1

        @asynccontextmanager
        async def _fake_session() -> Any:
            yield SimpleNamespace(add=lambda _obj: None)

        monkeypatch.setattr(tick_mod, "ActionRepository", _FakeActionRepo)
        monkeypatch.setattr(tick_mod, "CharacterRepository", _FakeCharRepo)
        monkeypatch.setattr(tick_mod, "PlanRepository", _FakePlanRepo)
        monkeypatch.setattr(tick_mod, "get_movement_system", lambda: _FakeMovement())
        monkeypatch.setattr(tick_mod, "get_scene_loader", lambda: _FakeLoader())
        monkeypatch.setattr(tick_mod, "get_duration_calculator", lambda: None)
        monkeypatch.setattr(tick_mod.db, "session", _fake_session)
        monkeypatch.setattr(settings, "action_awareness_enabled", True, raising=False)
        monkeypatch.setattr(settings, "continuous_emotion_enabled", True, raising=False)

        before_cnt = ACTION_DISCREPANCY_TOTAL.labels(kind="move_rejected")._value.get()
        engine = CharacterTickEngine(
            redis=cast(Redis, _StubRedis()),
            registry=reg,
            llm=cast(LLMClient, object()),
            prompts=PromptTemplates(),
        )
        ctx: dict[str, Any] = {
            "character": SimpleNamespace(id=CHAR_ID, name="小艾", traits={"personality": ["温和"]}),
            "state": {
                "location": "home",
                "stamina": 80,
                "satiety": 70,
                "money": 200,
                "phone_battery": 80,
                "social_energy": 70,
                "mood": "calm",
                "mood_valence": 0.2,
                "mood_arousal": 0.3,
            },
            "world": {"world_time": "2026-12-27T22:30:00+08:00", "weather": "sunny"},
        }
        await engine._execute_action(
            CHAR_ID,
            DecisionResult(action="move", reason="去书店买诗集", params={"target_scene": "bookstore"}),
            ctx,
        )
        assert ACTION_DISCREPANCY_TOTAL.labels(kind="move_rejected")._value.get() == before_cnt + 1
        assert len(ctx.get("action_discrepancies", [])) == 1
        assert ctx["post_state"]["mood_valence"] < 0.2
        assert len(recorded_actions) == 1
        assert "[预期偏差]" in str(recorded_actions[0].result)

    def test_belief_weighted_scene_gravity_ranks_social_events_needs_and_filters_closed_full(self) -> None:
        from src.core.character.decision_builder import format_decision_sections
        from src.core.character.scene_gravity import format_scene_gravity_hints, rank_scenes_by_gravity
        from src.modules.town.schema import Scene, SceneType

        scenes = {
            "home": Scene(id="home", name="家", type=SceneType.INDOOR, open_hours=[0, 24], capacity=5),
            "cafe": Scene(
                id="cafe",
                name="咖啡店",
                type=SceneType.INDOOR,
                open_hours=[7, 22],
                capacity=10,
                activities=["eat", "chat"],
            ),
            "park": Scene(
                id="park",
                name="公园",
                type=SceneType.OUTDOOR,
                open_hours=[0, 24],
                capacity=20,
                activities=["walk"],
            ),
            "bookstore": Scene(
                id="bookstore",
                name="书店",
                type=SceneType.INDOOR,
                open_hours=[9, 20],
                capacity=8,
                activities=["read"],
            ),
            "library": Scene(
                id="library",
                name="图书馆",
                type=SceneType.INDOOR,
                open_hours=[9, 20],
                capacity=10,
                activities=["study"],
            ),
            "school": Scene(
                id="school",
                name="学校",
                type=SceneType.INDOOR,
                open_hours=[8, 17],
                capacity=20,
                workday_only=True,
            ),
        }

        class _StubSceneLoader:
            def get_travel_time(self, src: str, dst: str) -> int | None:
                del src
                return {"cafe": 5, "park": 4, "bookstore": 6, "library": 7, "school": 8}.get(dst)

            def is_scene_open(self, scene_id: str, hour: int, is_workday: bool = True) -> bool:
                s = scenes[scene_id]
                if s.workday_only and not is_workday:
                    return False
                return s.open_hours[0] <= hour < s.open_hours[1]

        ranked = rank_scenes_by_gravity(
            current_location="home",
            scenes=scenes,
            scene_loader=_StubSceneLoader(),
            scene_runtime={
                "cafe": (0.2, ["friend-1", "friend-2"]),
                "park": (0.1, []),
                "bookstore": (1.0, ["full-1"]),  # 满员应被过滤
                "library": (0.1, []),
            },
            relations_map={"friend-1": 85, "friend-2": 60},
            state={"stamina": 80, "satiety": 35, "money": 200, "social_energy": 70},
            character_traits={"personality": ["开朗", "热情"]},
            plans=[SimpleNamespace(title="去咖啡店尝限定蛋糕")],
            active_events=[
                (
                    "ev-matcha",
                    {
                        "name": "咖啡店限定抹茶巴斯克",
                        "scene": "cafe",
                        "limited_item": {"item_id": "matcha_basque", "daily_stock": 3},
                    },
                )
            ],
            limited_stocks={"ev-matcha": 2},
            hour=10,
            is_workday=False,  # 周末 school 应被过滤
            weather="rainy",  # 下雨室外 park 应衰减
            weather_move_multiplier=1.5,
            top_k=3,
        )
        ranked_ids = [c.scene_id for c in ranked]
        # 1. 满员 bookstore 与周末闭馆 school 绝不出现在推荐中
        assert "bookstore" not in ranked_ids
        assert "school" not in ranked_ids
        # 2. 咖啡店叠加熟人 + 限量活动 + 饥饿需求 + 计划契合，必须稳居第一
        assert ranked[0].scene_id == "cafe"
        assert ranked[0].travel_minutes == 8  # round(5 * 1.5)
        assert any("熟人" in r for r in ranked[0].reasons)
        assert any("限定" in r for r in ranked[0].reasons)

        # 3. 格式化并注入 decision_builder 的 scenes 段落
        hints = format_scene_gravity_hints(ranked)
        assert "咖啡店(cafe)" in hints
        sections = format_decision_sections(
            character=SimpleNamespace(name="小艾", traits={}),
            state={"location": "home"},
            world={"world_time": "2026-12-27T10:00:00+08:00"},
            context={"scene_gravity_hints": hints},
            candidates=[],
        )
        assert "推荐可前往地点" in sections["scenes"]
        assert "咖啡店(cafe)" in sections["scenes"]
