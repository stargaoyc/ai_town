"""社交会话服务单测：O(1) 索引、状态流转、台词持久化与三层终止。"""

from __future__ import annotations

import builtins
from typing import Any

import pytest

from src.config import settings
from src.memory.social_conversation import SocialConversationService


class FakeRedis:
    """支持 hash / string / set 的内存 Redis 替身（刻意不实现 scan，锁定 O(1) 索引约束）。"""

    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, str]] = {}
        self.strings: dict[str, str] = {}
        self.sets: dict[str, builtins.set[str]] = {}

    async def hset(self, key: str, mapping: dict[str, str]) -> None:
        self.hashes.setdefault(key, {}).update(mapping)

    async def hgetall(self, key: str) -> dict[str, str]:
        return dict(self.hashes.get(key, {}))

    async def get(self, key: str) -> str | None:
        return self.strings.get(key)

    async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
        del ex
        if nx and key in self.strings:
            return False
        self.strings[key] = value
        return True

    async def delete(self, key: str) -> None:
        self.strings.pop(key, None)
        self.hashes.pop(key, None)

    async def sadd(self, key: str, *values: str) -> None:
        self.sets.setdefault(key, set()).update(values)

    async def srem(self, key: str, *values: str) -> None:
        target = self.sets.get(key)
        if target is not None:
            for v in values:
                target.discard(v)

    async def smembers(self, key: str) -> builtins.set[str]:
        return builtins.set(self.sets.get(key, builtins.set()))

    async def expire(self, key: str, ttl: int) -> None:
        del key, ttl


def _make_service(monkeypatch: pytest.MonkeyPatch, fake_redis: FakeRedis) -> SocialConversationService:
    import src.memory.social_conversation as module

    monkeypatch.setattr(module, "get_redis", lambda: fake_redis)
    return SocialConversationService()


class TestConversationLifecycle:
    async def test_create_reuse_and_recreate_after_end(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = FakeRedis()
        svc = _make_service(monkeypatch, fake)

        conv1 = await svc.create_or_get("char-a", "char-b", "cafe", topic="天气")
        assert conv1.status == "pending"

        # 双向查找复用同一会话（零 SCAN）
        conv2 = await svc.create_or_get("char-b", "char-a", "cafe")
        assert conv1.id == conv2.id
        assert conv2.status == "active"

        await svc.end_with_reason(conv2, "soft_end")
        conv3 = await svc.create_or_get("char-a", "char-b", "cafe")
        assert conv3.id != conv1.id

    async def test_advance_turn_activates_pending_and_persists_transcript(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeRedis()
        svc = _make_service(monkeypatch, fake)

        conv = await svc.create_or_get("char-a", "char-b", "cafe", topic="书店")
        assert conv.status == "pending"

        conv, ended = await svc.advance_turn(conv, speaker="char-a", line="小艾: 最近看了本好书")
        assert ended is False
        assert conv.status == "active"
        assert conv.transcript == ["小艾: 最近看了本好书"]

        # B 立即可在 pending_for 中拾取该会话并读到历史台词
        pending_b = await svc.pending_for("char-b")
        assert len(pending_b) == 1
        assert pending_b[0].id == conv.id
        assert pending_b[0].transcript == ["小艾: 最近看了本好书"]
        assert await svc.pending_for("char-a") == []


class TestTermination:
    async def test_hard_limit_soft_end_and_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = FakeRedis()
        svc = _make_service(monkeypatch, fake)
        monkeypatch.setattr(settings, "chat_max_turns", 3, raising=False)

        conv = await svc.create_or_get("char-a", "char-b", "cafe")
        for i in range(3):
            conv, ended = await svc.advance_turn(conv, speaker=f"char-{i}", line=f"line-{i}")
        assert ended is True
        assert conv.status == "ended"
        assert conv.ended_reason == "hard_limit"
        assert await svc.pending_for("char-b") == []

        conv2 = await svc.create_or_get("char-a", "char-b", "cafe")
        assert await svc.soft_end_if_intended(conv2, "那我先走了，拜拜") is True
        assert conv2.ended_reason == "soft_end"

        monkeypatch.setattr(settings, "world_tick_seconds", 30, raising=False)
        monkeypatch.setattr(settings, "chat_idle_ticks", 2, raising=False)
        conv3 = await svc.create_or_get("char-a", "char-b", "cafe")
        conv3.last_turn_at -= 65
        assert await svc.check_timeout(conv3) is True
        assert conv3.ended_reason == "timeout"

    async def test_dynamic_ttl_covers_idle_window_and_pipeline_pending(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from src.memory.social_conversation import _conv_ttl

        monkeypatch.setattr(settings, "world_tick_seconds", 60, raising=False)
        monkeypatch.setattr(settings, "chat_idle_ticks", 5, raising=False)
        assert _conv_ttl() >= 360

        pipe_calls = 0

        class _PipeFakeRedis(FakeRedis):
            def pipeline(self, transaction: bool = False) -> Any:
                del transaction
                parent = self

                class _P:
                    def __init__(self) -> None:
                        self._ops: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

                    def __getattr__(self, name: str) -> Any:
                        def _rec(*args: Any, **kwargs: Any) -> None:
                            self._ops.append((name, args, kwargs))

                        return _rec

                    async def execute(self) -> list[Any]:
                        nonlocal pipe_calls
                        pipe_calls += 1
                        out: list[Any] = []
                        for name, args, kwargs in self._ops:
                            out.append(await getattr(parent, name)(*args, **kwargs))
                        return out

                return _P()

        fake = _PipeFakeRedis()
        svc = _make_service(monkeypatch, fake)
        conv = await svc.create_or_get("char-a", "char-b", "cafe")
        await svc.advance_turn(conv, speaker="char-a", line="小艾: 你好呀")
        pipe_before = pipe_calls
        pending = await svc.pending_for("char-b")
        assert len(pending) == 1
        assert pipe_calls == pipe_before + 1

    async def test_create_or_get_nx_race_converges_to_existing_conversation(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class _NxRaceRedis(FakeRedis):
            def __init__(self) -> None:
                super().__init__()
                self.nx_failed_once = False

            async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
                del ex
                if nx and not self.nx_failed_once:
                    self.nx_failed_once = True
                    # 模拟另一并发协程抢先写入同一对角色的活跃会话
                    winner_id = "winner-conv-01"
                    self.strings[key] = winner_id
                    self.hashes[f"social:conv:{winner_id}"] = {
                        "id": winner_id,
                        "char_a": "char-b",
                        "char_b": "char-a",
                        "scene": "cafe",
                        "status": "pending",
                        "topic": "咖啡",
                        "turn_count": "0",
                        "last_turn_at": "9999999999",
                        "last_speaker": "",
                        "ended_reason": "",
                        "transcript": "[]",
                    }
                    return False
                self.strings[key] = value
                return True

        fake = _NxRaceRedis()
        svc = _make_service(monkeypatch, fake)
        conv = await svc.create_or_get("char-a", "char-b", "cafe")
        assert conv.id == "winner-conv-01"
        assert conv.status == "active"

    async def test_create_or_get_atomic_nx_reuses_winner_on_concurrent_race(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeRedis()
        svc = _make_service(monkeypatch, fake)

        # 预置并发胜出方已经创建的活跃会话，但模拟调用方首查 get(pkey) 时尚未可见
        winner = await svc.create_or_get("char-a", "char-b", "cafe", topic="抹茶")
        first_get = True
        orig_get = fake.get

        async def _racy_get(key: str) -> str | None:
            nonlocal first_get
            if first_get:
                first_get = False
                return None
            return await orig_get(key)

        monkeypatch.setattr(fake, "get", _racy_get)

        # 败者调用 SET ... NX 失败后必须回读并复用胜出方会话，而非覆写新建孤立会话
        reused = await svc.create_or_get("char-b", "char-a", "cafe", topic="咖啡")
        assert reused.id == winner.id
        assert reused.status == "active"
