"""RFC-0004 单元测试：声明式 World Pack、A2A Agent Card、可插拔 TTS 与行为评测套件。"""

from __future__ import annotations

import importlib.util
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from starlette.requests import Request

from src.actions import (
    ActionPreconditionSpec,
    ActionRegistry,
    compile_precondition,
    load_actions_from_yaml,
    register_all,
    resolve_world_pack_paths,
)
from src.config import settings
from src.modules.town.loader import SceneLoader
from src.paths import find_project_root
from src.voice.tts import DisabledTTSProvider, OpenAICompatibleTTSProvider, TTSResult, get_tts_provider


class _NoopRedis:
    """load_configs_sync 仅校验配置不访问 Redis。"""


def _make_request(path: str = "/.well-known/agent.json") -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": path,
            "scheme": "https",
            "server": ("town.example.com", 443),
            "headers": [],
            "query_string": b"",
        }
    )


class TestDeclarativeWorldPack:
    def test_default_world_pack_loads_all_actions_and_resolves_scene_tags(self) -> None:
        paths = resolve_world_pack_paths()
        assert paths.actions_yaml.is_file()
        assert paths.scenes_yaml.is_file()

        loader = SceneLoader(cast(Any, _NoopRedis()))
        loader.load_configs_sync(paths.scenes_yaml, paths.world_map_yaml)
        reg = ActionRegistry(scene_loader=loader)
        register_all(reg)

        ids = {a.id for a in reg.list_all()}
        assert {"move", "sleep", "eat", "eat_at_home", "chat_with", "wait", "group_activity"}.issubset(ids)
        assert len(ids) >= 14

    def test_unknown_field_rejected_by_strict_schema(self, tmp_path: Path) -> None:
        bad_yaml = tmp_path / "actions.yaml"
        bad_yaml.write_text(
            """
version: "1.0"
world_name: "bad_world"
actions:
  - id: hack
    name: "非法字段"
    category: life
    unknown_eval: "1 == 1"
""",
            encoding="utf-8",
        )
        with pytest.raises(ValidationError):
            load_actions_from_yaml(bad_yaml)

    def test_duplicate_action_id_rejected(self, tmp_path: Path) -> None:
        dup_yaml = tmp_path / "actions.yaml"
        dup_yaml.write_text(
            """
version: "1.0"
actions:
  - id: wait
    name: "等待1"
    category: social
  - id: wait
    name: "等待2"
    category: social
""",
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="Duplicate action id"):
            load_actions_from_yaml(dup_yaml)

    def test_compile_precondition_enforces_bounds_and_inventory(self) -> None:
        spec = ActionPreconditionSpec(
            min_stamina=20,
            max_satiety=80,
            min_money=50,
            required_items=["coffee_bean"],
        )
        fn = compile_precondition(spec)
        assert fn is not None

        ok_state = {
            "stamina": 40,
            "satiety": 50,
            "money": 100,
            "inventory": {"coffee_bean": 2},
        }
        assert fn(ok_state) is True
        assert fn({**ok_state, "stamina": 10}) is False
        assert fn({**ok_state, "satiety": 90}) is False
        assert fn({**ok_state, "money": 10}) is False
        assert fn({**ok_state, "inventory": {"coffee_bean": 0}}) is False
        assert fn({**ok_state, "inventory": None}) is False

    def test_resolve_world_pack_paths_honors_custom_dir(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from src.core.world.evolutions.event_evolution import _load_festival_calendar
        from src.core.world.evolutions.resource_evolution import _load_goods_config

        custom_dir = tmp_path / "cyber_town"
        custom_dir.mkdir()
        (custom_dir / "events.yaml").write_text(
            'events:\n  - id: neon_night\n    name: 霓虹夜祭\n    date: "09-09"\n    duration_days: 2\n',
            encoding="utf-8",
        )
        (custom_dir / "resources.yaml").write_text(
            "goods:\n  synth_tea:\n    base_inventory: 40\n"
            "    base_price: 18\n    consumption: 2\n    restock_to: 40\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(settings, "world_pack_dir", str(custom_dir))
        paths = resolve_world_pack_paths()
        assert paths.root == custom_dir.resolve()
        assert paths.actions_yaml == custom_dir.resolve() / "actions.yaml"

        cal = _load_festival_calendar()
        assert (9, 9) in cal and cal[(9, 9)]["name"] == "霓虹夜祭"
        goods = _load_goods_config()
        assert "synth_tea" in goods and goods["synth_tea"]["base_price"] == 18


class TestTTSAdapterAndInterop:
    def test_default_tts_provider_is_disabled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "tts_provider", "none")
        provider = get_tts_provider()
        assert isinstance(provider, DisabledTTSProvider)
        assert provider.enabled is False

    async def test_openai_tts_provider_synthesizes_and_rejects_empty_text(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: dict[str, Any] = {}

        import src.voice.tts as tts_mod

        class _FakeAsyncClient:
            is_closed = False

            def __init__(self, timeout: float = 30.0) -> None:
                del timeout

            async def __aenter__(self) -> _FakeAsyncClient:
                return self

            async def __aexit__(self, *args: object) -> None:
                return None

            async def aclose(self) -> None:
                self.is_closed = True

            async def post(
                self,
                url: str,
                *,
                json: dict[str, Any],
                headers: dict[str, str],
                timeout: float | None = None,
            ) -> httpx.Response:
                del timeout
                captured["url"] = url
                captured["json"] = json
                captured["headers"] = headers
                return httpx.Response(
                    200,
                    content=b"ID3-mock-mp3",
                    headers={"content-type": "audio/mpeg"},
                    request=httpx.Request("POST", url),
                )

        monkeypatch.setattr(tts_mod, "_shared_http_client", None)
        monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)
        provider = OpenAICompatibleTTSProvider(
            base_url="https://tts.example/v1/",
            api_key="sk-tts",
            model="tts-1",
            default_voice="nova",
        )
        assert provider.enabled is True

        with pytest.raises(ValueError, match="empty"):
            await provider.synthesize("   ")

        res = await provider.synthesize("早安，今天天气真好！", voice="shimmer", response_format="mp3")
        assert res.audio_bytes == b"ID3-mock-mp3"
        assert res.content_type == "audio/mpeg"
        assert res.voice == "shimmer"
        assert captured["url"] == "https://tts.example/v1/audio/speech"
        assert captured["json"]["voice"] == "shimmer"
        assert captured["headers"]["Authorization"] == "Bearer sk-tts"

    async def test_agent_card_and_speak_endpoints(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import src.api.interop as interop_mod

        char_id = uuid4()
        fake_char = SimpleNamespace(
            id=char_id,
            name="小艾",
            occupation="咖啡店员",
            backstory="热爱手冲咖啡与文学。",
            traits={"personality": ["温柔", "细腻"]},
            voice_preset="shimmer",
        )

        class _FakeCharRepo:
            def __init__(self, session: Any) -> None:
                del session

            async def get_active_characters(self) -> list[Any]:
                return [fake_char]

            async def get_by_id(self, cid: UUID) -> Any:
                return fake_char if cid == char_id else None

        @asynccontextmanager
        async def _fake_session() -> Any:
            yield object()

        from src.db.session import db

        monkeypatch.setattr(interop_mod, "CharacterRepository", _FakeCharRepo)
        monkeypatch.setattr(db, "session", _fake_session)
        monkeypatch.setattr(settings, "tts_provider", "none")
        monkeypatch.setattr(settings, "a2a_enabled", True)

        from fastapi import Response as FastAPIResponse

        resp_card = FastAPIResponse()
        town_card = await interop_mod.get_town_agent_card(_make_request("/.well-known/agent-card.json"), resp_card)
        assert town_card["protocolVersion"] == "1.0.0"
        assert town_card["schemaVersion"] == "1.0.0"
        assert resp_card.headers["A2A-Version"] == "1.0"
        assert resp_card.headers["X-A2A-Protocol-Version"] == "1.0.0"
        route_paths = {getattr(r, "path", "") for r in interop_mod.router.routes}
        assert "/.well-known/agent-card.json" in route_paths
        assert "/.well-known/agent.json" in route_paths
        assert town_card["capabilities"]["streaming"] is True
        assert town_card["capabilities"]["extendedAgentCard"] is True
        assert len(town_card["supportedInterfaces"]) == 2
        assert "bearerAuth" in town_card["securitySchemes"]
        assert town_card["extensions"]["activeCharacters"] == 1
        assert town_card["extensions"]["observability"]["w3cTraceContext"] is True
        assert town_card["skills"][0]["name"] == "小艾"

        char_resp = FastAPIResponse()
        char_card = await interop_mod.get_character_agent_card(
            str(char_id), _make_request(f"/api/v1/characters/{char_id}/agent-card"), char_resp
        )
        assert char_resp.headers["A2A-Version"] == "1.0"
        assert char_card["protocolVersion"] == "1.0.0"
        assert char_card["name"] == "小艾"
        assert char_card["extensions"]["voicePreset"] == "shimmer"
        assert char_card["extensions"]["observability"]["otelGenAISemconv"] is True

        status = await interop_mod.get_voice_status()
        assert status["enabled"] is False
        assert status["provider"] == "none"

        with pytest.raises(HTTPException) as exc_info:
            await interop_mod.speak_as_character(
                str(char_id),
                {"user_id": "u1", "auth_method": "jwt"},
                interop_mod.SpeakRequest(text="你好"),
            )
        assert exc_info.value.status_code == 503

        # 启用 TTS 并模拟成功合成
        class _EnabledProvider:
            name = "openai"

            @property
            def enabled(self) -> bool:
                return True

        async def _fake_synth(text: str, *, voice_preset: str | None = None, response_format: str = "mp3") -> TTSResult:
            del text, response_format
            return TTSResult(
                audio_bytes=b"mock-audio-bytes",
                content_type="audio/mpeg",
                voice=voice_preset or "alloy",
                provider="openai",
            )

        monkeypatch.setattr(interop_mod, "get_tts_provider", lambda: _EnabledProvider())
        monkeypatch.setattr(interop_mod, "synthesize_character_speech", _fake_synth)
        resp = await interop_mod.speak_as_character(
            str(char_id),
            {"user_id": "u1", "auth_method": "jwt"},
            interop_mod.SpeakRequest(text="早安呀", format="mp3"),
        )
        assert resp.body == b"mock-audio-bytes"
        assert resp.headers["X-Voice-Preset"] == "shimmer"
        assert resp.headers["X-TTS-Provider"] == "openai"


class TestBehaviorEvalHarness:
    def test_offline_behavior_eval_passes_all_dimensions(self) -> None:
        import sys

        script_path = find_project_root() / "packages" / "backend" / "scripts" / "eval_behavior.py"
        spec = importlib.util.spec_from_file_location("eval_behavior_module", script_path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        # Python 3.13 dataclasses + future annotations 需先注册 sys.modules 才能解析字段类型
        sys.modules[spec.name] = module
        try:
            spec.loader.exec_module(module)
        finally:
            sys.modules.pop(spec.name, None)

        report = module.run_behavior_eval()
        assert report.all_passed is True
        assert report.overall_score_pct == 100.0
        assert len(report.dimensions) == 6
        md = module.render_markdown(report)
        assert "AI Town 行为一致性与长程认知评测报告" in md
        assert "PASS" in md

    def test_offline_architecture_eval_passes_all_thresholds(self) -> None:
        import sys

        script_path = find_project_root() / "packages" / "backend" / "scripts" / "eval_architecture.py"
        spec = importlib.util.spec_from_file_location("eval_architecture_module", script_path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        try:
            spec.loader.exec_module(module)
        finally:
            sys.modules.pop(spec.name, None)

        metrics = module.run_simulation()
        checks = module.evaluate_checks(metrics)
        assert all(ok for _, _, _, ok in checks), f"Failed checks: {[c for c in checks if not c[3]]}"
        assert metrics.v2_duration_compliance_pct == 100.0
        md = module.render_markdown(metrics)
        assert "FAIL" not in md


class TestCharacterImporterV3Sync:
    async def test_import_from_dict_syncs_initial_emotion_vector_and_redis(self) -> None:
        from src.core.character.emotion import mood_to_vector
        from src.db.models.character import CharacterState
        from src.modules.character.importer import CharacterImporter

        added: list[Any] = []
        redis_writes: dict[str, dict[str, str]] = {}

        class _FakeSession:
            def add(self, obj: Any) -> None:
                added.append(obj)

            async def flush(self) -> None:
                for obj in added:
                    if getattr(obj, "id", None) is None and hasattr(obj, "name"):
                        obj.id = uuid4()

        class _FakeRedis:
            async def hset(self, key: str, mapping: dict[str, str] | None = None, **kwargs: Any) -> int:
                del kwargs
                redis_writes[key] = dict(mapping or {})
                return len(redis_writes[key])

        importer = CharacterImporter(cast(Any, _FakeSession()), cast(Any, _FakeRedis()))
        char = await importer.import_from_dict(
            {
                "name": "晴夏",
                "occupation": "咖啡师",
                "initial_state": {"location": "cafe", "mood": "excited"},
            }
        )
        states = [o for o in added if isinstance(o, CharacterState)]
        assert len(states) == 1
        expected_v, expected_a = mood_to_vector("excited")
        assert states[0].mood_valence == expected_v
        assert states[0].mood_arousal == expected_a
        cached = redis_writes[f"char:{char.id}:state"]
        assert float(cached["mood_valence"]) == expected_v
        assert float(cached["mood_arousal"]) == expected_a

    def test_schedule_system_marks_pre_sleep_hour_as_drowsy(self) -> None:
        from src.modules.schedule.system import ActivityLevel, ScheduleSystem

        sys = ScheduleSystem()
        # normal: sleep_start=23, sleep_end=7 -> 22 点与 7 点为 DROWSY，23 点为 SLEEPING
        assert sys.get_activity_level("normal", 22) == ActivityLevel.DROWSY
        assert sys.get_activity_level("normal", 23) == ActivityLevel.SLEEPING
        assert sys.get_activity_level("normal", 7) == ActivityLevel.DROWSY
        # night_owl: sleep_start=2, sleep_end=10 -> 1 点为 DROWSY，2 点为 SLEEPING
        assert sys.get_activity_level("night_owl", 1) == ActivityLevel.DROWSY
        assert sys.get_activity_level("night_owl", 2) == ActivityLevel.SLEEPING

    async def test_update_from_dict_preserves_live_state_by_default_and_resets_when_requested(self) -> None:
        from src.db.models.character import Character, CharacterState
        from src.modules.character.importer import CharacterImporter

        cid = uuid4()
        existing = Character(
            id=cid,
            name="晴夏",
            age=20,
            occupation="实习生",
            traits={"personality": ["开朗"], "evolved_traits": ["更细心"]},
        )
        live_state = CharacterState(
            character_id=cid,
            location="library",
            stamina=42,
            satiety=38,
            mood="tired",
            money=1280,
            phone_battery=55,
            social_energy=45,
            version=7,
        )
        redis_writes: dict[str, dict[str, str]] = {}

        class _FakeSession:
            def add(self, obj: Any) -> None:
                del obj

            async def flush(self) -> None:
                pass

            async def execute(self, stmt: Any) -> Any:
                del stmt
                return SimpleNamespace(scalar_one_or_none=lambda: live_state)

        class _FakeRedis:
            async def hset(self, key: str, mapping: dict[str, str] | None = None, **kwargs: Any) -> int:
                del kwargs
                redis_writes[key] = dict(mapping or {})
                return len(redis_writes[key])

        importer = CharacterImporter(cast(Any, _FakeSession()), cast(Any, _FakeRedis()))
        card_data = {
            "name": "晴夏",
            "occupation": "主理咖啡师",
            "backstory": "更新后的背景",
            "initial_state": {"location": "cafe", "stamina": 90, "money": 500, "mood": "happy"},
        }

        # 默认 reset_state=False：仅热更静态档案，运行期位置/金钱/体力与成长特质全部保留
        await importer.update_from_dict(existing, card_data)
        assert existing.occupation == "主理咖啡师"
        assert existing.traits["evolved_traits"] == ["更细心"]
        assert live_state.location == "library"
        assert live_state.money == 1280
        assert live_state.stamina == 42
        assert live_state.version == 7
        assert redis_writes == {}

        # 显式 reset_state=True：按角色卡重置初始状态、推进乐观锁版本并同步 Redis
        await importer.update_from_dict(existing, card_data, reset_state=True)
        assert live_state.location == "cafe"
        assert live_state.money == 500
        assert live_state.stamina == 90
        assert live_state.version == 8
        assert f"char:{cid}:state" in redis_writes
