"""记忆系统、双时态事实账本、睡时整合与 LLM 网关审计回归测试。"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest
from fastapi import HTTPException
from redis.asyncio import Redis

import src.memory.sleep_consolidation as sleep_module
from src.config import settings
from src.core.clock import WORLD_TIMEZONE
from src.llm import LLMClient, PromptTemplates
from src.llm.client import _parse_model_prices
from src.memory.person_memory_service import PersonMemoryService
from src.memory.sleep_consolidation import SleepConsolidationService
from src.modules.schedule.system import ScheduleSystem
from tests.regressions.helpers import CHAR_ID, async_val


class TestSleepConsolidationRegressions:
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
                return [SimpleNamespace(id=CHAR_ID, name="早睡君", traits={"schedule": "early_bird"})]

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
        await svc.consolidate_sleeping_characters(
            world_now=datetime(2026, 7, 1, 23, 0, tzinfo=WORLD_TIMEZONE),
            schedule_system=ScheduleSystem(),
            window_seconds=4320.0,
        )

        assert len(recorded_calls) == 1
        assert recorded_calls[0]["newest_first"] is True
        assert 4315.0 <= recorded_calls[0]["span_seconds"] <= 4325.0

    async def test_sleep_consolidation_newest_first_selects_latest_in_chronological_order(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured_prompts: list[str] = []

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

        monkeypatch.setattr(sleep_module, "MemoryRepository", _FakeMemRepo)
        monkeypatch.setattr(sleep_module, "EpisodeService", _FakeEpSvc)

        svc = SleepConsolidationService(session_factory=_factory, redis=None, llm=_SpyLLM(), prompts=None)
        res = await svc.consolidate_character(
            CHAR_ID,
            "小艾",
            world_now=datetime(2026, 12, 22, 23, 30, tzinfo=WORLD_TIMEZONE),
        )
        assert res["consolidated"] is True
        prompt = captured_prompts[0]
        assert "事件-19" in prompt
        assert "事件-5" in prompt
        assert "事件-0" not in prompt
        assert prompt.index("事件-5") < prompt.index("事件-19")


class TestPersonMemoryAndFactsRegressions:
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

        ctx_empty = await svc.get_relevant_context(CHAR_ID, "u1", query_hint="你好呀")
        assert ctx_empty == "（初次与该用户交流）"
        assert embed_calls == []

        stored_rows = [("用户喜欢乌龙茶", None, "user_claimed")]
        ctx_novec = await svc.get_relevant_context(CHAR_ID, "u1", query_hint="今天想喝乌龙茶")
        assert "乌龙茶" in ctx_novec
        assert embed_calls == []

        stored_rows = [("用户喜欢乌龙茶", [0.1, 0.2], "user_claimed")]
        ctx_vec = await svc.get_relevant_context(CHAR_ID, "u1", query_hint="乌龙茶")
        assert "乌龙茶" in ctx_vec
        assert embed_calls == ["乌龙茶"]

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

    async def test_gossip_exhausted_check_skips_cross_partition_refetch(self) -> None:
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
        source = MemoryEpisode(character_id=CHAR_ID, content="重大事件", importance=8, timestamp=datetime.now(UTC))
        exhausted = await svc._source_listeners_exhausted(source, datetime.now(UTC))
        assert exhausted is False
        assert sess.scalar_calls == 1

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
            CHAR_ID, subject="咖啡店", predicate="营业状态", content="咖啡店今天推出限定抹茶蛋糕"
        )
        assert f1 is not None
        f2 = await svc.upsert_fact(CHAR_ID, subject="咖啡店", predicate="营业状态", content="咖啡店今天装修临时停业")
        assert f2 is not None and f2.id != f1.id
        assert len(superseded_calls) == 1
        assert f1.invalidated_at is not None and f1.superseded_by == f2.id

        lines = await svc.build_graph_context(CHAR_ID, focus_names=["咖啡店"], limit=4)
        assert any("装修临时停业" in ln for ln in lines)
        assert all("抹茶蛋糕" not in ln for ln in lines)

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
                if "character_facts.predicate =" in sql:
                    compiled = stmt.compile()
                    params = compiled.params
                    subj = next((v for k, v in params.items() if "subject" in k), None)
                    pred = next((v for k, v in params.items() if "predicate" in k), None)
                    matched = [r for r in active if r.subject == subj and r.predicate == pred]
                    return SimpleNamespace(scalars=lambda: list(reversed(matched)), all=lambda: [])
                return SimpleNamespace(scalars=lambda: list(reversed(active)), all=lambda: [])

        svc = CharacterFactService(cast(Any, _FakeFactSession()))
        observed = await svc.upsert_fact(
            CHAR_ID,
            subject="咖啡店",
            predicate="营业状态",
            content="咖啡店今天照常营业",
            trust_level=TrustLevel.AGENT_OBSERVED.value,
            source_character_id=source_char_id,
        )
        assert observed is not None
        rumor_res = await svc.upsert_fact(
            CHAR_ID,
            subject="咖啡店",
            predicate="营业状态",
            content="听说咖啡店倒闭了",
            trust_level=TrustLevel.GOSSIP_HEARSAY.value,
        )
        assert rumor_res is observed
        assert observed.invalidated_at is None

        await svc.upsert_fact(
            CHAR_ID,
            subject="小艾·2026-12-22",
            predicate=PROCEDURAL_HABIT_PREDICATE,
            content="雨天傍晚咖啡店靠窗位置安静适合看书",
        )
        lines = await svc.build_graph_context(CHAR_ID, limit=6)
        assert any("[习得习惯]" in ln and "雨天傍晚" in ln for ln in lines)
        assert any("（来源：林汐）" in ln for ln in lines)

    async def test_person_memory_debounce_merges_rapid_turns(self) -> None:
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
            character_id=CHAR_ID,
            character_name="小艾",
            user_id="resident",
            platform="web",
            user_message="我最近迷上乌龙茶",
            character_reply="听起来很不错",
            debounce_seconds=0.05,
        )
        t2 = schedule_debounced_person_memory_update(
            service=svc,
            character_id=CHAR_ID,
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

        with pytest.raises(HTTPException) as exc_403:
            await mem_api.list_character_commitments(
                str(CHAR_ID),
                {"user_id": "resident", "role": "viewer"},
                user_id="someone_else",
                limit=20,
            )
        assert exc_403.value.status_code == 403

        res = await mem_api.list_character_commitments(
            str(CHAR_ID),
            {"user_id": "resident", "role": "viewer"},
            user_id=None,
            limit=20,
        )
        assert res["total"] == 1
        assert res["data"][0]["title"] == "去书店找旧诗集"

    async def test_person_memory_correct_entry_supersedes_old_and_enforces_ownership(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import src.api.memory as mem_api
        from src.memory.admission import TrustLevel

        old_id = UUID("01964000-0000-7000-8000-000000000911")
        new_id = UUID("01964000-0000-7000-8000-000000000912")
        added_entries: list[Any] = []
        updated_sql: list[str] = []
        active_sessions = 0
        embed_outside_db = False

        class _SpyLLM:
            async def embed(self, text: str) -> list[float]:
                nonlocal embed_outside_db
                del text
                embed_outside_db = active_sessions == 0
                return [0.2, 0.8]

        @asynccontextmanager
        async def _factory() -> Any:
            nonlocal active_sessions
            active_sessions += 1
            try:

                class _S:
                    def add(self, obj: Any) -> None:
                        obj.id = new_id
                        added_entries.append(obj)

                    async def flush(self) -> None:
                        pass

                    async def commit(self) -> None:
                        pass

                    async def execute(self, stmt: Any) -> Any:
                        sql = str(stmt)
                        if sql.upper().startswith("UPDATE"):
                            updated_sql.append(sql)
                            return SimpleNamespace(rowcount=1)
                        return SimpleNamespace(
                            scalar_one_or_none=lambda: SimpleNamespace(id=old_id, platform="web", content="旧错误记忆")
                        )

                yield _S()
            finally:
                active_sessions -= 1

        svc = PersonMemoryService(session_factory=_factory, llm_client=_SpyLLM())
        corrected = await svc.correct_entry(CHAR_ID, "resident", old_id, "我其实更喜欢热焙茶")
        assert corrected is not None
        assert embed_outside_db is True
        assert corrected["id"] == str(new_id)
        assert corrected["trust_level"] == TrustLevel.USER_CONFIRMED.value
        assert corrected["superseded_entry_id"] == str(old_id)
        assert added_entries[0].content == "我其实更喜欢热焙茶"
        assert len(updated_sql) == 1 and "superseded_by" in updated_sql[0]

        # API 层严格校验归属权：普通用户不得纠正他人记忆
        monkeypatch.setattr(mem_api, "_get_person_memory_service", lambda: svc)
        with pytest.raises(HTTPException) as exc_403:
            await mem_api.correct_person_memory_entry(
                str(CHAR_ID),
                str(old_id),
                {"user_id": "resident", "role": "viewer"},
                mem_api.CorrectMemoryEntryRequest(content="纠正为焙茶"),
                user_id="other_user",
            )
        assert exc_403.value.status_code == 403


class TestMemoryRetrievalWorkerAndLLMRegressions:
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
                yield SimpleNamespace(add=lambda _x: None, flush=lambda: async_val(None))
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
            character_id=CHAR_ID,
            prompts=SimpleNamespace(render=lambda *_a, **_k: "prompt"),
            redis=None,
        )
        assert saved is not None
        assert (
            events.index("db_close") < events.index("llm_reflect") < events.index("llm_embed") < events.index("ref_add")
        )

    def test_memory_retention_conditions_protect_hot_accessed_episodes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from src.db.repositories.memory_repo import MemoryRepository

        monkeypatch.setattr(settings, "memory_hot_access_threshold", 5, raising=False)
        now = datetime(2026, 12, 22, 10, 0, tzinfo=UTC)
        low_cond, mid_cond = MemoryRepository.retention_tier_conditions(now, now)
        assert "access_count" in str(low_cond)
        assert "access_count" in str(mid_cond)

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
                yield SimpleNamespace(commit=lambda: async_val(None))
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
                        character_id=CHAR_ID,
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

    async def test_claim_unmaterialized_batches_lease_into_single_update(self) -> None:
        from src.db.repositories.memory_repo import MemoryRepository

        executed_sql: list[str] = []
        fake_eps = [SimpleNamespace(id=UUID(int=100 + i), character_id=CHAR_ID) for i in range(5)]

        class _FakeSession:
            async def execute(self, stmt: Any) -> Any:
                executed_sql.append(str(stmt))
                return SimpleNamespace(scalars=lambda: fake_eps)

            async def flush(self) -> None:
                pass

        repo = MemoryRepository(cast(Any, _FakeSession()))
        claimed = await repo.claim_unmaterialized(limit=20, lease_seconds=90)
        assert len(claimed) == 5
        assert len(executed_sql) == 2
        assert executed_sql[1].upper().startswith("UPDATE")

    async def test_search_hybrid_global_rejects_false_allow_flag(self) -> None:
        from src.db.repositories.memory_repo import MemoryRepository

        repo = MemoryRepository(cast(Any, object()))
        with pytest.raises(ValueError, match="allow_cross_character"):
            await repo.search_hybrid_global([0.1, 0.2], top_k=5, allow_cross_character=False)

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

    async def test_llm_embed_uses_cross_replica_redis_cache(self, monkeypatch: pytest.MonkeyPatch) -> None:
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
            got = await client_b.embed("樱花小镇午后")
            assert len(got) == settings.embedding_dim
            assert got[0] == pytest.approx(0.25)
        finally:
            await client_a.close()
            await client_b.close()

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

    async def test_retrieval_service_short_ttl_cache_roundtrip_and_disable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from src.memory.retrieval_service import RetrievalService, invalidate_retrieval_cache

        invalidate_retrieval_cache()
        ep_id = UUID("01964000-0000-7000-8000-000000000988")
        ts = datetime(2026, 12, 24, 10, 30, tzinfo=UTC)
        db_calls = 0
        stored_ttls: list[int | None] = []
        kv: dict[str, str] = {}

        class _CacheRedis:
            async def get(self, key: str) -> str | None:
                return kv.get(key)

            async def set(self, key: str, value: str, ex: int | None = None) -> bool:
                kv[key] = value
                stored_ttls.append(ex)
                return True

        class _SpyRepo:
            async def search_hybrid(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
                nonlocal db_calls
                del args, kwargs
                db_calls += 1
                return [
                    {
                        "id": ep_id,
                        "content": "和林汐在海岸看日落",
                        "importance": 8,
                        "timestamp": ts,
                        "source_type": "action",
                        "is_reflected": False,
                        "sim_score": 0.92,
                        "final_score": 0.88,
                    }
                ]

        monkeypatch.setattr(settings, "memory_retrieval_cache_ttl_seconds", 20, raising=False)
        svc = RetrievalService(cast(Any, None), cast(Any, _SpyRepo()), redis=_CacheRedis())

        # 首次查询走 PG 并写入 20s 短 TTL 缓存
        first = await svc.search_with_vec(CHAR_ID, [0.1, 0.9], top_k=5, query_text="海岸日落")
        assert db_calls == 1
        assert stored_ttls == [20]
        assert first[0]["id"] == ep_id

        # 第二次同查询命中 L1 本地缓存，零 PG 访问且完整还原 UUID 与 datetime 类型
        second = await svc.search_with_vec(CHAR_ID, [0.1, 0.9], top_k=5, query_text="海岸日落")
        assert db_calls == 1
        assert second[0]["id"] == ep_id
        assert isinstance(second[0]["id"], UUID)
        assert second[0]["timestamp"] == ts
        assert isinstance(second[0]["timestamp"], datetime)

        # 清空 L1 模拟另一副本查询：仍命中 L2 Redis 缓存并完整还原类型，零 PG 访问
        assert invalidate_retrieval_cache(CHAR_ID) >= 1
        third = await svc.search_with_vec(CHAR_ID, [0.1, 0.9], top_k=5, query_text="海岸日落")
        assert db_calls == 1
        assert third[0]["id"] == ep_id
        assert isinstance(third[0]["id"], UUID)
        assert third[0]["timestamp"] == ts
        assert isinstance(third[0]["timestamp"], datetime)

        # TTL 设为 0 时跳过缓存直查 PG
        monkeypatch.setattr(settings, "memory_retrieval_cache_ttl_seconds", 0, raising=False)
        await svc.search_with_vec(CHAR_ID, [0.1, 0.9], top_k=5, query_text="海岸日落")
        assert db_calls == 2
        invalidate_retrieval_cache()

    async def test_procedural_habits_capped_at_max_active(self) -> None:
        from datetime import timedelta

        from src.db.models import CharacterFact
        from src.memory.fact_ledger_service import (
            MAX_ACTIVE_PROCEDURAL_HABITS,
            PROCEDURAL_HABIT_PREDICATE,
            CharacterFactService,
        )

        stored: list[CharacterFact] = []
        pruned_updates = 0

        class _HabitSession:
            def add(self, obj: Any) -> None:
                if getattr(obj, "id", None) is None:
                    obj.id = UUID(int=len(stored) + 1)
                stored.append(obj)

            async def flush(self) -> None:
                pass

            async def execute(self, stmt: Any) -> Any:
                nonlocal pruned_updates
                sql = str(stmt)
                if sql.upper().startswith("UPDATE"):
                    pruned_updates += 1
                    compiled = stmt.compile()
                    overflow_ids: set[Any] = set()
                    for val in compiled.params.values():
                        if isinstance(val, list | tuple | set):
                            overflow_ids.update(val)
                    for row in stored:
                        if row.id in overflow_ids:
                            row.invalidated_at = datetime.now(UTC)
                    return SimpleNamespace(rowcount=len(overflow_ids))
                active = [r for r in stored if r.invalidated_at is None and r.predicate == PROCEDURAL_HABIT_PREDICATE]
                active.sort(key=lambda r: r.valid_from, reverse=True)
                if "character_facts.subject =" in sql:
                    compiled = stmt.compile()
                    subj = next((v for k, v in compiled.params.items() if "subject" in k), None)
                    matched = [r for r in active if r.subject == subj]
                    return SimpleNamespace(scalars=lambda: matched)
                return SimpleNamespace(scalars=lambda: active)

        svc = CharacterFactService(cast(Any, _HabitSession()))
        base = datetime(2026, 12, 1, 23, 0, tzinfo=UTC)
        for day in range(MAX_ACTIVE_PROCEDURAL_HABITS + 2):
            await svc.upsert_fact(
                CHAR_ID,
                subject=f"小艾·2026-12-{day + 1:02d}",
                predicate=PROCEDURAL_HABIT_PREDICATE,
                content=f"习惯规律-{day}",
                valid_from=base + timedelta(days=day),
            )

        still_active = [r for r in stored if r.invalidated_at is None]
        assert len(still_active) == MAX_ACTIVE_PROCEDURAL_HABITS
        assert pruned_updates == 2
        assert {r.content for r in still_active} == {
            f"习惯规律-{i}" for i in range(2, MAX_ACTIVE_PROCEDURAL_HABITS + 2)
        }

    async def test_diary_batch_idempotency_sql_uses_explicit_world_timezone_and_night_shift(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from src.memory.diary_service import DiaryService

        captured_sqls: list[str] = []

        class _FakeCharRepo:
            def __init__(self, session: Any) -> None:
                del session

            async def get_active_characters(self) -> list[Any]:
                return [SimpleNamespace(id=CHAR_ID, name="小铃")]

        @asynccontextmanager
        async def _factory() -> Any:
            class _S:
                async def execute(self, stmt: Any, params: Any = None) -> Any:
                    del params
                    captured_sqls.append(str(stmt))
                    return SimpleNamespace(fetchone=lambda: (1,))

            yield _S()

        monkeypatch.setattr("src.db.repositories.CharacterRepository", _FakeCharRepo)
        svc = DiaryService(session_factory=_factory)
        now = datetime(2026, 12, 24, 1, 30, tzinfo=WORLD_TIMEZONE)
        await svc.generate_diaries_for_all_characters("day", world_now=now, window_start=now)
        await svc.generate_diaries_for_all_characters("week", world_now=now, window_start=now)

        assert len(captured_sqls) == 2
        assert "Asia/Shanghai" in captured_sqls[0] and "INTERVAL '6 hours'" in captured_sqls[0]
        assert "Asia/Shanghai" in captured_sqls[1] and "INTERVAL '6 hours'" not in captured_sqls[1]

    def test_three_signal_rrf_boosts_present_entity_memories(self) -> None:
        from src.db.repositories.memory_repo import MemoryRepository

        friend_id = UUID("01964000-0000-7000-8000-000000000999")
        other_id = UUID("01964000-0000-7000-8000-000000000998")
        candidates = [
            {"id": UUID(int=1), "content": "上午一个人在家整理书架", "related_characters": []},
            {"id": UUID(int=2), "content": "下午在公园独自散步听风", "related_characters": [other_id]},
            {"id": UUID(int=3), "content": "昨天在咖啡店偶然碰面聊了很久", "related_characters": [friend_id]},
        ]
        # 即使语义初始排名第 3，在场实体 friend_id 命中 + 词汇信号应将其拉升至首位
        fused = MemoryRepository.rerank_with_rrf(
            candidates,
            query_text="咖啡店聊了很久",
            top_k=3,
            entity_ids=[friend_id],
        )
        assert fused[0]["id"] == UUID(int=3)

        # 纯实体信号（无 query_text）同样能将关联该在场邻里的记忆提升排名
        entity_only = MemoryRepository.rerank_with_rrf(
            [
                {"id": UUID(int=10), "content": "常规事件A", "related_characters": []},
                {"id": UUID(int=11), "content": "与林汐一起看海", "related_characters": [friend_id]},
            ],
            query_text=None,
            top_k=2,
            entity_ids=[friend_id],
        )
        assert entity_only[0]["id"] == UUID(int=11)

    async def test_build_graph_context_reserves_slots_for_semantic_facts_against_habits(self) -> None:
        from src.db.models import CharacterFact
        from src.memory.fact_ledger_service import PROCEDURAL_HABIT_PREDICATE, CharacterFactService

        base = datetime(2026, 12, 20, 23, 0, tzinfo=UTC)
        rows = [
            CharacterFact(
                id=UUID(int=1),
                character_id=CHAR_ID,
                subject="小艾·2026-12-24",
                predicate=PROCEDURAL_HABIT_PREDICATE,
                content="习惯-最新1",
                valid_from=base,
            ),
            CharacterFact(
                id=UUID(int=2),
                character_id=CHAR_ID,
                subject="小艾·2026-12-23",
                predicate=PROCEDURAL_HABIT_PREDICATE,
                content="习惯-最新2",
                valid_from=base,
            ),
            CharacterFact(
                id=UUID(int=3),
                character_id=CHAR_ID,
                subject="小艾·2026-12-22",
                predicate=PROCEDURAL_HABIT_PREDICATE,
                content="习惯-最新3",
                valid_from=base,
            ),
            CharacterFact(
                id=UUID(int=4),
                character_id=CHAR_ID,
                subject="咖啡店",
                predicate="营业状态",
                content="咖啡店今日推出限定抹茶巴斯克",
                valid_from=base,
            ),
        ]

        class _MixedSession:
            async def execute(self, stmt: Any) -> Any:
                sql = str(stmt)
                if "FROM characters" in sql or "FROM relations" in sql:
                    return SimpleNamespace(all=lambda: [])
                return SimpleNamespace(scalars=lambda: rows)

        svc = CharacterFactService(cast(Any, _MixedSession()))
        lines = await svc.build_graph_context(CHAR_ID, limit=4)
        # limit=4 -> slot_budget=2，习惯最多占 1 槽，必须为语义事实留出至少 1 槽
        assert any("限定抹茶巴斯克" in ln for ln in lines)
        assert sum(1 for ln in lines if "[习得习惯]" in ln) == 1

    async def test_person_memory_invalidate_derived_summaries_clears_stale_profile_and_conv(self) -> None:
        mem_row = SimpleNamespace(
            content="用户很喜欢喝冰美式咖啡。用户周末常去图书馆看建筑画册。",
            summary="喜欢冰美式和建筑画册",
        )
        conv_row = SimpleNamespace(context={"summary": "聊过用户最爱喝冰美式咖啡。也约好周末去公园。"})
        committed = False

        class _DerivedSession:
            async def execute(self, stmt: Any) -> Any:
                sql = str(stmt)
                if "person_memories" in sql:
                    return SimpleNamespace(scalar_one_or_none=lambda: mem_row)
                return SimpleNamespace(scalars=lambda: [conv_row])

            async def commit(self) -> None:
                nonlocal committed
                committed = True

        @asynccontextmanager
        async def _factory() -> Any:
            yield _DerivedSession()

        svc = PersonMemoryService(session_factory=_factory)
        # 1. 带 stale_text 精确剥离命中旧句，保留无关稳定记忆
        res_surgical = await svc.invalidate_derived_summaries(CHAR_ID, "resident", stale_text="用户喜欢喝冰美式咖啡")
        assert committed is True
        assert res_surgical == {"profiles_updated": 1, "conversations_cleared": 1}
        assert "冰美式" not in mem_row.content
        assert "图书馆" in mem_row.content
        assert conv_row.context is not None
        assert "冰美式" not in conv_row.context["summary"]
        assert "公园" in conv_row.context["summary"]

        # 2. 不带 stale_text（用户遗忘任意条目兜底）彻底清空衍生摘要防止旧事实泄漏
        res_full = await svc.invalidate_derived_summaries(CHAR_ID, "resident")
        assert res_full == {"profiles_updated": 1, "conversations_cleared": 1}
        assert mem_row.content == ""
        assert conv_row.context is None

    async def test_invalidate_derived_summaries_clears_stale_profile_and_conversation_context(self) -> None:
        mem_row = SimpleNamespace(
            content="用户很喜欢在雨天喝手冲咖啡。用户养了一只三花猫。",
            summary="雨天喜欢喝手冲咖啡",
        )
        conv_row = SimpleNamespace(
            context={"summary": "上次聊到用户喜欢喝手冲咖啡。还约定周末去书店。"},
        )
        committed = False

        class _CleanupSession:
            async def execute(self, stmt: Any) -> Any:
                sql = str(stmt)
                if "FROM person_memories" in sql:
                    return SimpleNamespace(scalar_one_or_none=lambda: mem_row)
                return SimpleNamespace(scalars=lambda: [conv_row])

            async def commit(self) -> None:
                nonlocal committed
                committed = True

        @asynccontextmanager
        async def _factory() -> Any:
            yield _CleanupSession()

        svc = PersonMemoryService(session_factory=_factory)
        stats = await svc.invalidate_derived_summaries(
            CHAR_ID,
            "resident",
            stale_text="用户喜欢喝手冲咖啡",
        )
        assert committed is True
        assert stats == {"profiles_updated": 1, "conversations_cleared": 1}
        assert "手冲咖啡" not in mem_row.content
        assert "三花猫" in mem_row.content
        assert mem_row.summary is None
        assert conv_row.context is not None
        assert "手冲咖啡" not in conv_row.context["summary"]
        assert "书店" in conv_row.context["summary"]

    async def test_gmemory_co_present_graph_hop_rerank_and_dyadic_fact_priority(self) -> None:
        from datetime import timedelta

        from src.db.models import CharacterFact
        from src.db.repositories.memory_repo import MemoryRepository
        from src.memory.fact_ledger_service import CharacterFactService
        from src.memory.retrieval_service import retrieval_cache_key

        friend_a = UUID("01964000-0000-7000-8000-000000000a01")
        friend_b = UUID("01964000-0000-7000-8000-000000000a02")
        stranger = UUID("01964000-0000-7000-8000-000000000a03")

        # 1. G-Memory 轻图跳边 RRF：同场老友的共同经历（含多人共同群聚）高于高语义分独处记忆
        candidates = [
            {"id": "solo-1", "content": "上午独自整理了书架", "importance": 5, "related_characters": []},
            {"id": "solo-2", "content": "在窗边看云发呆", "importance": 5, "related_characters": []},
            {"id": "other-1", "content": "和陌生人擦肩而过", "importance": 5, "related_characters": [stranger]},
            {
                "id": "dyadic-1",
                "content": "上次和林汐在海岸看日落",
                "importance": 7,
                "related_characters": [friend_a],
            },
            {
                "id": "triadic-1",
                "content": "和林汐、阿澄一起在咖啡店拼手冲",
                "importance": 8,
                "related_characters": [friend_a, friend_b],
            },
        ]
        ranked = MemoryRepository.rerank_with_rrf(
            candidates,
            query_text="今天在小镇的经历",
            top_k=3,
            co_present_character_ids=[friend_a, friend_b],
        )
        assert ranked[0]["id"] == "triadic-1"
        assert "dyadic-1" in [r["id"] for r in ranked[:3]]

        # 2. 缓存键区分不同同场角色集合，防止“独处缓存”污染“老友重逢”召回
        key_solo = retrieval_cache_key(CHAR_ID, [0.1, 0.2], 5, query_text="咖啡店")
        key_with_friend = retrieval_cache_key(
            CHAR_ID, [0.1, 0.2], 5, query_text="咖啡店", co_present_character_ids=[friend_a]
        )
        assert key_solo != key_with_friend

        # 3. search_hybrid 执行 GIN 1-hop 补充召回，把纯向量初筛漏掉的老友共同经历并入 RRF 候选池
        fetch_sqls: list[str] = []

        class _FakeDbApiConn:
            async def execute(self, sql: str) -> None:
                del sql

            async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
                del args
                fetch_sqls.append(sql)
                if "related_characters &&" in sql:
                    return [
                        {
                            "id": UUID("01964000-0000-7000-8000-000000000f02"),
                            "content": "半个月前和林汐在神社约定一起看烟花",
                            "importance": 9,
                            "timestamp": datetime(2026, 12, 10, tzinfo=UTC),
                            "source_type": "action",
                            "is_reflected": True,
                            "related_characters": [friend_a],
                            "sim_score": 0.45,
                            "final_score": 0.65,
                        }
                    ]
                return [
                    {
                        "id": UUID("01964000-0000-7000-8000-000000000f01"),
                        "content": "刚才路过商业街",
                        "importance": 4,
                        "timestamp": datetime(2026, 12, 26, tzinfo=UTC),
                        "source_type": "action",
                        "is_reflected": False,
                        "related_characters": [],
                        "sim_score": 0.72,
                        "final_score": 0.70,
                    }
                ]

        class _FakeHybridSession:
            async def connection(self) -> Any:
                async def _raw() -> Any:
                    return SimpleNamespace(driver_connection=_FakeDbApiConn())

                return SimpleNamespace(get_raw_connection=_raw)

            async def execute(self, stmt: Any) -> Any:
                del stmt
                return SimpleNamespace(rowcount=1)

        repo = MemoryRepository(cast(Any, _FakeHybridSession()))
        hybrid_rows = await repo.search_hybrid(
            CHAR_ID,
            [0.1, 0.2],
            top_k=2,
            query_text="今天天气真好",
            co_present_character_ids=[friend_a],
        )
        assert any("related_characters &&" in sql for sql in fetch_sqls)
        assert any("神社约定一起看烟花" in r["content"] for r in hybrid_rows)

        # 4. CharacterFactService.build_graph_context 优先召回并置顶 source_character_id 命中同场好友的双人事实
        now_dt = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)
        global_fact = CharacterFact(
            id=UUID(int=10),
            character_id=CHAR_ID,
            subject="天气",
            predicate="观测",
            content="明天可能降温",
            valid_from=now_dt,
        )
        dyadic_fact = CharacterFact(
            id=UUID(int=11),
            character_id=CHAR_ID,
            subject="咖啡店",
            predicate="共同约定",
            content="约好周五傍晚一起试新款手冲豆",
            source_character_id=friend_a,
            valid_from=now_dt - timedelta(days=1),
        )

        class _FactSession:
            async def execute(self, stmt: Any) -> Any:
                sql = str(stmt)
                if "FROM characters" in sql:
                    return SimpleNamespace(all=lambda: [(friend_a, "林汐")])
                if "FROM relations" in sql:
                    return SimpleNamespace(all=lambda: [])
                if "source_character_id" in sql:
                    return SimpleNamespace(scalars=lambda: [dyadic_fact])
                return SimpleNamespace(scalars=lambda: [global_fact, dyadic_fact])

        fact_lines = await CharacterFactService(cast(Any, _FactSession())).build_graph_context(
            CHAR_ID,
            focus_names=["林汐"],
            focus_ids=[friend_a],
            limit=4,
        )
        assert len(fact_lines) >= 1
        assert "手冲豆" in fact_lines[0]
        assert "来源：林汐" in fact_lines[0]

    async def test_pre_storage_reasoning_edu_extraction_and_threshold_gating(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from src.memory.pre_storage_reasoning import (
            decompose_and_store_high_importance_event,
            parse_edu_units,
        )
        from src.observability.metrics import PRE_STORAGE_EDU_TOTAL

        friend_id = UUID("01964000-0000-7000-8000-000000000b01")
        llm_calls: list[tuple[str, str]] = []
        upserts: list[dict[str, Any]] = []
        active_sessions = 0
        llm_outside_db = False

        class _UtilityLLM:
            async def structured_output(self, prompt: str, schema: dict[str, Any], model: str = "chat") -> Any:
                nonlocal llm_outside_db
                del schema
                llm_outside_db = active_sessions == 0
                llm_calls.append((model, prompt))
                return {
                    "units": [
                        {
                            "who": "林汐",
                            "where": "咖啡店",
                            "predicate": "共同约定",
                            "what": "一起抢到最后一份抹茶巴斯克并约定周末再去",
                            "emotion_shift": "开心满足",
                        },
                        {
                            "who": "咖啡店",
                            "where": "咖啡店",
                            "predicate": "限定活动",
                            "what": "限定抹茶巴斯克今日售罄",
                            "emotion_shift": "",
                        },
                    ]
                }

        class _EduFactSvc:
            def __init__(self, session: Any) -> None:
                del session

            async def upsert_fact(self, character_id: UUID, **kwargs: Any) -> Any:
                upserts.append({"character_id": character_id, **kwargs})
                return SimpleNamespace(id=UUID(int=99))

        @asynccontextmanager
        async def _factory() -> Any:
            nonlocal active_sessions
            active_sessions += 1
            try:
                yield object()
            finally:
                active_sessions -= 1

        import src.memory.pre_storage_reasoning as edu_mod

        monkeypatch.setattr(edu_mod, "CharacterFactService", _EduFactSvc)
        monkeypatch.setattr(settings, "pre_storage_reasoning_enabled", True, raising=False)
        monkeypatch.setattr(settings, "pre_storage_min_importance", 7, raising=False)

        # 1. 低重要度事件（importance=5 < 7）零 LLM 调用直接跳过
        skipped_count = await decompose_and_store_high_importance_event(
            session_factory=_factory,
            llm=_UtilityLLM(),
            character_id=CHAR_ID,
            character_name="小艾",
            content="在公园随便坐了一会儿",
            importance=5,
        )
        assert skipped_count == 0
        assert llm_calls == []

        # 2. 高重要度事件（importance=8 >= 7）在事务外调 utility 模型拆解并绑定同场角色 source_character_id
        before_extracted = PRE_STORAGE_EDU_TOTAL.labels(status="extracted")._value.get()
        stored_count = await decompose_and_store_high_importance_event(
            session_factory=_factory,
            llm=_UtilityLLM(),
            character_id=CHAR_ID,
            character_name="小艾",
            content="和林汐在咖啡店抢到了最后一份限定抹茶巴斯克，约定周末再一起来。",
            importance=8,
            location="cafe",
            mood="excited",
            nearby_characters=[{"id": str(friend_id), "name": "林汐"}],
        )
        assert stored_count == 2
        assert llm_outside_db is True
        assert llm_calls[0][0] == "utility"
        assert upserts[0]["subject"] == "林汐"
        assert upserts[0]["source_character_id"] == friend_id
        assert "开心满足" in upserts[0]["content"]
        assert upserts[1]["subject"] == "咖啡店"
        assert upserts[1]["source_character_id"] is None
        assert PRE_STORAGE_EDU_TOTAL.labels(status="extracted")._value.get() == before_extracted + 1

        # 3. parse_edu_units 容错解析 Markdown JSON 围栏
        fenced = '```json\n{"units": [{"who": "阿澄", "what": "送了一张手绘明信片"}]}\n```'
        parsed = parse_edu_units(fenced)
        assert len(parsed) == 1 and parsed[0].subject == "阿澄"

    async def test_person_memory_prompt_implicit_conflicts_and_update_triggers_derived_cleanup(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from src.llm.prompts import PromptTemplates

        # 1. person_memory.yaml 含饮食/作息/居住地隐式冲突示例且 .format 渲染无花括号转义错误
        prompts = PromptTemplates()
        rendered = prompts.render(
            "person_memory",
            character_name="小艾",
            existing_content="用户住在杭州，喜欢吃牛排",
            existing_entries="1. 用户很喜欢吃牛排和烤肉\n2. 用户住在杭州西湖边",
            user_message="我调去上海工作了，最近也开始严格吃素",
            character_reply="上海新生活加油呀，我记住了！",
        )
        assert "隐式冲突判定示例" in rendered
        assert "严格吃素" in rendered and "早起晨跑" in rendered and "成都" in rendered
        assert '"invalidate_ids": [1]' in rendered and '"invalidate_ids": [2]' in rendered

        # 2. update_memory 在 LLM 返回隐式冲突 invalidate_ids 时自动连带清理衍生摘要
        old_entry_id = UUID("01964000-0000-7000-8000-000000000c01")
        derived_cleanups: list[str | None] = []

        class _ConflictSession:
            async def execute(self, stmt: Any) -> Any:
                sql = str(stmt)
                if "person_memory_entries" in sql:
                    return SimpleNamespace(all=lambda: [(old_entry_id, "用户很喜欢吃牛排和烤肉")])
                return SimpleNamespace(scalars=lambda: SimpleNamespace(first=lambda: None))

        @asynccontextmanager
        async def _factory() -> Any:
            yield _ConflictSession()

        class _ImplicitConflictLLM:
            async def chat(self, prompt: str, model: str = "utility") -> str:
                del prompt, model
                return json.dumps(
                    {
                        "facts": ["用户最近开始严格吃素"],
                        "invalidate_ids": [1],
                        "preferences": {"饮食": "素食"},
                        "commitments": [],
                    },
                    ensure_ascii=False,
                )

        svc = PersonMemoryService(session_factory=_factory, llm_client=_ImplicitConflictLLM(), prompts=prompts)

        async def _fake_append(*args: Any, **kwargs: Any) -> list[UUID]:
            del args
            assert kwargs.get("invalidate_ids") == [old_entry_id]
            return [UUID("01964000-0000-7000-8000-000000000c02")]

        async def _fake_upsert(*args: Any, **kwargs: Any) -> None:
            del args, kwargs

        async def _spy_invalidate_derived(cid: UUID, uid: str, *, stale_text: str | None = None) -> dict[str, int]:
            assert cid == CHAR_ID and uid == "resident"
            derived_cleanups.append(stale_text)
            return {"profiles_updated": 1, "conversations_cleared": 0}

        monkeypatch.setattr(svc, "_append_entries", _fake_append)
        monkeypatch.setattr(svc, "_upsert_memory", _fake_upsert)
        monkeypatch.setattr(svc, "invalidate_derived_summaries", _spy_invalidate_derived)

        res = await svc.update_memory(
            character_id=CHAR_ID,
            character_name="小艾",
            user_id="resident",
            platform="web",
            user_message="我最近开始严格吃素了",
            character_reply="好呀，我记住了！",
        )
        assert res == {"appended": 1, "invalidated": 1, "commitments": 0}
        assert derived_cleanups == ["用户很喜欢吃牛排和烤肉"]

    async def test_fact_ledger_savepoint_and_external_edu_prompt_and_concurrent_diary_batch(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from src.llm.prompts import REQUIRED_TEMPLATES, PromptTemplates
        from src.memory.diary_service import DiaryService
        from src.memory.fact_ledger_service import CharacterFactService
        from src.memory.pre_storage_reasoning import build_edu_prompt
        from src.messaging.event_subscriber import DomainEventSubscriber

        # 1. pre_storage_edu.yaml 纳入 REQUIRED_TEMPLATES 并经 PromptTemplates 渲染
        assert "pre_storage_edu" in REQUIRED_TEMPLATES
        prompts = PromptTemplates()
        edu_prompt = build_edu_prompt(
            character_name="林汐",
            content="在樱花广场捡到一本手账",
            location="plaza",
            mood="surprised",
            nearby_names=["阿澄"],
            prompts=prompts,
        )
        assert "林汐" in edu_prompt and "樱花广场捡到一本手账" in edu_prompt and "阿澄" in edu_prompt

        # 2. build_graph_context 来源角色名查询使用 savepoint 隔离，异常不毒化外层事务
        src_char_id = UUID("01964000-0000-7000-8000-000000000f01")
        nested_entered = 0

        class _SavepointFactSession:
            @asynccontextmanager
            async def begin_nested(self) -> Any:
                nonlocal nested_entered
                nested_entered += 1
                yield self

            async def execute(self, stmt: Any) -> Any:
                sql = str(stmt)
                if "characters" in sql:
                    raise RuntimeError("transient_character_name_lookup_error")
                return SimpleNamespace(all=lambda: [])

        fact_svc = CharacterFactService(cast(Any, _SavepointFactSession()))
        fake_fact = SimpleNamespace(
            id=UUID("01964000-0000-7000-8000-000000000f02"),
            subject="阿澄",
            predicate="共同经历",
            content="一起喝了抹茶拿铁",
            trust_level="agent_observed",
            source_character_id=src_char_id,
        )

        async def _fake_list_active(*_a: Any, **_kw: Any) -> list[Any]:
            return [fake_fact]

        monkeypatch.setattr(fact_svc, "list_active_facts", _fake_list_active)
        graph_lines = await fact_svc.build_graph_context(CHAR_ID, focus_ids=[src_char_id])
        assert nested_entered == 1
        assert any("一起喝了抹茶拿铁" in ln for ln in graph_lines)

        # 3. DiaryService.generate_diaries_for_all_characters 有界并发执行并正确汇总结果
        c1 = SimpleNamespace(id=UUID(int=901), name="居民A")
        c2 = SimpleNamespace(id=UUID(int=902), name="居民B")
        c3 = SimpleNamespace(id=UUID(int=903), name="居民C")

        class _FakeCharRepo:
            def __init__(self, _s: Any) -> None:
                pass

            async def get_active_characters(self) -> list[Any]:
                return [c1, c2, c3]

        class _EmptyDiarySession:
            async def execute(self, *_a: Any, **_kw: Any) -> Any:
                return SimpleNamespace(scalars=lambda: [c3.id], fetchone=lambda: None)

        @asynccontextmanager
        async def _diary_factory() -> Any:
            yield _EmptyDiarySession()

        monkeypatch.setattr("src.db.repositories.CharacterRepository", _FakeCharRepo)
        c1_entered = asyncio.Event()
        c2_entered = asyncio.Event()
        overlapped = False

        class _ConcurrentDiaryService(DiaryService):
            async def generate_diary(
                self,
                character_id: UUID,
                character_name: str,
                period: str = "day",
                *,
                world_now: datetime | None = None,
                window_start: datetime | None = None,
            ) -> dict[str, Any] | None:
                nonlocal overlapped
                del character_name, period, world_now, window_start
                if character_id == c1.id:
                    c1_entered.set()
                    await asyncio.wait_for(c2_entered.wait(), timeout=0.5)
                    overlapped = True
                elif character_id == c2.id:
                    c2_entered.set()
                    await asyncio.wait_for(c1_entered.wait(), timeout=0.5)
                return {"title": "ok", "character_id": str(character_id), "period": "day"}

        batch_summary = await _ConcurrentDiaryService(_diary_factory).generate_diaries_for_all_characters(
            "day",
            world_now=datetime(2026, 12, 30, 23, 0, tzinfo=UTC),
            window_start=datetime(2026, 12, 29, 23, 0, tzinfo=UTC),
        )
        assert overlapped is True
        assert (batch_summary["success"], batch_summary["skipped"], batch_summary["failed"]) == (2, 1, 0)

        # 4. DomainEventSubscriber._deliver_remote_share 单个收件人推送异常不阻断其余收件人
        delivered_users: list[str] = []

        class _FlakyWS:
            async def send_to_user(self, *, user_id: str, character_id: str, message: dict[str, Any]) -> None:
                del character_id, message
                if user_id == "u_fail":
                    raise RuntimeError("ws_broken_pipe")
                delivered_users.append(user_id)

        monkeypatch.setattr("src.messaging.event_subscriber.get_ws_manager", lambda: _FlakyWS())
        monkeypatch.setattr("src.messaging.event_subscriber.get_onebot_adapter", lambda: None)
        sub = DomainEventSubscriber(cast(Any, SimpleNamespace()), handle_shares=True, handle_admin_commands=False)
        await sub._deliver_remote_share(
            {
                "character_id": str(CHAR_ID),
                "character_name": "林汐",
                "content": "今天咖啡店新上了抹茶卷！",
                "sent_at": "2026-12-30T10:00:00Z",
                "user_ids": ["u_fail", "u_ok"],
                "qq_numbers": [],
            }
        )
        assert delivered_users == ["u_ok"]

    async def test_api_key_rollback_relation_pg_fallback_reflection_redis_resilience_and_concurrent_daily_plans(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import src.api.admin as admin_mod
        import src.api.admin_characters as admin_chars_mod
        import src.api.town_helpers as town_helpers_mod
        from src.auth.api_keys import APIKeyManager
        from src.memory.daily_plan_service import DailyPlanService
        from src.memory.reflection_service import ReflectionService
        from src.modules.relation.graph import RelationGraph

        # 1. APIKeyManager.generate_key_async 在 Redis 写盘失败时回滚本地内存，不留幽灵 Key
        class _BrokenKeyRedis:
            async def hset(self, *_a: Any, **_kw: Any) -> int:
                raise ConnectionError("redis_write_failed")

        mgr = APIKeyManager()
        with pytest.raises(ConnectionError, match="redis_write_failed"):
            await mgr.generate_key_async("u_ghost", role="admin", redis=_BrokenKeyRedis())
        assert mgr._keys == {} and mgr._redis_backed == set()

        # 2. RelationGraph.get_relation 在 Redis 读/回填双双异常时仍平稳回源 PG
        target_id = UUID("01964000-0000-7000-8000-000000000d01")

        class _DeadRelRedis:
            async def hgetall(self, _k: str) -> dict[str, str]:
                raise ConnectionError("redis_read_down")

            async def hset(self, *_a: Any, **_kw: Any) -> int:
                raise ConnectionError("redis_write_down")

            async def expire(self, *_a: Any, **_kw: Any) -> int:
                raise ConnectionError("redis_write_down")

        graph = RelationGraph(cast(Any, SimpleNamespace()), cast(Redis, _DeadRelRedis()))

        class _StubRelRepo:
            async def get_relation(self, cid: UUID, tid: UUID) -> Any:
                return SimpleNamespace(
                    character_id=cid,
                    target_id=tid,
                    relationship_type="friend",
                    strength=65,
                    last_interaction_at=None,
                    notes="一起喝过拿铁",
                )

        graph.repo = cast(Any, _StubRelRepo())
        snap = await graph.get_relation(CHAR_ID, target_id)
        assert snap is not None and snap.relationship_type == "friend" and snap.strength == 65

        # 3. ReflectionService.check_and_reflect_if_major 在 Redis 冷却写回异常时不破坏已提交的反思结果
        class _FlakyCooldownRedis:
            async def get(self, _k: str) -> None:
                return None

            async def set(self, *_a: Any, **_kw: Any) -> None:
                raise ConnectionError("redis_cooldown_set_down")

        refl_svc = ReflectionService(
            cast(Any, None),
            cast(Any, None),
            cast(Any, None),
            redis=_FlakyCooldownRedis(),
        )
        monkeypatch.setattr(refl_svc, "_do_reflection", lambda _cid: async_val(SimpleNamespace(id=UUID(int=1))))
        assert await refl_svc.check_and_reflect_if_major(CHAR_ID, importance=9) is True

        # 4. DailyPlanService.generate_for_all_characters 并发请求多角色 LLM
        p_c1 = SimpleNamespace(id=UUID(int=951), name="林汐", traits={"personality": ["温柔"]}, backstory="店员")
        p_c2 = SimpleNamespace(id=UUID(int=952), name="阿澄", traits={"personality": ["开朗"]}, backstory="学生")

        class _PlanCharRepo:
            def __init__(self, _s: Any) -> None:
                pass

            async def get_active_characters(self) -> list[Any]:
                return [p_c1, p_c2]

        created_titles: list[str] = []

        class _FakePlanRepo:
            def __init__(self, _s: Any) -> None:
                pass

            async def get_character_ids_with_daily_plan_on(self, _day: Any) -> set[UUID]:
                return set()

            async def create_plan(self, _cid: UUID, **kw: Any) -> None:
                created_titles.append(str(kw["title"]))

        @asynccontextmanager
        async def _plan_factory() -> Any:
            yield SimpleNamespace()

        monkeypatch.setattr("src.memory.daily_plan_service.CharacterRepository", _PlanCharRepo)
        monkeypatch.setattr("src.memory.daily_plan_service.PlanRepository", _FakePlanRepo)

        e1 = asyncio.Event()
        e2 = asyncio.Event()
        plans_overlapped = False

        class _ConcurrentPlanService(DailyPlanService):
            async def _request_daily_plans(self, *, char_id: Any, **_kw: Any) -> list[dict[str, Any]]:
                nonlocal plans_overlapped
                if char_id == p_c1.id:
                    e1.set()
                    await asyncio.wait_for(e2.wait(), timeout=0.5)
                    plans_overlapped = True
                elif char_id == p_c2.id:
                    e2.set()
                    await asyncio.wait_for(e1.wait(), timeout=0.5)
                return [{"title": f"计划-{char_id.int}", "description": None, "reason": "晨间规划"}]

        plan_svc = _ConcurrentPlanService(_plan_factory, cast(Any, None), cast(Any, None))
        total_plans = await plan_svc.generate_for_all_characters(datetime(2026, 12, 30, 7, 30, tzinfo=UTC))
        assert plans_overlapped is True and total_plans == 2 and len(created_titles) == 2

        # 5. 管理端删除角色后主动失效小镇公共视图微缓存
        town_helpers_mod._town_view_cache[("town_map", 1)] = (9999999999.0, {"stale": True})

        class _DelCharRepo:
            def __init__(self, _s: Any) -> None:
                pass

            async def delete_character(self, _cid: UUID, _r: Any) -> bool:
                return True

        @asynccontextmanager
        async def _del_sess() -> Any:
            yield SimpleNamespace()

        monkeypatch.setattr(admin_mod, "get_redis", lambda: None)
        monkeypatch.setattr(admin_mod.db, "session", _del_sess)
        monkeypatch.setattr(admin_mod, "CharacterRepository", _DelCharRepo)
        del_res = await admin_chars_mod.delete_character(CHAR_ID, {"user_id": "admin", "role": "admin"})
        assert del_res["success"] is True
        assert town_helpers_mod._town_view_cache == {}
