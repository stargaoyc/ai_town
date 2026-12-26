"""RFC-0004 单元测试：睡时认知整合（SleepConsolidationService）与 2D 地图时间轴回放。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest

from src.api.town import build_replay_frames, get_town_replay
from src.config import settings
from src.core.clock import WORLD_TIMEZONE
from src.llm.prompts import PromptTemplates
from src.memory.sleep_consolidation import SleepConsolidationService
from src.modules.schedule.system import ScheduleSystem


class _FakeSlotRedis:
    def __init__(self) -> None:
        self.kv: dict[str, str] = {}

    async def exists(self, key: str) -> int:
        return 1 if key in self.kv else 0

    async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
        del ex
        if nx and key in self.kv:
            return False
        self.kv[key] = value
        return True

    async def delete(self, *keys: str) -> int:
        removed = 0
        for key in keys:
            if key in self.kv:
                del self.kv[key]
                removed += 1
        return removed


class TestSleepConsolidation:
    async def test_insufficient_episodes_does_not_lock_daily_slot(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import src.memory.sleep_consolidation as sleep_mod

        class _FakeMemRepo:
            def __init__(self, session: Any) -> None:
                del session

            async def get_by_character_and_time_range(self, *args: Any, **kwargs: Any) -> list[Any]:
                del args, kwargs
                return [SimpleNamespace(content="上午喝了咖啡", related_characters=[])]

        @asynccontextmanager
        async def _factory() -> Any:
            yield object()

        monkeypatch.setattr(sleep_mod, "MemoryRepository", _FakeMemRepo)
        redis = _FakeSlotRedis()
        svc = SleepConsolidationService(
            session_factory=_factory,
            redis=redis,
            llm=SimpleNamespace(chat=None),
            prompts=PromptTemplates(),
        )
        res = await svc.consolidate_character(
            uuid4(),
            "小艾",
            world_now=datetime(2026, 7, 1, 23, 30, tzinfo=WORLD_TIMEZONE),
        )
        assert res == {"consolidated": False, "reason": "insufficient_episodes"}
        assert redis.kv == {}

    async def test_llm_failure_releases_daily_slot_for_retry(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import src.memory.sleep_consolidation as sleep_mod

        char_id = uuid4()

        class _FakeMemRepo:
            def __init__(self, session: Any) -> None:
                del session

            async def get_by_character_and_time_range(self, *args: Any, **kwargs: Any) -> list[Any]:
                del args, kwargs
                return [
                    SimpleNamespace(content="上午在咖啡店值班", related_characters=[]),
                    SimpleNamespace(content="下午去书店买了一本小说", related_characters=[]),
                    SimpleNamespace(content="傍晚在公园散步看晚霞", related_characters=[]),
                ]

        class _FailingLLM:
            async def chat(self, prompt: str, model: str = "utility") -> str:
                del prompt, model
                raise RuntimeError("upstream timeout")

        @asynccontextmanager
        async def _factory() -> Any:
            yield object()

        monkeypatch.setattr(sleep_mod, "MemoryRepository", _FakeMemRepo)
        redis = _FakeSlotRedis()
        svc = SleepConsolidationService(
            session_factory=_factory,
            redis=redis,
            llm=_FailingLLM(),
            prompts=PromptTemplates(),
        )
        res = await svc.consolidate_character(
            char_id,
            "小艾",
            world_now=datetime(2026, 7, 1, 23, 40, tzinfo=WORLD_TIMEZONE),
        )
        assert res == {"consolidated": False, "reason": "llm_failed"}
        # 失败后必须释放幂等槽，不允许锁死当晚后续重试
        assert redis.kv == {}

    async def test_consolidate_persists_digest_updates_partner_note_and_is_idempotent(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import src.memory.sleep_consolidation as sleep_mod

        char_id = uuid4()
        partner_id = uuid4()
        created_episodes: list[dict[str, Any]] = []
        relation_updates: list[dict[str, Any]] = []
        llm_calls: list[tuple[str, str]] = []

        class _FakeMemRepo:
            def __init__(self, session: Any) -> None:
                del session

            async def get_by_character_and_time_range(self, *args: Any, **kwargs: Any) -> list[Any]:
                del args, kwargs
                return [
                    SimpleNamespace(content="上午和林汐一起研究手冲配方", related_characters=[partner_id]),
                    SimpleNamespace(content="下午和林汐聊起最喜欢的书", related_characters=[partner_id]),
                    SimpleNamespace(content="晚上整理了明天的咖啡豆库存", related_characters=[]),
                ]

        class _FakeCharRepo:
            def __init__(self, session: Any) -> None:
                del session

            async def get_by_id(self, cid: UUID) -> Any:
                return SimpleNamespace(id=partner_id, name="林汐") if cid == partner_id else None

            async def get_active_characters(self) -> list[Any]:
                return [
                    SimpleNamespace(id=char_id, name="小艾", traits={"schedule": "early_bird"}),
                    SimpleNamespace(id=partner_id, name="林汐", traits={"schedule": "night_owl"}),
                ]

        class _FakeEpisodeService:
            def __init__(self, llm: Any, repo: Any, prompts: Any = None) -> None:
                del llm, repo, prompts

            async def create_episode(self, **kwargs: Any) -> Any:
                created_episodes.append(kwargs)
                return SimpleNamespace(id=uuid4())

        class _FakeRelationGraph:
            def __init__(self, session: Any, redis: Any) -> None:
                del session, redis

            async def update_on_interaction(self, *args: Any, **kwargs: Any) -> None:
                relation_updates.append({"args": args, "kwargs": kwargs})

        class _StubLLM:
            async def chat(self, prompt: str, model: str = "utility") -> str:
                llm_calls.append((model, prompt))
                return (
                    '{"digest": "今天和林汐聊得很投机，也把手冲笔记理顺了。", '
                    '"partner_note": "很有品味又细心的咖啡同好"}'
                )

        @asynccontextmanager
        async def _factory() -> Any:
            yield object()

        monkeypatch.setattr(sleep_mod, "MemoryRepository", _FakeMemRepo)
        monkeypatch.setattr(sleep_mod, "CharacterRepository", _FakeCharRepo)
        monkeypatch.setattr(sleep_mod, "EpisodeService", _FakeEpisodeService)
        monkeypatch.setattr(sleep_mod, "RelationGraph", _FakeRelationGraph)
        monkeypatch.setattr(settings, "sleep_consolidation_enabled", True)

        redis = _FakeSlotRedis()
        svc = SleepConsolidationService(
            session_factory=_factory,
            redis=redis,
            llm=_StubLLM(),
            prompts=PromptTemplates(),
        )
        # 22:30 仅 early_bird (22-6) 处于睡眠期，night_owl (2-10) 保持清醒被跳过
        world_now = datetime(2026, 7, 1, 22, 30, tzinfo=WORLD_TIMEZONE)
        summary = await svc.consolidate_sleeping_characters(world_now=world_now, schedule_system=ScheduleSystem())
        assert summary == {"checked": 1, "consolidated": 1, "skipped": 0}
        assert llm_calls[0][0] == "utility"
        assert "林汐" in llm_calls[0][1]
        assert len(created_episodes) == 1
        assert "[睡前整理 2026-07-01]" in created_episodes[0]["content"]
        assert relation_updates[0]["kwargs"]["notes_ab"] == "很有品味又细心的咖啡同好"
        assert relation_updates[0]["kwargs"]["delta_ab"] == 0

        # 同一虚拟日二次触发必须幂等跳过（含跨过午夜 00:00 的同一睡眠夜）
        second = await svc.consolidate_character(char_id, "小艾", world_now=world_now)
        assert second == {"consolidated": False, "reason": "already_consolidated"}
        after_midnight = datetime(2026, 7, 2, 1, 15, tzinfo=WORLD_TIMEZONE)
        third = await svc.consolidate_character(char_id, "小艾", world_now=after_midnight)
        assert third == {"consolidated": False, "reason": "already_consolidated"}


class TestTownReplay:
    def test_build_replay_frames_forward_fills_and_overlays_weather_and_events(self) -> None:
        c1, c2 = uuid4(), uuid4()
        base = datetime(2026, 7, 1, 10, 0, tzinfo=UTC)
        chars = [
            SimpleNamespace(id=c1, name="阿澄", occupation="画师"),
            SimpleNamespace(id=c2, name="小艾", occupation="咖啡店员"),
        ]
        history = [
            SimpleNamespace(
                character_id=c1,
                recorded_at=base + timedelta(minutes=2),
                location="home",
                mood="calm",
                stamina=85,
                satiety=70,
                action_id="sleep",
            ),
            SimpleNamespace(
                character_id=c2,
                recorded_at=base + timedelta(minutes=5),
                location="cafe",
                mood="happy",
                stamina=90,
                satiety=80,
                action_id="work_parttime_cafe",
            ),
            # 第二个 15 分钟桶仅 c1 移动至 cafe，c2 需通过前向填充保留在 cafe
            SimpleNamespace(
                character_id=c1,
                recorded_at=base + timedelta(minutes=18),
                location="cafe",
                mood="excited",
                stamina=80,
                satiety=65,
                action_id="move",
            ),
        ]
        events = [
            SimpleNamespace(
                created_at=base + timedelta(minutes=16),
                event_type="weather",
                payload={"weather": "rainy"},
            ),
            SimpleNamespace(
                created_at=base + timedelta(minutes=17),
                event_type="event",
                payload=[{"name": "夏日祭"}],
            ),
        ]

        frames = build_replay_frames(
            characters=chars,
            history_rows=history,
            world_events=events,
            bucket_minutes=15,
            max_frames=10,
            fallback_weather="sunny",
        )
        assert len(frames) == 2
        assert frames[0]["weather"] == "sunny"
        assert {c["id"]: c["location"] for c in frames[0]["characters"]} == {str(c1): "home", str(c2): "cafe"}

        assert frames[1]["weather"] == "rainy"
        assert frames[1]["events"] == ["节日：夏日祭"]
        assert {c["id"]: c["location"] for c in frames[1]["characters"]} == {str(c1): "cafe", str(c2): "cafe"}

    async def test_get_town_replay_clamps_query_bounds(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import src.api.town as town_mod

        class _EmptyResult:
            def scalars(self) -> list[Any]:
                return []

        class _EmptySession:
            async def execute(self, stmt: Any) -> _EmptyResult:
                del stmt
                return _EmptyResult()

        @asynccontextmanager
        async def _fake_session() -> Any:
            yield _EmptySession()

        from src.db.session import db

        monkeypatch.setattr(town_mod, "get_redis", lambda: None)
        monkeypatch.setattr(db, "session", _fake_session)

        res = await get_town_replay(hours=9999, bucket_minutes=1, max_frames=9999)
        assert res["hours"] == 168
        assert res["bucket_minutes"] == 5
        assert res["total_frames"] == 0
        assert res["frames"] == []
