"""RFC-0006 单元测试：模块化拆解兼容性、冷启动世界羁绊、慢变量人格成长、置信度治理与回忆纪念册导出。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException

import src.adapters.onebot as onebot_mod
import src.adapters.onebot_protocol as onebot_proto
import src.core.character.tick as tick_mod
from src.actions.base import Action, ActionCategory, DecisionResult
from src.api.memory import confirm_person_memory_entry, export_character_keepsake, render_keepsake_markdown
from src.core.character.decision_builder import (
    build_decision_schema,
    format_decision_sections,
    format_personality_with_growth,
)
from src.core.character.memory_pipeline import (
    build_memory_content,
    compute_action_importance,
    should_persist_memory,
)
from src.db.models import Character, CharacterDiary, CharacterStateHistory, MemoryEpisode, Relation
from src.memory.admission import TrustLevel, classify_user_fact_trust
from src.memory.person_memory_service import PersonMemoryService
from src.memory.reflection_service import ReflectionService
from src.paths import find_project_root


class TestModularDecompositionCompatibility:
    def test_tick_and_onebot_reexport_all_extracted_symbols(self) -> None:
        # 确认拆分后既有模块路径符号引用 100% 一致
        assert tick_mod._resolve_action_id is not None
        assert tick_mod._clamp_dynamic_duration(9999) == 480
        assert tick_mod._schema_example(build_decision_schema()).startswith("{")

        assert onebot_mod._parse_action_response is onebot_proto._parse_action_response
        assert onebot_mod.sanitize_outbound_qq_text is onebot_proto.sanitize_outbound_qq_text
        assert onebot_mod._split_message is onebot_proto._split_message
        assert onebot_mod._dispatch_chat_key is onebot_proto._dispatch_chat_key

    def test_decision_builder_and_memory_pipeline_outputs(self) -> None:
        traits = {"personality": ["温柔", "细心"], "evolved_traits": ["在咖啡店历练后更擅长倾听他人"]}
        merged = format_personality_with_growth(traits)
        assert "温柔、细心" in merged
        assert "更擅长倾听他人" in merged

        act = Action(id="eat", name="吃饭", category=ActionCategory.LIFE, duration_minutes=30, energy_cost=0)
        sections = format_decision_sections(
            character=SimpleNamespace(name="小艾", traits=traits),
            state={"location": "cafe"},
            world={"world_time": "2026-07-01T12:00:00+08:00"},
            context={"memories": [{"content": "上午泡了手冲"}], "plans": [], "nearby_characters": []},
            candidates=[act],
        )
        assert "eat: 吃饭" in sections["candidates"]
        assert "上午泡了手冲" in sections["memories"]

        decision = DecisionResult(action="eat", reason="午饭很开心", duration=30)
        text = build_memory_content("小艾", {"location": "cafe"}, decision)
        assert "小艾" in text and "午饭很开心" in text
        imp = compute_action_importance(decision)
        assert 4 <= imp <= 10
        assert should_persist_memory(decision, {"state": {"location": "cafe"}, "post_state": {"location": "cafe"}}, imp)


class TestSeedLoreAndSlowPersonalityGrowth:
    async def test_seed_initial_lore_loads_repo_yaml(self) -> None:
        import importlib.util

        script_path = find_project_root() / "packages" / "backend" / "scripts" / "seed_demo.py"
        spec = importlib.util.spec_from_file_location("seed_demo_module", script_path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        added: list[Any] = []

        class _FakeSession:
            def add(self, obj: Any) -> None:
                added.append(obj)

            async def flush(self) -> None:
                return None

        names = ["春树", "小春", "绫音", "浩", "薰", "和子", "富美子", "源太郎", "阳葵", "奏", "大辅", "勇"]
        by_name = {n: cast(Character, SimpleNamespace(id=uuid4(), name=n)) for n in names}
        lore_file = Path(find_project_root() / "configs" / "seed_lore.yaml")
        stats = await module.seed_initial_lore(_FakeSession(), by_name, lore_path=lore_file)

        assert stats["relations"] == 16
        assert stats["memories"] == 8
        assert stats["diaries"] == 4
        assert stats["history_snapshots"] == 18

        rels = [o for o in added if isinstance(o, Relation)]
        mems = [o for o in added if isinstance(o, MemoryEpisode)]
        diaries = [o for o in added if isinstance(o, CharacterDiary)]
        histories = [o for o in added if isinstance(o, CharacterStateHistory)]
        assert len(rels) == 16 and all(r.notes for r in rels)
        assert len(mems) == 8 and all(len(m.related_characters) == 1 for m in mems)
        assert len(diaries) == 4
        assert len(histories) == 18

    async def test_meta_reflection_appends_bounded_evolved_traits_without_mutating_core(self) -> None:
        char_id = uuid4()
        char_entity = SimpleNamespace(
            id=char_id,
            traits={
                "personality": ["内向", "细心"],
                "evolved_traits": ["习惯早起记录灵感", "喜欢给朋友泡茶"],
            },
        )

        class _FakeSession:
            async def get(self, model: Any, pk: UUID) -> Any:
                del model
                return char_entity if pk == char_id else None

            async def flush(self) -> None:
                return None

        class _FakeRefRepo:
            def __init__(self) -> None:
                self.session = _FakeSession()
                self.added: list[Any] = []

            async def count_recent(self, cid: UUID, *, since: datetime, tier: int | None) -> int:
                del cid, since
                return 0 if tier == 2 else 10

            async def get_recent_with_ids(self, cid: UUID, *, limit: int, max_tier: int) -> list[tuple[UUID, str]]:
                del cid, limit, max_tier
                return [(uuid4(), "r1"), (uuid4(), "r2"), (uuid4(), "r3")]

            async def add(self, obj: Any) -> Any:
                self.added.append(obj)
                return obj

        class _StubLLM:
            async def structured_output(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
                del prompt, schema
                return {
                    "metas": [
                        {
                            "meta_summary": "越来越乐于和街坊分享手艺",
                            "meta_detail": "多次在咖啡店获得正向反馈。",
                            "evolved_trait": "在咖啡店历练后更擅长倾听他人",
                        },
                        {
                            "meta_summary": "对海边散步产生稳定喜爱",
                            "meta_detail": "每周都会去海岸放松。",
                            "evolved_trait": "学会用散步化解低落情绪",
                        },
                    ]
                }

            async def embed(self, text: str) -> list[float]:
                del text
                return [0.1, 0.2]

        svc = ReflectionService(
            llm=cast(Any, _StubLLM()),
            mem_repo=cast(Any, object()),
            ref_repo=cast(Any, _FakeRefRepo()),
            prompts=SimpleNamespace(render=lambda *_a, **_kw: "prompt"),
        )
        saved = await svc._maybe_meta_reflect(char_id)
        assert saved is not None
        # 核心性格不可被覆写
        assert char_entity.traits["personality"] == ["内向", "细心"]
        # 成长印记保持最多 3 条有界 FIFO 窗口
        assert len(char_entity.traits["evolved_traits"]) == 3
        assert char_entity.traits["evolved_traits"][-1] == "学会用散步化解低落情绪"


class TestMemoryConfidenceAndKeepsakeExport:
    def test_classify_user_fact_trust_distinguishes_tentative_from_claimed(self) -> None:
        assert (
            classify_user_fact_trust("用户说以后再也不想学画画了", raw_user_message="气死了再也不画了")
            == TrustLevel.USER_TENTATIVE.value
        )
        assert (
            classify_user_fact_trust("用户每周六上午会去图书馆看书", raw_user_message="周末我一般去图书馆")
            == TrustLevel.USER_CLAIMED.value
        )

    async def test_confirm_entry_updates_trust_level_and_enforces_ownership(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import src.api.memory as memory_api

        char_id = uuid4()
        entry_id = uuid4()

        class _FakeResult:
            def __init__(self, val: Any) -> None:
                self._val = val

            def scalar_one_or_none(self) -> Any:
                return self._val

        class _FakeSession:
            async def execute(self, stmt: Any) -> _FakeResult:
                params = dict(stmt.compile().params)
                ok = "owner-1" in params.values()
                return _FakeResult(entry_id if ok else None)

            async def commit(self) -> None:
                return None

        @asynccontextmanager
        async def _factory() -> Any:
            yield _FakeSession()

        pm_svc = PersonMemoryService(session_factory=_factory)
        assert await pm_svc.confirm_entry(char_id, "other-user", entry_id) is False
        assert await pm_svc.confirm_entry(char_id, "owner-1", entry_id) is True

        monkeypatch.setattr(memory_api, "_get_person_memory_service", lambda: pm_svc)
        res = await confirm_person_memory_entry(
            character_id=str(char_id),
            entry_id=str(entry_id),
            user={"user_id": "owner-1", "role": "viewer"},
            user_id=None,
        )
        assert res == {"success": True, "entry_id": str(entry_id), "trust_level": "user_confirmed"}

        with pytest.raises(HTTPException) as exc_info:
            await confirm_person_memory_entry(
                character_id=str(char_id),
                entry_id=str(entry_id),
                user={"user_id": "viewer-other", "role": "viewer"},
                user_id="owner-1",
            )
        assert exc_info.value.status_code == 403

    async def test_export_character_keepsake_json_and_markdown(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import src.api.memory as memory_api

        char_id = uuid4()
        conv_id = uuid4()

        class _FakeCharRepo:
            def __init__(self, session: Any) -> None:
                del session

            async def get_by_id(self, cid: UUID) -> Any:
                if cid != char_id:
                    return None
                return SimpleNamespace(
                    id=char_id,
                    name="结衣奈",
                    occupation="高中生",
                    traits={"evolved_traits": ["更愿意主动向朋友道谢"]},
                )

        class _FakeConvRepo:
            def __init__(self, session: Any) -> None:
                del session

            async def list_by_character(self, cid: UUID, limit: int = 100) -> list[Any]:
                del cid, limit
                return [
                    SimpleNamespace(id=conv_id, user_id="penpal-1"),
                    SimpleNamespace(id=uuid4(), user_id="someone-else"),
                ]

        class _FakeMsgRepo:
            def __init__(self, session: Any) -> None:
                del session

            async def list_by_conversation(self, cid: UUID, limit: int, order_desc: bool) -> list[Any]:
                del limit, order_desc
                if cid != conv_id:
                    return []
                return [
                    SimpleNamespace(
                        id=uuid4(),
                        sender="user",
                        content="今天下雨了吗？",
                        created_at=datetime(2026, 7, 1, 9, 0, tzinfo=UTC),
                    ),
                    SimpleNamespace(
                        id=uuid4(),
                        sender="character",
                        content="嗯，窗外刚下起小雨呢。",
                        created_at=datetime(2026, 7, 1, 9, 1, tzinfo=UTC),
                    ),
                ]

        class _FakeSession:
            async def execute(self, stmt: Any) -> Any:
                del stmt
                return SimpleNamespace(
                    scalars=lambda: [
                        "收到了远方朋友 penpal-1 寄来的草莓蛋糕，心里觉得很温暖。",
                        "收到了远方朋友 penpal-10 寄来的向日葵花束，心里觉得很温暖。",
                    ]
                )

        class _FakePMService:
            async def get_memory(self, cid: UUID, uid: str) -> dict[str, Any]:
                del cid, uid
                return {"content": "温柔细腻的远方笔友，喜欢聊手冲咖啡。"}

            async def list_active_entries(self, cid: UUID, uid: str, limit: int = 100) -> list[dict[str, Any]]:
                del cid, uid, limit
                return [
                    {
                        "id": str(uuid4()),
                        "content": "喜欢浅烘耶加雪菲",
                        "platform": "web",
                        "trust_level": "user_confirmed",
                        "valid_from": "2026-07-01T08:00:00+00:00",
                        "created_at": "2026-07-01T08:00:00+00:00",
                    }
                ]

        @asynccontextmanager
        async def _fake_session() -> Any:
            yield _FakeSession()

        from src.db.session import db

        monkeypatch.setattr(memory_api, "CharacterRepository", _FakeCharRepo)
        monkeypatch.setattr(memory_api, "ConversationRepository", _FakeConvRepo)
        monkeypatch.setattr(memory_api, "MessageRepository", _FakeMsgRepo)
        monkeypatch.setattr(memory_api, "_get_person_memory_service", lambda: _FakePMService())
        monkeypatch.setattr(db, "session", _fake_session)

        json_res = await export_character_keepsake(
            character_id=str(char_id),
            user={"user_id": "penpal-1", "role": "viewer"},
            format="json",
            user_id=None,
            message_limit=20,
        )
        assert json_res["character_name"] == "结衣奈"
        assert json_res["evolved_traits"] == ["更愿意主动向朋友道谢"]
        assert len(json_res["recent_messages"]) == 2
        # penpal-10 不得因前缀子串匹配泄漏到 penpal-1 的纪念册中
        assert len(json_res["gifts"]) == 1
        assert "草莓蛋糕" in json_res["gifts"][0]
        assert "向日葵花束" not in json_res["markdown"]
        assert "草莓蛋糕" in json_res["markdown"]
        assert "喜欢浅烘耶加雪菲（已确认）" in json_res["markdown"]

        md_resp = await export_character_keepsake(
            character_id=str(char_id),
            user={"user_id": "penpal-1", "role": "viewer"},
            format="markdown",
            user_id=None,
            message_limit=20,
        )
        assert "attachment; filename=" in md_resp.headers["Content-Disposition"]
        assert "与「结衣奈」的小镇回忆纪念册" in md_resp.body.decode("utf-8")

        plain_md = render_keepsake_markdown(
            character_name="结衣奈",
            occupation="高中生",
            user_id="penpal-1",
            generated_at="2026-07-01T10:00:00+00:00",
            evolved_traits=[],
            profile_summary="",
            facts=[],
            gifts=[],
            recent_messages=[],
        )
        assert "# 与「结衣奈」的小镇回忆纪念册" in plain_md

    async def test_tentative_facts_skip_preference_overwrite_and_annotate_context(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        char_id = uuid4()
        upsert_prefs: list[Any] = []
        appended_calls: list[dict[str, Any]] = []

        class _StubLLM:
            async def chat(self, prompt: str, model: str = "utility") -> str:
                del prompt, model
                return (
                    '{"facts": ["用户说气死了以后再也不喝咖啡了"], '
                    '"invalidate_ids": [1], "preferences": {"饮品": "绝不喝咖啡"}}'
                )

            async def embed(self, text: str) -> list[float]:
                del text
                return [0.1, 0.2]

        class _FakeSession:
            async def execute(self, stmt: Any) -> Any:
                sql = str(stmt)
                if "person_memories" in sql:
                    return SimpleNamespace(scalars=lambda: SimpleNamespace(first=lambda: None))
                return SimpleNamespace(
                    all=lambda: [
                        ("用户说气死了以后再也不喝咖啡了", None, TrustLevel.USER_TENTATIVE.value),
                        ("用户喜欢周末去书店", None, TrustLevel.USER_CONFIRMED.value),
                    ]
                )

        @asynccontextmanager
        async def _factory() -> Any:
            yield _FakeSession()

        svc = PersonMemoryService(
            session_factory=_factory,
            llm_client=_StubLLM(),
            prompts=SimpleNamespace(render=lambda *_a, **_kw: "p"),
        )

        async def _fake_get_memory(_cid: UUID, _uid: str) -> dict[str, Any] | None:
            return {"content": "喜欢手冲咖啡"}

        async def _fake_append(
            cid: UUID,
            uid: str,
            platform: str,
            facts: list[str],
            *,
            invalidate_ids: list[UUID] | None = None,
            trust_levels: list[str] | None = None,
        ) -> list[UUID]:
            del cid, uid, platform
            appended_calls.append({"facts": facts, "invalidate_ids": invalidate_ids, "trust_levels": trust_levels})
            return [uuid4()]

        async def _fake_upsert(cid: UUID, uid: str, platform: str, preferences: dict[str, Any] | None = None) -> None:
            del cid, uid, platform
            upsert_prefs.append(preferences)

        monkeypatch.setattr(svc, "get_memory", _fake_get_memory)
        monkeypatch.setattr(svc, "_append_entries", _fake_append)
        monkeypatch.setattr(svc, "_upsert_memory", _fake_upsert)

        res = await svc.update_memory(
            character_id=char_id,
            character_name="薰",
            user_id="u1",
            platform="web",
            user_message="气死了再也不喝咖啡了",
            character_reply="先歇会儿吧",
        )
        assert res == {"appended": 1, "invalidated": 0, "commitments": 0}
        assert appended_calls[0]["invalidate_ids"] == []
        assert appended_calls[0]["trust_levels"] == [TrustLevel.USER_TENTATIVE.value]
        # 全为情绪化待确认事实时不覆写结构化 preferences
        assert upsert_prefs == [None]

        # 上下文组装对 user_tentative 附加「近期情绪推测，待确认」提示
        ctx_text = await svc.get_relevant_context(char_id, "u1", query_hint=None)
        assert "（近期情绪推测，待确认）" in ctx_text
        assert "用户喜欢周末去书店" in ctx_text

    async def test_compaction_query_excludes_tentative_entries(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import src.runtime as runtime_mod
        from src.scheduler.loops import run_person_memory_compaction

        compiled_sqls: list[str] = []

        class _FakeSession:
            async def execute(self, stmt: Any) -> Any:
                compiled_sqls.append(str(stmt.compile(compile_kwargs={"literal_binds": True})))
                return SimpleNamespace(all=lambda: [])

        @asynccontextmanager
        async def _factory() -> Any:
            yield _FakeSession()

        monkeypatch.setattr(runtime_mod, "get_llm", lambda: object())
        monkeypatch.setattr(runtime_mod, "get_prompts", lambda: object())

        pairs = await run_person_memory_compaction(session_factory=_factory)
        assert pairs == 0
        assert compiled_sqls and "user_tentative" in compiled_sqls[0]

    async def test_bidirectional_gift_defers_recipient_redis_until_post_commit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from redis.asyncio import Redis

        from src.actions import ActionRegistry
        from src.core.character.tick import CharacterTickEngine
        from src.llm import LLMClient, PromptTemplates

        giver_id = uuid4()
        recipient_id = uuid4()
        redis_writes: list[tuple[str, dict[str, Any]]] = []

        class _FakeRedis:
            async def hset(self, key: str, mapping: dict[str, Any] | None = None, **kwargs: Any) -> int:
                del kwargs
                redis_writes.append((key, dict(mapping or {})))
                return 1

        class _FakeCharRepo:
            def __init__(self, session: Any) -> None:
                del session

            async def get_character_with_state(self, cid: UUID) -> Any:
                if cid == recipient_id:
                    return (SimpleNamespace(id=recipient_id, name="小春"), SimpleNamespace(inventory={"tea": 1}))
                return None

            async def update_state(self, cid: UUID, **kwargs: Any) -> None:
                del cid, kwargs

        class _FakeMemRepo:
            def __init__(self, session: Any) -> None:
                del session

            async def exists_recent_duplicate(self, *args: Any, **kwargs: Any) -> bool:
                del args, kwargs
                return False

            async def add(self, ep: Any) -> Any:
                return ep

        monkeypatch.setattr(tick_mod, "CharacterRepository", _FakeCharRepo)
        monkeypatch.setattr(tick_mod, "MemoryRepository", _FakeMemRepo)

        engine = CharacterTickEngine(
            redis=cast(Redis, _FakeRedis()),
            registry=ActionRegistry(),
            llm=cast(LLMClient, None),
            prompts=PromptTemplates(),
        )
        context: dict[str, Any] = {
            "character": SimpleNamespace(id=giver_id, name="春树"),
            "pending_recipient_gifts": [
                {
                    "target_id": str(recipient_id),
                    "inventory_delta": {"flower": 1},
                    "item_id": "flower",
                    "item_name": "花束",
                    "location": "plaza",
                }
            ],
        }
        await engine._apply_pending_artifacts(cast(Any, object()), giver_id, context)

        # 事务内不得直写收礼方 Redis，必须暂存至 post_commit_recipient_inventories
        assert redis_writes == []
        staged = context.get("post_commit_recipient_inventories") or []
        assert len(staged) == 1
        assert staged[0] == (recipient_id, {"tea": 1, "flower": 1})
