"""RFC-0001 新一代架构核心回归测试。

覆盖：
- 虚拟时钟与动作耗时换算（core.clock）
- System 1 确定性快路径与进行中动作门控（core.character.system1）
- Virtual Actor 串行邮箱与一致性哈希分片（core.character.actor）
- Hybrid RRF 记忆重排（db.repositories.memory_repo）
- Transactional Outbox 中继（core.outbox_relay）
- 通知中心 Hash + ZSet 按 ID 幂等读写（runtime）
- Prompt Prefix Caching 分层结构与决策字段一致性（satiety / planId）
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from redis.asyncio import Redis

from src.actions import ActionRegistry, register_all
from src.core.character.actor import ActorEvent, ActorEventKind, ActorSupervisor, owns_character_shard
from src.core.character.system1 import DecisionPath, evaluate_fast_path
from src.core.clock import (
    WORLD_TIMEZONE,
    compute_action_end_time,
    is_action_active,
    parse_world_hour,
    parse_world_time,
)
from src.core.outbox_relay import OUTBOX_PUBSUB_PREFIX, OUTBOX_STREAM, OutboxRelay
from src.db.repositories.memory_repo import MemoryRepository
from src.llm.prompts import PromptTemplates
from src.modules.town.loader import SceneLoader
from src.paths import find_project_root


class _NoopRedis:
    pass


def _populated_registry() -> ActionRegistry:
    root = find_project_root()
    loader = SceneLoader(cast(Redis, _NoopRedis()))
    loader.load_configs_sync(root / "configs" / "scenes.yaml", root / "configs" / "world-map.yaml")
    reg = ActionRegistry(scene_loader=loader)
    register_all(reg)
    return reg


class TestVirtualClock:
    def test_parses_iso_and_json_quoted_world_time(self) -> None:
        dt1 = parse_world_time("2026-07-01T14:30:00")
        dt2 = parse_world_time('"2026-07-01T14:30:00+08:00"')
        assert dt1 is not None and dt2 is not None
        assert dt1 == dt2
        assert dt1.tzinfo == WORLD_TIMEZONE
        assert parse_world_hour("19:45") == 19
        assert parse_world_hour("2026-07-01T06:15:00") == 6

    def test_action_end_time_uses_virtual_clock(self) -> None:
        now = datetime(2026, 7, 1, 22, 0, tzinfo=WORLD_TIMEZONE)
        end = compute_action_end_time(now, 480)
        assert end == datetime(2026, 7, 2, 6, 0, tzinfo=WORLD_TIMEZONE)
        action = {"action_id": "sleep", "virtual_end_time": end.isoformat()}
        assert is_action_active(action, now + timedelta(minutes=10)) is True
        assert is_action_active(action, end) is False


class TestSystem1FastPath:
    def test_busy_action_skips_llm_without_interrupt(self) -> None:
        reg = _populated_registry()
        now = datetime(2026, 7, 1, 10, 0, tzinfo=WORLD_TIMEZONE)
        end = compute_action_end_time(now, 120)
        state = {
            "location": "cafe",
            "stamina": 70,
            "satiety": 70,
            "money": 200,
            "phone_battery": 80,
            "social_energy": 60,
            "current_action": {"action_id": "work_parttime_cafe", "virtual_end_time": end.isoformat()},
        }
        cands = reg.get_candidates(state, scene="cafe")

        # 动作进行中且无中断 -> skip_busy
        res_busy = evaluate_fast_path(state=state, candidates=cands, world_now=now + timedelta(minutes=20))
        assert res_busy.path == DecisionPath.SKIP_BUSY

        # 有高优先级中断 -> 唤醒 system2
        res_irq = evaluate_fast_path(
            state=state,
            candidates=cands,
            world_now=now + timedelta(minutes=20),
            has_interrupt=True,
        )
        assert res_irq.path == DecisionPath.SYSTEM2

    def test_physiological_extremes_route_to_system1(self) -> None:
        reg = _populated_registry()
        now = datetime(2026, 7, 1, 14, 0, tzinfo=WORLD_TIMEZONE)
        tired_state = {
            "location": "home",
            "stamina": 10,
            "satiety": 60,
            "money": 100,
            "phone_battery": 80,
            "social_energy": 50,
            "current_action": None,
        }
        res = evaluate_fast_path(
            state=tired_state,
            candidates=reg.get_candidates(tired_state, scene="home"),
            world_now=now,
        )
        assert res.path == DecisionPath.SYSTEM1
        assert res.decision is not None and res.decision.action == "sleep"

        hungry_state = {**tired_state, "stamina": 70, "satiety": 10}
        res_eat = evaluate_fast_path(
            state=hungry_state,
            candidates=reg.get_candidates(hungry_state, scene="home"),
            world_now=now,
        )
        assert res_eat.path == DecisionPath.SYSTEM1
        assert res_eat.decision is not None and res_eat.decision.action == "eat_at_home"


class TestVirtualActorAndSharding:
    def test_sharding_partitions_all_characters_mutually_exclusively(self) -> None:
        ids = [uuid4() for _ in range(48)]
        for cid in ids:
            owners = [idx for idx in range(4) if owns_character_shard(cid, idx, 4)]
            assert len(owners) == 1

    async def test_actor_serializes_events_per_character(self) -> None:
        cid = uuid4()
        active_count = 0
        max_concurrent = 0
        seen: list[str] = []

        async def handler(char_id: UUID, ev: ActorEvent) -> None:
            nonlocal active_count, max_concurrent
            assert char_id == cid
            active_count += 1
            max_concurrent = max(max_concurrent, active_count)
            seen.append(str(ev.payload.get("seq")))
            await asyncio.sleep(0.005)
            active_count -= 1

        sup = ActorSupervisor(handler, shard_index=0, shard_total=1)
        for i in range(6):
            assert sup.dispatch(cid, ActorEvent(kind=ActorEventKind.TICK, payload={"seq": i}))
        await sup.drain(timeout=5.0)
        await sup.stop_all()

        assert max_concurrent == 1
        assert seen == ["0", "1", "2", "3", "4", "5"]


class TestHybridRRFAndOutbox:
    def test_rrf_boosts_exact_entity_match(self) -> None:
        candidates = [
            {"id": "1", "content": "今天天气不错，在公园散步", "final_score": 0.90},
            {"id": "2", "content": "在星光咖啡馆遇到了林晓，聊起手冲豆子", "final_score": 0.85},
            {"id": "3", "content": "下午在家里整理了书架", "final_score": 0.80},
        ]
        ranked = MemoryRepository.rerank_with_rrf(candidates, query_text="林晓 咖啡馆", top_k=2)
        assert ranked[0]["id"] == "2"

    async def test_outbox_relay_publishes_stream_and_pubsub(self) -> None:
        stream_entries: list[tuple[str, dict[str, str]]] = []
        pubsub_entries: list[tuple[str, str]] = []

        class _FakeRedis:
            async def xadd(self, stream: str, fields: dict[str, str], **kwargs: Any) -> str:
                del kwargs
                stream_entries.append((stream, fields))
                return "1-0"

            async def publish(self, channel: str, message: str) -> int:
                pubsub_entries.append((channel, message))
                return 1

        ev = SimpleNamespace(
            id=uuid4(),
            event_type="character.action_executed",
            aggregate_type="character",
            aggregate_id="char-1",
            payload={"action_id": "eat"},
            created_at=datetime.now(UTC),
        )
        executed_updates = 0

        class _FakeSession:
            async def execute(self, stmt: Any) -> Any:
                nonlocal executed_updates
                if hasattr(stmt, "is_select") and stmt.is_select:
                    return SimpleNamespace(scalars=lambda: [ev])
                executed_updates += 1
                return SimpleNamespace(rowcount=1)

        @asynccontextmanager
        async def _factory() -> Any:
            yield _FakeSession()

        relay = OutboxRelay(_factory, cast(Redis, _FakeRedis()))
        count = await relay.publish_batch()
        assert count == 1
        assert executed_updates == 1
        assert stream_entries[0][0] == OUTBOX_STREAM
        assert pubsub_entries[0][0] == f"{OUTBOX_PUBSUB_PREFIX}character.action_executed"


class TestPromptsPrefixCacheContract:
    def test_decision_and_chat_prompts_have_static_system_prefix_and_satiety_label(self) -> None:
        prompts = PromptTemplates()
        assert prompts.has_system("decision")
        assert prompts.has_system("chat")
        assert "{satiety}" in prompts.get("decision")
        assert "{hunger}" not in prompts.get("decision")
        assert "{name}" in prompts.system_templates["decision"]
        assert "{memories}" not in prompts.system_templates["decision"]
        assert "{person_memory}" not in prompts.system_templates["chat"]


class TestPrePerceptionFastPathAndCrossProcessBus:
    async def test_skip_busy_bypasses_heavy_perception_and_llm(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import src.core.character.tick as tick_module
        from src.core.character.tick import CharacterTickEngine
        from src.llm import LLMClient

        now = datetime(2026, 7, 1, 10, 0, tzinfo=WORLD_TIMEZONE)
        end = compute_action_end_time(now, 120)
        engine = CharacterTickEngine(
            redis=cast(Redis, _NoopRedis()),
            registry=_populated_registry(),
            llm=cast(LLMClient, None),
            prompts=PromptTemplates(),
        )

        enrich_calls = 0
        decide_calls = 0

        async def fake_light(cid: UUID) -> dict[str, Any]:
            del cid
            return {
                "character": SimpleNamespace(name="小艾", traits={"schedule": "normal"}),
                "state": {
                    "location": "cafe",
                    "stamina": 70,
                    "satiety": 70,
                    "money": 200,
                    "phone_battery": 80,
                    "social_energy": 60,
                    "current_action": {"action_id": "work_parttime_cafe", "virtual_end_time": end.isoformat()},
                },
                "world": {"world_time": (now + timedelta(minutes=15)).isoformat(), "weather": "sunny"},
                "memories": [],
                "plans": [],
                "nearby_characters": [],
            }

        async def fake_enrich(cid: UUID, base: dict[str, Any]) -> dict[str, Any]:
            nonlocal enrich_calls
            enrich_calls += 1
            return base

        async def fake_decide(*args: Any, **kwargs: Any) -> Any:
            nonlocal decide_calls
            decide_calls += 1
            raise AssertionError("skip_busy should never invoke LLM decision")

        monkeypatch.setattr(tick_module, "start_tick_trace", lambda cid: "trace")
        monkeypatch.setattr(tick_module, "end_tick_trace", lambda **kwargs: None)
        monkeypatch.setattr(engine, "_perceive_light", fake_light)
        monkeypatch.setattr(engine, "_enrich_perception", fake_enrich)
        monkeypatch.setattr(engine, "_decide", fake_decide)

        await engine._execute_tick(
            uuid4(),
            lock_lost=asyncio.Event(),
            lock_key="char:tick:lock:test",
            lock_token="tok",
        )

        assert enrich_calls == 0
        assert decide_calls == 0

    async def test_domain_event_subscriber_delivers_remote_share_and_skips_self(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import json

        import src.messaging.event_subscriber as sub_module
        from src.messaging.event_subscriber import CHANNEL_SHARE_CREATED, DomainEventSubscriber
        from src.runtime import RUNTIME_INSTANCE_ID

        ws_sent: list[tuple[str, str, dict[str, Any]]] = []
        qq_sent: list[tuple[int, str]] = []

        class _FakeWS:
            async def send_to_user(self, user_id: str, character_id: str, message: dict[str, Any]) -> bool:
                ws_sent.append((user_id, character_id, message))
                return True

        class _FakeOneBot:
            async def push_share(self, user_id: int, group_id: int | None, message: str) -> bool:
                del group_id
                qq_sent.append((user_id, message))
                return True

        monkeypatch.setattr(sub_module, "get_ws_manager", lambda: _FakeWS())
        monkeypatch.setattr(sub_module, "get_onebot_adapter", lambda: _FakeOneBot())

        subscriber = DomainEventSubscriber(cast(Redis, _NoopRedis()), handle_shares=True)

        # 本进程发出的事件忽略，避免单进程重复投递
        same_origin = json.dumps(
            {
                "payload": {
                    "origin": RUNTIME_INSTANCE_ID,
                    "character_id": "cid-1",
                    "character_name": "小艾",
                    "content": "hello",
                    "user_ids": ["u1"],
                    "qq_numbers": ["12345"],
                }
            }
        )
        assert await subscriber.handle_message(CHANNEL_SHARE_CREATED, same_origin) is False
        assert ws_sent == [] and qq_sent == []

        # 远程 Worker 发出的事件正常扇出至本地 WS 与 QQ
        remote_event = json.dumps(
            {
                "payload": {
                    "origin": "remote-worker-1",
                    "character_id": "cid-1",
                    "character_name": "小艾",
                    "content": "刚看到彩虹！",
                    "user_ids": ["u1"],
                    "qq_numbers": ["12345"],
                    "sent_at": "2026-07-01T10:00:00+08:00",
                }
            }
        )
        assert await subscriber.handle_message(CHANNEL_SHARE_CREATED, remote_event) is True
        assert len(ws_sent) == 1 and ws_sent[0][0] == "u1"
        assert qq_sent == [(12345, "刚看到彩虹！")]

    async def test_api_only_health_is_ok_without_local_world_engine(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import src.api.system as system_module
        from src.config import settings

        class _HealthRedis:
            async def ping(self) -> bool:
                return True

            async def hgetall(self, key: str) -> dict[str, str]:
                assert key == "world:state"
                return {"tick_id": "42", "world_time": "2026-07-01T15:00:00", "weather": "sunny"}

        monkeypatch.setattr(settings, "run_background_workers", False, raising=False)
        monkeypatch.setattr(system_module, "get_redis", lambda: _HealthRedis())
        monkeypatch.setattr(system_module, "get_world_engine", lambda: None)
        monkeypatch.setattr(system_module, "get_llm", lambda: object())
        monkeypatch.setattr(system_module, "get_registry", lambda: object())
        monkeypatch.setattr(system_module, "get_character_engine", lambda: object())
        monkeypatch.setattr(system_module, "get_embedding_worker", lambda: None)
        monkeypatch.setattr(system_module, "get_partition_scheduler", lambda: None)
        monkeypatch.setattr(system_module, "get_onebot_adapter", lambda: None)

        res = await system_module.health()
        assert res.status == "ok"
        assert res.world_tick == 42
        assert res.current_world_time is not None
        assert res.current_world_time["weather"] == "sunny"

    async def test_llm_mock_mode_works_without_api_calls(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from src.config import settings
        from src.llm.client import LLMClient

        monkeypatch.setattr(settings, "llm_mock_enabled", True, raising=False)
        monkeypatch.setattr(settings, "embedding_dim", 16, raising=False)
        client = LLMClient()

        vec = await client.embed("小镇咖啡馆")
        assert len(vec) == 16
        reply, usage = await client.chat_with_usage("你好")
        assert "response" in reply and usage.total_tokens == 0
        decision = await client.structured_output(
            "decide",
            {
                "type": "object",
                "properties": {"action": {"type": "string"}, "reason": {"type": "string"}},
                "required": ["action", "reason"],
            },
        )
        assert decision["action"] == "wait"
        await client.close()


class TestAuditClosureRegressions:
    def test_current_is_workday_handles_json_quoted_world_time(self) -> None:
        from src.core.character.tick import CharacterTickEngine

        # 2026-07-04 为周六（非工作日），2026-07-06 为周一（工作日）
        assert CharacterTickEngine._current_is_workday({"world": {"world_time": '"2026-07-04T10:00:00+08:00"'}}) is False
        assert CharacterTickEngine._current_is_workday({"world": {"world_time": '"2026-07-06T10:00:00+08:00"'}}) is True

    async def test_api_key_manager_shared_redis_validation_and_revocation(self) -> None:
        from src.auth.api_keys import APIKeyManager

        class _FakeHashRedis:
            def __init__(self) -> None:
                self.hashes: dict[str, dict[str, str]] = {}

            async def hset(self, key: str, field: str, value: str) -> int:
                self.hashes.setdefault(key, {})[field] = value
                return 1

            async def hget(self, key: str, field: str) -> str | None:
                return self.hashes.get(key, {}).get(field)

            async def hdel(self, key: str, field: str) -> int:
                return 1 if self.hashes.get(key, {}).pop(field, None) is not None else 0

        shared_redis = _FakeHashRedis()
        replica_a = APIKeyManager()
        replica_b = APIKeyManager()

        raw_key = await replica_a.generate_key_async("ops-bot", role="operator", redis=shared_redis)
        # 明文密钥不得出现在 Redis 键名或字段名中
        stored_fields = list(shared_redis.hashes["auth:api_keys"].keys())
        assert raw_key not in stored_fields

        # 另一副本可通过 Redis 共享哈希校验通过
        verified = await replica_b.validate_key_async(raw_key, redis=shared_redis)
        assert verified is not None
        assert verified["user_id"] == "ops-bot"
        assert verified["role"] == "operator"

        # 任一副本撤销后全部失效
        assert await replica_b.revoke_key_async(raw_key, redis=shared_redis) is True
        assert await replica_b.validate_key_async(raw_key, redis=shared_redis) is None

    async def test_admin_command_subscriber_executes_remote_world_tick(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import json

        import src.messaging.event_subscriber as sub_module
        from src.messaging.event_subscriber import CHANNEL_ADMIN_COMMAND, DomainEventSubscriber

        tick_calls = 0

        class _FakeLeaderWorld:
            is_leader = True
            tick_id = 7

            async def _is_still_leader(self) -> bool:
                return True

            async def execute_tick(self) -> None:
                nonlocal tick_calls
                tick_calls += 1
                self.tick_id += 1

        monkeypatch.setattr(sub_module, "get_world_engine", lambda: _FakeLeaderWorld())
        sub = DomainEventSubscriber(cast(Redis, _NoopRedis()), handle_shares=False, handle_admin_commands=True)

        ok = await sub.handle_message(
            CHANNEL_ADMIN_COMMAND,
            json.dumps({"command": "world.tick", "origin": "remote-api-pod"}),
        )
        assert ok is True
        assert tick_calls == 1

    async def test_shop_price_reflects_world_resource_market_multiplier(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import json

        import src.tools.shop as shop_module

        class _MarketRedis:
            def __init__(self, price: float) -> None:
                self._price = price

            async def hgetall(self, key: str) -> dict[str, str]:
                del key
                return {"food": json.dumps({"inventory": 10, "price": self._price, "base_price": 10})}

        monkeypatch.setattr(shop_module, "get_redis", lambda: _MarketRedis(10.0))
        normal = await shop_module.get_item_details("bread")
        monkeypatch.setattr(shop_module, "get_redis", lambda: _MarketRedis(20.0))
        scarce = await shop_module.get_item_details("bread")

        assert normal["success"] is True and scarce["success"] is True
        assert scarce["item"]["current_price"] > normal["item"]["current_price"]

    async def test_give_gift_returns_recipient_inventory_delta(self) -> None:
        from src.tools.social import give_gift

        res = await give_gift(
            character_id="01964000-0000-7000-8000-000000000001",
            target_id="01964000-0000-7000-8000-000000000002",
            item_id="flower",
            current_relation_strength=50,
            current_inventory={"flower": 1},
        )
        assert res["success"] is True
        assert res["inventory_delta"] == {"flower": -1}
        assert res["recipient_inventory_delta"] == {"flower": 1}
        assert res["item_name"] == "花束"
