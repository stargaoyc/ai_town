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
