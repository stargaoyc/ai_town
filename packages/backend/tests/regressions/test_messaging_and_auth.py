"""消息服务、WebSocket 流式取消、Outbox/EventBus 与鉴权安全域审计回归测试。"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest
from fastapi import HTTPException, WebSocketDisconnect
from redis.asyncio import Redis
from starlette.requests import Request
from starlette.websockets import WebSocketState

from src.api.system import auth_me, login
from src.auth.jwt_handler import create_token, decode_token
from src.config import settings
from src.llm import PromptTemplates
from tests.regressions.helpers import CHAR_ID, async_val


class TestAuthAndSecurityRegressions:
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

    async def test_rate_limit_dep_returns_429_without_unbound_local_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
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

        monkeypatch.setattr(rl_mod, "get_rate_limiter", lambda: _RejectLimiter())
        dep_open = rl_mod.rate_limit("login", 5, 60, fail_closed=False)
        with pytest.raises(HTTPException) as exc_429:
            await dep_open(req)
        assert exc_429.value.status_code == 429

        monkeypatch.setattr(rl_mod, "get_rate_limiter", lambda: _BrokenLimiter())
        dep_closed = rl_mod.rate_limit("login", 5, 60, fail_closed=True)
        with pytest.raises(HTTPException) as exc_503:
            await dep_closed(req)
        assert exc_503.value.status_code == 503

        await dep_open(req)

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

        assert await replica_b.revoke_key_async(key, redis=shared_redis) is True
        assert await replica_a.validate_key_async(key, redis=shared_redis) is None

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

        assert await mgr_b.revoke_key_async(key, redis=shared_redis) is True
        assert await mw_mod._validate_api_key_async(key) is None


class TestMessagingNotificationsAndEventBusRegressions:
    async def test_tts_shared_client_reused_and_closed(self) -> None:
        from src.voice.tts import _get_shared_http_client, close_tts_client

        await close_tts_client()
        c1 = _get_shared_http_client()
        c2 = _get_shared_http_client()
        assert c1 is c2
        assert not c1.is_closed
        await close_tts_client()
        assert c1.is_closed

    def test_nginx_csp_allows_tts_blob_and_proxies_a2a_card(self) -> None:
        from src.paths import find_project_root

        nginx_conf = (find_project_root() / "packages" / "frontend" / "nginx.conf").read_text(encoding="utf-8")
        assert "media-src 'self' blob:" in nginx_conf
        assert "location = /.well-known/agent.json" in nginx_conf
        assert "proxy_http_version 1.1;" in nginx_conf

    async def test_fetch_notifications_unread_only_scans_past_read_head(self) -> None:
        from src.runtime import fetch_notifications, notification_index_key, notification_items_key

        user_id = "alice"
        items: dict[str, str] = {
            "n1": json.dumps({"id": "n1", "read": True, "title": "old-read"}),
            "n2": json.dumps({"id": "n2", "read": True, "title": "recent-read"}),
            "n3": json.dumps({"id": "n3", "read": False, "title": "earlier-unread"}),
        }
        zset_desc = ["n2", "n1", "n3"]

        class _NotifRedis:
            async def zrevrange(self, key: str, start: int, end: int) -> list[str]:
                assert key == notification_index_key(user_id)
                return zset_desc[start : end + 1]

            async def hmget(self, key: str, fields: list[str]) -> list[str | None]:
                assert key == notification_items_key(user_id)
                return [items.get(f) for f in fields]

        unread = await fetch_notifications(_NotifRedis(), user_id, limit=1, unread_only=True)
        assert [n["id"] for n in unread] == ["n3"]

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

    async def test_count_unread_notifications_uses_o1_scard_and_backfills_cold_data(self) -> None:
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
        assert await count_unread_notifications(redis, user_id) == 2
        assert zrevrange_calls == 1
        assert unread_set == {"n1", "n3"}
        assert notification_unread_ready_key(user_id) in ready_kv
        assert notification_unread_key(user_id) == "notifications:unread:resident"

        assert await count_unread_notifications(redis, user_id) == 2
        assert zrevrange_calls == 1
        assert scard_calls >= 2

    async def test_commitment_followup_delivers_and_clears_binding(self, monkeypatch: pytest.MonkeyPatch) -> None:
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
            character_id=CHAR_ID,
            completed_plans=[(plan_id, "去书店找旧诗集")],
            action_summary="在书店找到了那本旧诗集",
        )
        assert sent == 1
        assert delivered_targets == [("resident", "去书店找旧诗集")]
        assert f"plan:commitment_user:{plan_id}" not in redis.kv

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
            aggregate_id=str(CHAR_ID),
            payload={"ok": True},
            created_at=datetime(2026, 12, 22, 8, 0, tzinfo=UTC),
        )
        ev2 = SimpleNamespace(
            id=UUID("01964000-0000-7000-8000-000000000502"),
            event_type="share.created",
            aggregate_type="character",
            aggregate_id=str(CHAR_ID),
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

    async def test_domain_event_stream_consumer_group_and_dedup(self) -> None:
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

    async def test_stream_consumer_isolates_failed_entry_and_acks_healthy_ones(self) -> None:
        from src.core.outbox_relay import OUTBOX_STREAM
        from src.messaging.event_subscriber import DomainEventSubscriber

        acked: list[str] = []
        good_payload = json.dumps(
            {
                "id": "evt-good-1",
                "event_type": "share.created",
                "payload": {"character_id": str(CHAR_ID), "content": "ok", "origin": "remote"},
            }
        )
        bad_payload = json.dumps(
            {
                "id": "evt-bad-1",
                "event_type": "share.created",
                "payload": {"character_id": str(CHAR_ID), "content": "boom", "origin": "remote"},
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
                get_by_id=lambda _cid: async_val(SimpleNamespace(traits={"personality": ["友善"]}, backstory="背景"))
            ),
        )
        should, reason = await svc.should_reply_in_group(CHAR_ID, "小雪", "今天图书馆有新书展览", "qq_1")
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
        char = SimpleNamespace(id=CHAR_ID, name="小艾", traits={"personality": ["温柔"]}, backstory="咖啡店员")
        state = SimpleNamespace(location="cafe", stamina=80, mood="calm")
        prev_msg = SimpleNamespace(id=prev_id, sender="character", content="欢迎光临")
        curr_msg = SimpleNamespace(id=curr_id, sender="user", content="今天有抹茶吗？")

        svc.conversation_repo = cast(
            Any,
            SimpleNamespace(
                get_or_create=lambda **_k: async_val(conv),
                touch_last_message=lambda *_a, **_k: async_val(None),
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
                list_recent=lambda **_k: async_val([prev_msg, curr_msg]),
                list_by_conversation=lambda **_k: async_val([]),
            ),
        )
        svc.character_repo = cast(Any, SimpleNamespace(get_character_with_state=lambda _cid: async_val((char, state))))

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

        res = await svc.handle_user_message(CHAR_ID, "resident", "web", "今天有抹茶吗？")
        assert res["content"] == "有的，刚出炉！"
        assert [m.id for m in captured_history] == [prev_id]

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

    async def test_ws_chat_cancel_frame_aborts_streaming_reply(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import src.messaging.websocket as ws_mod

        assert ws_mod._is_cancel_frame('{"type": "cancel"}') is True
        assert ws_mod._is_cancel_frame('{"type": "message", "content": "hi"}') is False

        token = create_token("resident", claims={"role": "viewer"})
        incoming_queue: asyncio.Queue[str | None] = asyncio.Queue()
        await incoming_queue.put(json.dumps({"type": "message", "content": "讲个长故事"}))

        sent_frames: list[dict[str, Any]] = []
        started_event = asyncio.Event()
        cancelled_observed = False

        class _FakeWS:
            def __init__(self) -> None:
                self.headers = {"sec-websocket-protocol": f"bearer, {token}"}
                self.client_state = WebSocketState.CONNECTED

            async def accept(self, subprotocol: str | None = None) -> None:
                del subprotocol

            async def send_json(self, data: dict[str, Any]) -> None:
                sent_frames.append(data)

            async def receive_text(self) -> str:
                item = await incoming_queue.get()
                if item is None:
                    raise WebSocketDisconnect(code=1000)
                return item

            async def close(self, code: int = 1000, reason: str = "") -> None:
                del code, reason
                self.client_state = WebSocketState.DISCONNECTED

        class _SlowMessageService:
            def __init__(self, **kwargs: Any) -> None:
                del kwargs

            async def handle_user_message(self, **kwargs: Any) -> dict[str, Any]:
                nonlocal cancelled_observed
                on_delta = kwargs.get("on_delta")
                if on_delta is not None:
                    await on_delta("从前有一座")
                started_event.set()
                try:
                    await asyncio.sleep(10.0)
                except asyncio.CancelledError:
                    cancelled_observed = True
                    raise
                return {"content": "done", "conversation_id": "", "message_id": "", "tokens": 0, "cost": 0.0}

        @asynccontextmanager
        async def _fake_session() -> Any:
            yield object()

        monkeypatch.setattr(ws_mod, "_get_llm_globals", lambda: async_val((object(), object())))
        monkeypatch.setattr(ws_mod, "MessageService", _SlowMessageService)
        monkeypatch.setattr(ws_mod.db, "session", _fake_session)
        monkeypatch.setattr("src.runtime.get_redis", lambda: None)
        monkeypatch.setattr("src.runtime.get_rate_limiter", lambda: None)

        ws = _FakeWS()
        endpoint_task = asyncio.create_task(
            ws_mod.ws_chat_endpoint(cast(Any, ws), character_id=str(CHAR_ID), user_id="resident")
        )
        await asyncio.wait_for(started_event.wait(), timeout=2.0)
        await incoming_queue.put(json.dumps({"type": "cancel"}))
        await asyncio.sleep(0.05)
        await incoming_queue.put(None)
        await asyncio.wait_for(endpoint_task, timeout=2.0)

        assert cancelled_observed is True
        types = [f.get("type") for f in sent_frames]
        assert "reply_start" in types
        assert "reply_delta" in types
        assert "reply_cancelled" in types
        assert "reply" not in types

    async def test_create_notification_does_not_drop_legacy_unindexed_unread_count(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import src.runtime as rt_mod

        user_id = "legacy_user"
        items_key = rt_mod.notification_items_key(user_id)
        index_key = rt_mod.notification_index_key(user_id)

        class _LegacyNotifRedis:
            def __init__(self) -> None:
                # 模拟老用户在 unread_ready 引入前已有 2 条历史未读通知（unread_ready 未置位）
                self.hashes: dict[str, dict[str, str]] = {
                    items_key: {
                        "old-1": json.dumps({"id": "old-1", "read": False, "title": "旧未读1"}),
                        "old-2": json.dumps({"id": "old-2", "read": False, "title": "旧未读2"}),
                    }
                }
                self.zsets: dict[str, dict[str, float]] = {index_key: {"old-1": 1.0, "old-2": 2.0}}
                self.sets: dict[str, set[str]] = {}
                self.kv: dict[str, str] = {}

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

            async def zrevrange(self, key: str, start: int, end: int) -> list[str]:
                ordered = [k for k, _ in sorted(self.zsets.get(key, {}).items(), key=lambda kv: -kv[1])]
                return ordered[start : end + 1]

            async def hmget(self, key: str, fields: list[str]) -> list[str | None]:
                bucket = self.hashes.get(key, {})
                return [bucket.get(f) for f in fields]

            async def sadd(self, key: str, *vals: str) -> int:
                self.sets.setdefault(key, set()).update(vals)
                return len(vals)

            async def set(self, key: str, val: str) -> bool:
                self.kv[key] = val
                return True

        redis = _LegacyNotifRedis()
        monkeypatch.setattr(rt_mod, "get_redis", lambda: redis)

        await rt_mod.create_notification(user_id, "share", "新通知", "内容")
        # 新增通知不得提前置位 unread_ready，首次查询须完整回填旧的 2 条 + 新的 1 条 = 3
        assert rt_mod.notification_unread_ready_key(user_id) not in redis.kv
        assert await rt_mod.count_unread_notifications(redis, user_id) == 3
        assert rt_mod.notification_unread_ready_key(user_id) in redis.kv

    async def test_failed_reply_skips_person_memory_extraction_and_cues_strip_tags(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from src.messaging.service import DEFAULT_ERROR_REPLY, MessageService

        cues = MessageService._extract_memory_cues(
            {"person_memory": "- <user_fact>用户周末喜欢去海边拍胶片</user_fact>"},
            "听说你周末也常去海边拍胶片，今天的光线特别好！",
        )
        assert len(cues) == 1
        assert "<user_fact>" not in cues[0] and "</user_fact>" not in cues[0]

        pm_calls: list[Any] = []

        class _FakeSession:
            async def commit(self) -> None:
                pass

        svc = MessageService(
            session=cast(Any, _FakeSession()),
            llm=cast(Any, object()),
            prompts=PromptTemplates(),
            redis=None,
        )
        conv = SimpleNamespace(id=UUID("01964000-0000-7000-8000-000000000910"), user_id="resident", context=None)
        char = SimpleNamespace(id=CHAR_ID, name="小艾", traits={"personality": ["温柔"]}, backstory="咖啡店员")
        state = SimpleNamespace(location="cafe", stamina=80, mood="calm")
        svc.conversation_repo = cast(
            Any,
            SimpleNamespace(
                get_or_create=lambda **_k: async_val(conv),
                touch_last_message=lambda *_a, **_k: async_val(None),
            ),
        )
        svc.message_repo = cast(
            Any,
            SimpleNamespace(
                add=lambda **kwargs: async_val(SimpleNamespace(id=UUID(int=911), **kwargs)),
                list_recent=lambda **_k: async_val([]),
                list_by_conversation=lambda **_k: async_val([]),
            ),
        )
        svc.character_repo = cast(Any, SimpleNamespace(get_character_with_state=lambda _cid: async_val((char, state))))
        monkeypatch.setattr(svc, "_build_context", lambda **_k: async_val({}))
        monkeypatch.setattr(svc, "_generate_reply", lambda **_k: async_val((DEFAULT_ERROR_REPLY, 0, 0.0, "timeout")))
        monkeypatch.setattr(
            "src.memory.person_memory_service.schedule_debounced_person_memory_update",
            lambda **kwargs: pm_calls.append(kwargs),
        )

        res = await svc.handle_user_message(CHAR_ID, "resident", "web", "今天在忙什么？")
        assert res["error"] == "timeout"
        assert pm_calls == []

    async def test_health_isolates_malformed_tick_id_and_alert_webhook_accepts_lowercase_bearer(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import src.api.system as sys_mod

        class _DirtyTickRedis:
            async def ping(self) -> bool:
                return True

            async def hgetall(self, key: str) -> dict[str, str]:
                del key
                return {"tick_id": "not-an-int", "world_time": "2026-12-25T09:00:00+08:00", "weather": "sunny"}

        monkeypatch.setattr(sys_mod, "get_redis", lambda: _DirtyTickRedis())
        monkeypatch.setattr(sys_mod, "get_llm", lambda: object())
        monkeypatch.setattr(sys_mod, "get_registry", lambda: object())
        monkeypatch.setattr(sys_mod, "get_world_engine", lambda: SimpleNamespace(tick_id=0))
        monkeypatch.setattr(sys_mod, "get_character_engine", lambda: object())

        out = await sys_mod.health()
        assert out.redis == "connected"
        assert out.status == "ok"

        monkeypatch.setattr(settings, "alert_webhook_token", "alert-secret-123", raising=False)

        async def _body_receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b'{"alerts": []}', "more_body": False}

        req = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/api/v1/system/alerts/webhook",
                "headers": [(b"authorization", b"bearer alert-secret-123")],
                "query_string": b"",
            },
            receive=_body_receive,
        )
        resp = await sys_mod.receive_alerts(req)
        assert resp.status_code == 204

    async def test_ws_ping_pong_activity_queue_cap_and_dashboard_quote_strip(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import src.core.idle_monitor as idle_mod
        import src.messaging.websocket as ws_mod

        kv: dict[str, str] = {}

        class _ActivityRedis:
            async def set(self, key: str, value: str, ex: int | None = None) -> bool:
                del ex
                kv[key] = value
                return True

            async def hgetall(self, key: str) -> dict[str, str]:
                if key == "world:state":
                    return {
                        "tick_id": '"18"',
                        "world_time": '"2026-12-25T15:00:00+08:00"',
                        "weather": '"rainy"',
                        "day_phase": '"afternoon"',
                    }
                return {}

            async def exists(self, key: str) -> int:
                del key
                return 1

            async def scard(self, key: str) -> int:
                del key
                return 0

        redis = _ActivityRedis()
        monkeypatch.setattr(idle_mod, "_last_touch_monotonic", 0.0)
        monkeypatch.setattr("src.runtime.get_redis", lambda: redis)
        monkeypatch.setattr("src.runtime.get_rate_limiter", lambda: None)

        # 1. _dashboard_snapshot 正确剥离历史引号包裹的 weather / day_phase
        snap = await ws_mod._dashboard_snapshot(redis, "resident")
        assert snap["world"]["tick_id"] == 18
        assert snap["world"]["weather"] == "rainy"
        assert snap["world"]["day_phase"] == "afternoon"

        # 2. /ws/dashboard 收到 ping 回 pong 并刷新跨进程人类活跃戳
        token = create_token("resident", claims={"role": "viewer"})
        dash_in: asyncio.Queue[str | None] = asyncio.Queue()
        dash_sent: list[dict[str, Any]] = []
        await dash_in.put(json.dumps({"type": "ping"}))

        class _DashWS:
            def __init__(self) -> None:
                self.headers = {"sec-websocket-protocol": f"bearer, {token}"}
                self.client_state = WebSocketState.CONNECTED

            async def accept(self, subprotocol: str | None = None) -> None:
                del subprotocol

            async def send_json(self, data: dict[str, Any]) -> None:
                dash_sent.append(data)
                if data.get("type") == "pong":
                    await dash_in.put(None)

            async def receive_text(self) -> str:
                item = await dash_in.get()
                if item is None:
                    raise WebSocketDisconnect(code=1000)
                return item

            async def close(self, code: int = 1000, reason: str = "") -> None:
                del code, reason
                self.client_state = WebSocketState.DISCONNECTED

        kv.clear()
        monkeypatch.setattr(idle_mod, "_last_touch_monotonic", 0.0)
        await asyncio.wait_for(ws_mod.ws_dashboard_endpoint(cast(Any, _DashWS())), timeout=2.0)
        assert any(f.get("type") == "pong" for f in dash_sent)
        assert idle_mod.LAST_HUMAN_ACTIVITY_KEY in kv

        # 3. /ws/chat 流式回复期间响应 ping 并对超限入站排队帧返回错误提示（防内存无界增长）
        chat_in: asyncio.Queue[str | None] = asyncio.Queue()
        chat_sent: list[dict[str, Any]] = []
        stream_started = asyncio.Event()
        release_reply = asyncio.Event()

        class _ChatWS:
            def __init__(self) -> None:
                self.headers = {"sec-websocket-protocol": f"bearer, {token}"}
                self.client_state = WebSocketState.CONNECTED

            async def accept(self, subprotocol: str | None = None) -> None:
                del subprotocol

            async def send_json(self, data: dict[str, Any]) -> None:
                chat_sent.append(data)

            async def receive_text(self) -> str:
                item = await chat_in.get()
                if item is None:
                    raise WebSocketDisconnect(code=1000)
                return item

            async def close(self, code: int = 1000, reason: str = "") -> None:
                del code, reason
                self.client_state = WebSocketState.DISCONNECTED

        class _SlowSvc:
            def __init__(self, **kwargs: Any) -> None:
                del kwargs

            async def handle_user_message(self, **kwargs: Any) -> dict[str, Any]:
                del kwargs
                stream_started.set()
                await release_reply.wait()
                return {
                    "content": "ok",
                    "conversation_id": "",
                    "message_id": "",
                    "tokens": 1,
                    "cost": 0.0,
                }

        @asynccontextmanager
        async def _fake_session() -> Any:
            yield object()

        monkeypatch.setattr(ws_mod, "_get_llm_globals", lambda: async_val((object(), object())))
        monkeypatch.setattr(ws_mod, "MessageService", _SlowSvc)
        monkeypatch.setattr(ws_mod.db, "session", _fake_session)

        await chat_in.put(json.dumps({"type": "message", "content": "第一句"}))
        task = asyncio.create_task(
            ws_mod.ws_chat_endpoint(cast(Any, _ChatWS()), character_id=str(CHAR_ID), user_id="resident")
        )
        await asyncio.wait_for(stream_started.wait(), timeout=2.0)
        await chat_in.put(json.dumps({"type": "ping"}))
        for i in range(ws_mod._MAX_QUEUED_WS_MESSAGES + 2):
            await chat_in.put(json.dumps({"type": "message", "content": f"排队消息-{i}"}))
        await asyncio.sleep(0.05)
        release_reply.set()
        await chat_in.put(None)
        await asyncio.wait_for(task, timeout=2.0)

        assert any(f.get("type") == "pong" for f in chat_sent)
        assert any(
            f.get("type") == "error" and "Too many queued messages" in str(f.get("message", "")) for f in chat_sent
        )

    async def test_ws_chat_ping_pong_refreshes_human_activity_and_enforces_queue_cap(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import src.core.idle_monitor as idle_mod
        import src.messaging.websocket as ws_mod

        kv: dict[str, str] = {}

        class _ActivityRedis:
            async def set(self, key: str, value: str, ex: int | None = None) -> bool:
                del ex
                kv[key] = value
                return True

        sent_frames: list[dict[str, Any]] = []
        inbound: asyncio.Queue[str | None] = asyncio.Queue()
        stream_started = asyncio.Event()
        release_reply = asyncio.Event()

        class _FakeWS:
            def __init__(self, token: str) -> None:
                self.headers = {"sec-websocket-protocol": f"bearer, {token}"}
                self.client_state = WebSocketState.CONNECTED

            async def accept(self, subprotocol: str | None = None) -> None:
                del subprotocol

            async def send_json(self, payload: dict[str, Any]) -> None:
                sent_frames.append(payload)

            async def receive_text(self) -> str:
                item = await inbound.get()
                if item is None:
                    raise WebSocketDisconnect(code=1000)
                return item

            async def close(self, code: int = 1000, reason: str = "") -> None:
                del code, reason
                self.client_state = WebSocketState.DISCONNECTED

        class _GateMessageService:
            def __init__(self, **kwargs: Any) -> None:
                del kwargs

            async def handle_user_message(self, **kwargs: Any) -> dict[str, Any]:
                del kwargs
                stream_started.set()
                await release_reply.wait()
                return {"conversation_id": "", "message_id": "", "content": "ok", "tokens": 1, "cost": 0.0}

        @asynccontextmanager
        async def _fake_session() -> Any:
            yield object()

        monkeypatch.setattr(idle_mod, "_last_touch_monotonic", 0.0)
        monkeypatch.setattr(ws_mod, "_MAX_QUEUED_WS_MESSAGES", 2)
        monkeypatch.setattr(ws_mod, "_get_llm_globals", lambda: async_val((object(), object())))
        monkeypatch.setattr(ws_mod, "MessageService", _GateMessageService)
        monkeypatch.setattr(ws_mod.db, "session", _fake_session)
        monkeypatch.setattr("src.runtime.get_redis", lambda: _ActivityRedis())
        monkeypatch.setattr("src.runtime.get_rate_limiter", lambda: None)

        token = create_token("resident", claims={"role": "viewer"})
        ws = _FakeWS(token)
        # 1. 空闲态 ping 必须立即回 pong 并刷新跨进程人类活跃戳
        await inbound.put(json.dumps({"type": "ping"}))
        await inbound.put(json.dumps({"type": "message", "content": "第一句"}))
        endpoint_task = asyncio.create_task(ws_mod.ws_chat_endpoint(cast(Any, ws), str(CHAR_ID), user_id="resident"))
        await asyncio.wait_for(stream_started.wait(), timeout=2.0)

        assert idle_mod.LAST_HUMAN_ACTIVITY_KEY in kv
        assert any(f.get("type") == "pong" for f in sent_frames)

        # 2. 生成期间连发超过上限的消息，超限帧返回 error 丢弃，不无限堆积内存
        await inbound.put(json.dumps({"type": "message", "content": "排队1"}))
        await inbound.put(json.dumps({"type": "message", "content": "排队2"}))
        await inbound.put(json.dumps({"type": "message", "content": "超限3"}))
        await asyncio.sleep(0.05)
        release_reply.set()
        await inbound.put(None)
        await asyncio.wait_for(endpoint_task, timeout=2.0)

        assert any(f.get("type") == "error" and "Too many queued" in str(f.get("message")) for f in sent_frames)

    async def test_actor_stop_timeout_returns_cleanly_on_stuck_handler(self) -> None:
        from src.core.character.actor import ActorEvent, ActorEventKind, CharacterActor

        started = asyncio.Event()
        unblock = asyncio.Event()

        async def _stuck_handler(cid: UUID, ev: ActorEvent) -> None:
            del cid, ev
            started.set()
            try:
                await unblock.wait()
            except asyncio.CancelledError:
                # 模拟忽略或缓慢清理取消信号的阻塞收尾，验证 stop(timeout=...) 有界返回
                await asyncio.sleep(2.0)

        actor = CharacterActor(CHAR_ID, _stuck_handler)
        actor.start()
        actor.enqueue(ActorEvent(kind=ActorEventKind.TICK))
        await asyncio.wait_for(started.wait(), timeout=1.0)

        await asyncio.wait_for(actor.stop(timeout=0.05), timeout=1.0)
        unblock.set()
        assert actor._task is None

    async def test_demo_guest_login_guard_and_notification_character_link(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import src.api.system as sys_mod
        import src.runtime as rt_mod
        from src.auth.jwt_handler import decode_token

        # 1. 默认关闭或生产环境均拒绝访客试玩
        monkeypatch.setattr(settings, "demo_guest_login_enabled", False, raising=False)
        monkeypatch.setattr(settings, "environment", "development", raising=False)
        with pytest.raises(HTTPException) as exc_off:
            await sys_mod.demo_guest_login()
        assert exc_off.value.status_code == 404

        monkeypatch.setattr(settings, "demo_guest_login_enabled", True, raising=False)
        monkeypatch.setattr(settings, "environment", "production", raising=False)
        with pytest.raises(HTTPException) as exc_prod:
            await sys_mod.demo_guest_login()
        assert exc_prod.value.status_code == 404

        # 2. 非生产演示环境默认每次签发隔离访客 ID（guest_visitor_<hex>），防多人试玩互踢；显式开启共享模式才复用固定名
        monkeypatch.setattr(settings, "environment", "development", raising=False)
        monkeypatch.setattr(settings, "demo_guest_username", "guest_visitor", raising=False)
        monkeypatch.setattr(settings, "demo_guest_shared_account", False, raising=False)
        res1 = await sys_mod.demo_guest_login()
        res2 = await sys_mod.demo_guest_login()
        assert res1["user_id"].startswith("guest_visitor_")
        assert res2["user_id"].startswith("guest_visitor_")
        assert res1["user_id"] != res2["user_id"]
        assert res1["role"] == "viewer"
        payload = decode_token(res1["token"])
        assert payload["sub"] == res1["user_id"]
        assert payload["role"] == "viewer"

        monkeypatch.setattr(settings, "demo_guest_shared_account", True, raising=False)
        res_shared = await sys_mod.demo_guest_login()
        assert res_shared["user_id"] == "guest_visitor"
        assert res_shared["role"] == "viewer"

        # 3. 通知持久化透传 character_id / character_name 供前端直达对话
        class _NotifRedis:
            def __init__(self) -> None:
                self.hashes: dict[str, dict[str, str]] = {}
                self.zsets: dict[str, dict[str, float]] = {}
                self.sets: dict[str, set[str]] = {}
                self.kv: dict[str, str] = {}

            def pipeline(self, transaction: bool = False) -> Any:
                del transaction
                parent = self

                class _P:
                    def __init__(self) -> None:
                        self._ops: list[tuple[str, tuple[Any, ...]]] = []

                    def hset(self, key: str, field: str, value: str) -> None:
                        self._ops.append(("hset", (key, field, value)))

                    def zadd(self, key: str, mapping: dict[str, float]) -> None:
                        self._ops.append(("zadd", (key, mapping)))

                    def sadd(self, key: str, *vals: str) -> None:
                        self._ops.append(("sadd", (key, vals)))

                    def set(self, key: str, val: str) -> None:
                        self._ops.append(("set", (key, val)))

                    async def execute(self) -> list[int]:
                        for op, args in self._ops:
                            if op == "hset":
                                parent.hashes.setdefault(args[0], {})[args[1]] = args[2]
                            elif op == "zadd":
                                parent.zsets.setdefault(args[0], {}).update(args[1])
                            elif op == "sadd":
                                parent.sets.setdefault(args[0], set()).update(args[1])
                            elif op == "set":
                                parent.kv[args[0]] = args[1]
                        return [1] * len(self._ops)

                return _P()

            async def zcard(self, key: str) -> int:
                return len(self.zsets.get(key, {}))

            async def zrevrange(self, key: str, start: int, end: int) -> list[str]:
                ordered = [k for k, _ in sorted(self.zsets.get(key, {}).items(), key=lambda kv: -kv[1])]
                return ordered[start : end + 1]

            async def hmget(self, key: str, fields: list[str]) -> list[str | None]:
                bucket = self.hashes.get(key, {})
                return [bucket.get(f) for f in fields]

        notif_redis = _NotifRedis()
        monkeypatch.setattr(rt_mod, "get_redis", lambda: notif_redis)
        created = await rt_mod.create_notification(
            user_id="resident",
            notif_type="share",
            title="小艾向你分享了动态",
            content="咖啡店刚出炉抹茶蛋糕！",
            character_id=str(CHAR_ID),
            character_name="小艾",
        )
        assert created["character_id"] == str(CHAR_ID)
        assert created["character_name"] == "小艾"

        fetched = await rt_mod.fetch_notifications(notif_redis, "resident", limit=10)
        assert len(fetched) == 1
        assert fetched[0]["character_id"] == str(CHAR_ID)
        assert fetched[0]["character_name"] == "小艾"

    async def test_storage_preserves_raw_punctuation_crisis_skips_delta_cues_filter_stopwords_and_dlq(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from src.messaging.event_subscriber import (
            _STREAM_MAX_RETRIES,
            OUTBOX_DLQ_STREAM,
            DomainEventSubscriber,
        )
        from src.messaging.service import MessageService
        from src.observability.metrics import CRISIS_REFERRALS_TOTAL
        from src.security.prompt_guard import PromptGuard

        # 1. clean_for_storage 仅剥离控制/零宽字符，不污染 `< > &` 与引号；wrap_user_message 单次转义防二次转义
        guard = PromptGuard()
        stored_clean = guard.clean_for_storage('C++ & Rust < 2027, I\'m "ok"\u200b')
        assert stored_clean == 'C++ & Rust < 2027, I\'m "ok"'
        wrapped = guard.wrap_user_message(stored_clean)
        assert "&amp;amp;" not in wrapped
        assert "C++ &amp; Rust &lt; 2027" in wrapped

        # 2. CrisisGuard 命中时累加脱敏指标，且 WS 链路不调用 on_delta 避免气泡闪现割裂
        before_val = CRISIS_REFERRALS_TOTAL.labels(rule="self_harm_cn_explicit")._value.get()
        deltas: list[str] = []

        async def _capture_delta(chunk: str) -> None:
            deltas.append(chunk)

        svc = MessageService(session=cast(Any, object()), llm=cast(Any, None), prompts=cast(Any, None), redis=None)
        crisis_res = await svc.handle_user_message(
            character_id=CHAR_ID,
            user_id="u-crisis-ws",
            platform="web",
            content="我不想活了",
            on_delta=_capture_delta,
        )
        assert crisis_res["error"] == "crisis_safety_routed"
        assert deltas == []
        assert CRISIS_REFERRALS_TOTAL.labels(rule="self_harm_cn_explicit")._value.get() == before_val + 1

        # 3. _extract_memory_cues 过滤中文停用二元组，仅共享「今天/喜欢」等虚词不误报伪回忆线索
        noisy_cues = MessageService._extract_memory_cues(
            {"person_memory": "- 今天觉得喜欢散步"},
            "今天我也觉得很喜欢这样的午后呢",
        )
        assert noisy_cues == []

        # 4. DomainEventSubscriber 经 XAUTOCLAIM 认领 PEL 遗留消息，连续失败超上限转入 DLQ 并 XACK
        acked: list[str] = []
        dlq_entries: list[tuple[str, dict[str, str]]] = []
        fail_msg = (
            "1700000000000-0",
            {"event_type": "share.created", "data": '{"id":"ev-poison","payload":{}}'},
        )

        class _StreamRedis:
            async def xgroup_create(self, *args: Any, **kwargs: Any) -> bool:
                del args, kwargs
                return True

            async def xautoclaim(self, **kwargs: Any) -> tuple[str, list[Any], list[Any]]:
                del kwargs
                return ("0-0", [fail_msg], [])

            async def xadd(self, stream: str, fields: dict[str, str], **kwargs: Any) -> str:
                del kwargs
                dlq_entries.append((stream, fields))
                return "1-0"

            async def xack(self, stream: str, group: str, *ids: str) -> int:
                del stream, group
                acked.extend(ids)
                return len(ids)

        sub = DomainEventSubscriber(cast(Any, _StreamRedis()), handle_shares=True, handle_admin_commands=False)

        async def _always_fail(channel: str, raw_data: str) -> None:
            del channel, raw_data
            raise RuntimeError("boom")

        monkeypatch.setattr(sub, "handle_message", _always_fail)
        for _ in range(_STREAM_MAX_RETRIES - 1):
            await sub.reclaim_pending_once()
        assert acked == []
        assert dlq_entries == []

        # 第 _STREAM_MAX_RETRIES 次失败后写入死信流并 XACK，解除 PEL 阻塞
        await sub.reclaim_pending_once()
        assert acked == ["1700000000000-0"]
        assert len(dlq_entries) == 1
        assert dlq_entries[0][0] == OUTBOX_DLQ_STREAM
        assert dlq_entries[0][1]["source_msg_id"] == "1700000000000-0"

    async def test_notification_bounds_remote_reset_tz_sleep_defer_cache_and_eval_behavior(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from datetime import datetime

        import src.api.notifications as notif_api
        import src.memory.sleep_consolidation as sleep_mod
        import src.messaging.event_subscriber as ev_mod
        import src.runtime as rt_mod
        from src.core.clock import WORLD_TIMEZONE

        # 1. POST /notifications 强制类型白名单与长度钳制（防大载荷撑爆 Redis noeviction）
        captured_notifs: list[dict[str, Any]] = []

        async def _spy_create_notif(**kwargs: Any) -> dict[str, Any]:
            captured_notifs.append(kwargs)
            return {"id": "n-1", **kwargs, "read": False, "created_at": "2026-12-27T00:00:00+00:00"}

        monkeypatch.setattr(notif_api, "create_notification_record", _spy_create_notif)
        await notif_api.create_notification(
            {"type": "evil_custom_type", "title": "T" * 300, "content": "C" * 3000},
            {"user_id": "resident"},
        )
        assert len(captured_notifs) == 1
        assert captured_notifs[0]["notif_type"] == "system"
        assert len(captured_notifs[0]["title"]) == 120
        assert len(captured_notifs[0]["content"]) == 1000

        # 2. 拆分部署远程 world.reset_time 对无时区 ISO 字符串自动附着 WORLD_TIMEZONE
        saved_hashes: dict[str, dict[str, str]] = {}

        class _ResetRedis:
            async def delete(self, *keys: str) -> int:
                del keys
                return 1

            async def hdel(self, key: str, *fields: str) -> int:
                del key, fields
                return 1

            async def hset(self, key: str, mapping: dict[str, str] | None = None) -> int:
                saved_hashes[key] = dict(mapping or {})
                return len(mapping or {})

        class _FakeWorldEngine:
            is_leader = True
            tick_id = 88

            async def _is_still_leader(self) -> bool:
                return True

        monkeypatch.setattr(ev_mod, "get_world_engine", lambda: _FakeWorldEngine())
        sub = ev_mod.DomainEventSubscriber(cast(Any, _ResetRedis()), handle_shares=False, handle_admin_commands=True)
        ok = await sub._handle_admin_command({"command": "world.reset_time", "new_time": "2026-09-01T14:30:00"})
        assert ok is True
        assert "+08:00" in saved_hashes["world:state"]["world_time"]

        # 3. SleepConsolidationService 延后至 PG 提交后再 flush RelationGraph Redis 缓存
        events: list[str] = []
        partner_id = UUID("01964000-0000-7000-8000-0000000000cc")

        class _SleepRedis:
            async def exists(self, key: str) -> int:
                del key
                return 0

            async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
                del key, value, ex, nx
                return True

            async def delete(self, *keys: str) -> int:
                del keys
                return 1

        class _SpyRelGraph:
            def __init__(self, session: Any, redis: Any, *, defer_cache: bool = False) -> None:
                del session, redis
                self.defer_cache = defer_cache

            async def update_on_interaction(self, *args: Any, **kwargs: Any) -> None:
                del args, kwargs
                events.append("pg_relation_update")

            async def flush_cache(self) -> int:
                events.append("redis_relation_flush")
                return 2

        class _SleepMemRepo:
            def __init__(self, session: Any) -> None:
                del session

            async def get_by_character_and_time_range(self, *args: Any, **kwargs: Any) -> list[Any]:
                del args, kwargs
                return [
                    SimpleNamespace(
                        content=f"和林汐聊天-{i}",
                        related_characters=[partner_id],
                        timestamp=datetime(2026, 12, 26, 10 + i, 0, tzinfo=WORLD_TIMEZONE),
                    )
                    for i in range(3)
                ]

        class _SleepCharRepo:
            def __init__(self, session: Any) -> None:
                del session

            async def get_by_id(self, cid: UUID) -> Any:
                del cid
                return SimpleNamespace(id=partner_id, name="林汐")

        class _SleepEpSvc:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                del args, kwargs

            async def create_episode(self, *args: Any, **kwargs: Any) -> Any:
                del args, kwargs
                events.append("pg_episode_write")
                return SimpleNamespace(id=UUID(int=1))

        class _SleepLLM:
            async def chat(self, prompt: str, model: str = "utility") -> str:
                del prompt, model
                return '{"digest": "今天和林汐聊得很投缘", "partner_note": "很聊得来的朋友", "habit_rule": ""}'

        @asynccontextmanager
        async def _sleep_session() -> Any:
            yield object()
            events.append("session_exit_commit")

        monkeypatch.setattr(sleep_mod, "MemoryRepository", _SleepMemRepo)
        monkeypatch.setattr(sleep_mod, "CharacterRepository", _SleepCharRepo)
        monkeypatch.setattr(sleep_mod, "EpisodeService", _SleepEpSvc)
        monkeypatch.setattr(sleep_mod, "RelationGraph", _SpyRelGraph)
        monkeypatch.setattr(rt_mod, "get_prompts", lambda: None)

        sleep_svc = sleep_mod.SleepConsolidationService(
            session_factory=_sleep_session,
            redis=_SleepRedis(),
            llm=_SleepLLM(),
        )
        res = await sleep_svc.consolidate_character(
            CHAR_ID,
            "小艾",
            world_now=datetime(2026, 12, 26, 23, 30, tzinfo=WORLD_TIMEZONE),
        )
        assert res["consolidated"] is True
        assert events.index("pg_relation_update") < events.index("redis_relation_flush")
        # 写入会话退出提交后才刷新 Redis 缓存
        last_commit_idx = max(i for i, e in enumerate(events) if e == "session_exit_commit")
        assert last_commit_idx < events.index("redis_relation_flush")

    async def test_memory_cues_strip_timeline_prefix_and_idle_first_touch_and_compaction_race(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import src.core.idle_monitor as idle_mod
        import src.runtime as rt_mod
        import src.scheduler.loops as loops_mod
        from src.messaging.service import MessageService

        # 1. _extract_memory_cues 剥离 [YYYY-MM-DD] / [MM-DD HH:MM] 时间前缀，不稀释重叠率且不把日期漏进气泡芯片
        cues = MessageService._extract_memory_cues(
            {
                "person_memory": "- [2026-12-20] 用户非常喜欢在雨天喝乌龙茶并逛二手书店",
                "recent_experiences": "- [12-24 14:30] 下午在咖啡店偶遇林汐一起品尝手冲瑰夏",
            },
            "下雨天喝杯热乌龙茶再去二手书店逛逛最惬意啦，对了下午咖啡店的手冲瑰夏也超香！",
        )
        assert len(cues) == 2
        assert all("[2026-12-20]" not in c and "[12-24 14:30]" not in c for c in cues)

        # 2. idle_monitor 在容器刚启动 monotonic < 10.0 时首次 record_human_activity 绝不误跳过
        written_keys: list[str] = []

        class _IdleRedis:
            async def set(self, key: str, value: str) -> bool:
                del value
                written_keys.append(key)
                return True

        import time as time_mod

        monkeypatch.setattr(idle_mod, "_last_touch_monotonic", 0.0)
        monkeypatch.setattr(time_mod, "monotonic", lambda: 3.5)
        await idle_mod.record_human_activity(_IdleRedis())
        assert written_keys == [idle_mod.LAST_HUMAN_ACTIVITY_KEY]

        # 3. run_person_memory_compaction 在 LLM 期间条目被并发遗忘时放弃写回陈旧主档（防复活已忘记忆）
        entry_id = UUID("01964000-0000-7000-8000-000000000e01")
        write_execs: list[str] = []
        phase = {"step": 0}

        class _RaceCompactionSess:
            async def execute(self, stmt: Any) -> Any:
                sql = str(stmt)
                if phase["step"] == 0:
                    if "GROUP BY" in sql.upper():
                        return SimpleNamespace(all=lambda: [(CHAR_ID, "resident", 2)])
                    return SimpleNamespace(scalars=lambda: [SimpleNamespace(id=entry_id, content="用户喜欢喝美式咖啡")])
                write_execs.append(sql)
                return SimpleNamespace()

            async def scalar(self, stmt: Any) -> Any:
                sql = str(stmt)
                if phase["step"] == 0:
                    return "旧印象"
                # 写回阶段模拟：LLM 摘要期间用户点击了「忘掉」，1 条记录已失效
                assert "invalidated_at" in sql
                return 1

        @asynccontextmanager
        async def _compaction_factory() -> Any:
            yield _RaceCompactionSess()
            phase["step"] += 1

        class _CompactionLLM:
            async def chat(self, prompt: str, model: str = "utility") -> str:
                del prompt, model
                return '{"content": "用户依然喜欢喝美式咖啡"}'

        class _CompactionPrompts:
            def render(self, name: str, **_kw: Any) -> str:
                del name
                return "merge"

        monkeypatch.setattr(rt_mod, "get_llm", lambda: _CompactionLLM())
        monkeypatch.setattr(rt_mod, "get_prompts", lambda: _CompactionPrompts())
        pairs = await loops_mod.run_person_memory_compaction(session_factory=_compaction_factory)
        assert pairs == 0
        assert write_execs == []

    async def test_reset_at_history_filter_debounce_cleanup_plan_updated_at_empty_vec_state_codec_and_api_key_roles(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from datetime import UTC, datetime, timedelta

        import src.memory.person_memory_debounce as debounce_mod
        from src.auth.api_keys import APIKeyManager
        from src.core.state_codec import decode_state_value
        from src.db.repositories.plan_repo import PlanRepository
        from src.db.repositories.reflection_repo import ReflectionRepository
        from src.messaging.context_loader import CONTEXT_COMPRESS_THRESHOLD, ChatContextMixin
        from src.messaging.service import MessageService

        # 1. PlanRepository.update_plan / update_plan_scoped 显式推进 updated_at
        plan_sqls: list[str] = []

        class _PlanSess:
            async def execute(self, stmt: Any) -> Any:
                plan_sqls.append(str(stmt))
                return SimpleNamespace(rowcount=1)

            async def flush(self) -> None:
                return None

        p_repo = PlanRepository(cast(Any, _PlanSess()))
        await p_repo.update_plan(UUID(int=1), progress=50)
        assert await p_repo.update_plan_scoped(UUID(int=1), CHAR_ID, status="completed") is True
        assert len(plan_sqls) == 2 and all("updated_at" in sql for sql in plan_sqls)

        # 2. ReflectionRepository 空向量安全返回，不拼接无效 '[]'::halfvec
        r_repo = ReflectionRepository(cast(Any, SimpleNamespace()))
        assert await r_repo.find_paraphrase_duplicate(CHAR_ID, []) is False
        assert await r_repo.search_semantic(CHAR_ID, []) == []

        # 3. person_memory_debounce 异常退出时安全释放 _debounce_tasks 映射，不误删后来者
        debounce_mod._debounce_buffers.clear()
        debounce_mod._debounce_tasks.clear()

        class _BoomPMService:
            async def update_memory(self, **_kw: Any) -> None:
                raise RuntimeError("pm_boom")

        monkeypatch.setattr("src.config.settings.person_memory_debounce_seconds", 0.01)
        debounce_mod.schedule_debounced_person_memory_update(
            service=cast(Any, _BoomPMService()),
            character_id=CHAR_ID,
            character_name="林汐",
            user_id="resident",
            platform="web",
            user_message="hi",
            character_reply="hello",
        )
        await asyncio.sleep(0.05)
        assert (CHAR_ID, "resident") not in debounce_mod._debounce_tasks

        # 4. MessageService 在 conversation.context.reset_at 存在时过滤重置前旧消息不入 Prompt
        reset_time = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
        old_msg = SimpleNamespace(
            id=UUID(int=10), sender="user", content="重置前秘密", created_at=reset_time - timedelta(minutes=5)
        )
        new_msg = SimpleNamespace(
            id=UUID(int=11), sender="user", content="重置后问候", created_at=reset_time + timedelta(minutes=1)
        )
        cur_msg = SimpleNamespace(
            id=UUID(int=12), sender="user", content="你好呀", created_at=reset_time + timedelta(minutes=2)
        )
        seen_history: list[Any] = []

        class _ResetConvRepo:
            async def get_or_create(self, **_kw: Any) -> Any:
                return SimpleNamespace(
                    id=UUID(int=99),
                    user_id="resident",
                    character_id=CHAR_ID,
                    context={"reset_at": reset_time.isoformat(), "compressed_at": reset_time.isoformat()},
                )

            async def touch_last_message(self, _cid: UUID) -> None:
                return None

        class _ResetMsgRepo:
            async def add(self, **kw: Any) -> Any:
                return cur_msg if kw.get("sender") == "user" else SimpleNamespace(id=UUID(int=13))

            async def list_recent(self, **_kw: Any) -> list[Any]:
                return [old_msg, new_msg, cur_msg]

            async def list_by_conversation(self, **_kw: Any) -> list[Any]:
                return []

        class _ResetCharRepo:
            async def get_character_with_state(self, _cid: UUID) -> Any:
                return (
                    SimpleNamespace(id=CHAR_ID, name="林汐", traits={}, backstory=""),
                    SimpleNamespace(location="home"),
                )

        class _DummySess:
            async def commit(self) -> None:
                return None

        svc = MessageService(
            session=cast(Any, _DummySess()),
            llm=cast(Any, SimpleNamespace()),
            prompts=cast(Any, SimpleNamespace()),
            redis=None,
        )
        svc.conversation_repo = cast(Any, _ResetConvRepo())
        svc.message_repo = cast(Any, _ResetMsgRepo())
        svc.character_repo = cast(Any, _ResetCharRepo())

        async def _fake_build_context(**kw: Any) -> dict[str, Any]:
            seen_history.extend(kw["history"])
            return {"name": "林汐"}

        async def _fake_gen_reply(**_kw: Any) -> tuple[str, int, float, str | None]:
            return ("你好，很高兴认识你！", 10, 0.0, None)

        monkeypatch.setattr(svc, "_build_context", _fake_build_context)
        monkeypatch.setattr(svc, "_generate_reply", _fake_gen_reply)
        await svc.handle_user_message(CHAR_ID, "resident", "web", "你好呀", incognito=True)
        assert [m.content for m in seen_history] == ["重置后问候"]

        # 5. ChatContextMixin._maybe_compress_context 兼容 naive/aware 时间比较，且全无痕分支守卫并发重置
        touched: list[UUID] = []
        updated_ctxs: list[dict[str, Any]] = []

        async def _touch_msg(cid: UUID) -> None:
            touched.append(cid)

        async def _update_ctx(**kw: Any) -> None:
            updated_ctxs.append(kw["context"])

        class _CompressHost(ChatContextMixin):
            def __init__(self) -> None:
                self.session = cast(Any, _DummySess())
                self.llm = cast(Any, SimpleNamespace())
                self.prompts = cast(Any, SimpleNamespace())
                self.redis = None
                self.conversation_repo = cast(
                    Any,
                    SimpleNamespace(
                        get_by_id=lambda _id: async_val(
                            SimpleNamespace(context={"compressed_at": (reset_time + timedelta(hours=1)).isoformat()})
                        ),
                        touch_last_message=_touch_msg,
                        update_context=_update_ctx,
                    ),
                )
                self.message_repo = cast(
                    Any,
                    SimpleNamespace(
                        list_by_conversation=lambda **_kw: async_val(
                            [
                                SimpleNamespace(
                                    sender="user",
                                    content="无痕内容",
                                    extra_data={"incognito": True},
                                    created_at=reset_time + timedelta(seconds=i),
                                )
                                for i in range(1, CONTEXT_COMPRESS_THRESHOLD + 2)
                            ]
                        )
                    ),
                )

        conv_naive_wm = SimpleNamespace(
            id=UUID(int=77),
            context={"compressed_at": (reset_time - timedelta(minutes=1)).replace(tzinfo=None).isoformat()},
        )
        await _CompressHost()._maybe_compress_context(cast(Any, conv_naive_wm), cast(Any, SimpleNamespace(name="林汐")))
        assert updated_ctxs == [] and touched == [UUID(int=77)]

        # 6. state_codec 拦截非字典 JSON 损坏值 + APIKeyManager 兼容 bytearray 与角色白名单归一化
        assert decode_state_value("inventory", "null") == {}
        assert decode_state_value("inventory", "123") == {}
        assert decode_state_value("current_action", '"not-a-dict"') is None
        assert decode_state_value("current_action", "null") is None

        km = APIKeyManager()
        bad_role_key = km.generate_key("u1", role="SUPERADMIN")
        assert (km.validate_key(bad_role_key) or {})["role"] == "viewer"

        class _BytearrayKeyRedis:
            async def hget(self, _k: str, _f: str) -> bytearray:
                return bytearray(json.dumps({"user_id": "bot", "role": "ADMIN"}).encode("utf-8"))

        validated = await km.validate_key_async("sk-remote", redis=_BytearrayKeyRedis())
        assert validated is not None and validated["role"] == "admin"

    async def test_cors_order_role_norm_tool_timeout_llm_redis_fault_media_debounce_social_savepoint(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import asyncio
        import inspect

        from fastapi.middleware.cors import CORSMiddleware
        from starlette.requests import Request

        import src.api.tools as tools_api
        import src.core.character.social as social_mod
        import src.llm.client as llm_mod
        import src.main as main_mod
        import src.memory.person_memory_debounce as debounce_mod
        from src.auth.jwt_handler import create_token
        from src.auth.middleware import AuthMiddleware, _normalize_role, auth_dependency
        from src.config import settings as app_settings
        from src.core.character.social import SocialMixin
        from src.llm.client import LLMClient, _cost_reserved
        from src.tools.registry import TOOL_REGISTRY

        # 1. main.py 中间件顺序：AuthMiddleware 先注册，CORSMiddleware 后注册位于最外层（user_middleware 索引更靠前）
        main_src = inspect.getsource(main_mod)
        assert main_src.index("app.add_middleware(AuthMiddleware)") < main_src.index("CORSMiddleware,")
        mw_classes: list[Any] = [m.cls for m in main_mod.app.user_middleware]
        assert AuthMiddleware in mw_classes
        if CORSMiddleware in mw_classes:
            assert mw_classes.index(CORSMiddleware) < mw_classes.index(AuthMiddleware)

        # 2. AuthMiddleware 放行 OPTIONS 预检且 _normalize_role / auth_dependency 大小写与白名单归一化
        passed = False

        async def _down(_scope: Any, _recv: Any, _send: Any) -> None:
            nonlocal passed
            passed = True

        async def _noop_recv() -> dict[str, Any]:
            return {"type": "http.request"}

        async def _noop_send(_msg: Any) -> None:
            return None

        await AuthMiddleware(_down)(
            {"type": "http", "path": "/api/v1/characters", "method": "OPTIONS", "headers": []},
            _noop_recv,
            _noop_send,
        )
        assert passed is True
        assert _normalize_role("ADMIN") == "admin"
        assert _normalize_role("SuperRoot") == "viewer"

        tok_upper = create_token("alice", claims={"role": "OPERATOR"})
        req = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/api/v1/auth/me",
                "headers": [(b"authorization", f"Bearer {tok_upper}".encode())],
                "query_string": b"",
            }
        )
        principal = await auth_dependency(req)
        assert principal["role"] == "operator"

        monkeypatch.setattr(app_settings, "api_key", "static-test-key")
        monkeypatch.setattr(app_settings, "api_key_role", "ADMIN")
        req_key = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/api/v1/auth/me",
                "headers": [(b"x-api-key", b"static-test-key")],
                "query_string": b"",
            }
        )
        principal_key = await auth_dependency(req_key)
        assert principal_key["role"] == "admin"

        # 3. api/tools.py invoke_tool 超时保护返回结构化错误而非无限挂起
        async def _slow_tool() -> dict[str, Any]:
            await asyncio.sleep(5)
            return {"ok": True}

        monkeypatch.setitem(
            TOOL_REGISTRY,
            "test.slow_tool",
            {
                "func": _slow_tool,
                "description": "slow",
                "llm_params": {},
                "required_params": [],
                "injected_params": {},
                "state_mutating": False,
            },
        )
        monkeypatch.setattr(app_settings, "tool_timeout_seconds", 0.05)
        timeout_res = await tools_api.invoke_tool("test.slow_tool", user={"user_id": "admin", "role": "admin"})
        assert timeout_res["success"] is False and "超时" in str(timeout_res["error"])

        # 4. LLMClient 预算/熔断 Redis 瞬断仅告警不丢弃已付费回复且正确清空 _cost_reserved
        class _BrokenBreaker:
            async def can_execute(self) -> bool:
                return True

            async def record_success(self) -> None:
                raise RuntimeError("redis_down")

            async def record_failure(self) -> None:
                raise RuntimeError("redis_down")

        class _BrokenBudget:
            async def check_budget(self) -> dict[str, Any]:
                return {"exceeded": False, "spent": 0.0, "limit": 10.0, "remaining": 10.0}

            async def settle(self, *_a: Any, **_kw: Any) -> None:
                raise RuntimeError("redis_down")

            async def release(self, *_a: Any, **_kw: Any) -> None:
                raise RuntimeError("redis_down")

        client = object.__new__(LLMClient)
        monkeypatch.setattr(llm_mod, "get_circuit_breaker", lambda _cap="chat": _BrokenBreaker())
        monkeypatch.setattr(client, "_get_budget_manager", lambda: _BrokenBudget())
        _cost_reserved.set((0.05, "2026-12-29"))
        await client._record_cost_control_success(100, 0.01, capability="chat")
        assert _cost_reserved.get() == (0.0, None)

        _cost_reserved.set((0.05, "2026-12-29"))
        await client._record_cost_control_failure(capability="chat")
        assert _cost_reserved.get() == (0.0, None)

        _cost_reserved.set((0.08, "2026-12-29"))
        await client._check_cost_control(essential=True)
        assert _cost_reserved.get() == (0.0, None)

        # 5. MediaGenerationMixin 收到非 dict JSON 响应抛 ValueError / RuntimeError 而非 AttributeError
        class _ListJsonResp:
            def raise_for_status(self) -> None:
                return None

            def json(self) -> Any:
                return ["unexpected-list"]

        class _FakeMediaHttp:
            async def post(self, *_a: Any, **_kw: Any) -> _ListJsonResp:
                return _ListJsonResp()

            async def get(self, *_a: Any, **_kw: Any) -> _ListJsonResp:
                return _ListJsonResp()

        monkeypatch.setattr(client, "_get_http_client", lambda: async_val(_FakeMediaHttp()))
        monkeypatch.setattr(client, "_check_cost_control", lambda **_kw: async_val(None))
        with pytest.raises(ValueError, match="video_task_invalid_payload"):
            await client.generate_video("test prompt")

        monkeypatch.setattr(app_settings, "media_video_max_polls", 1)
        monkeypatch.setattr(app_settings, "media_video_poll_interval", 0.0)
        with pytest.raises(RuntimeError, match="video_poll_invalid_payload"):
            await client._poll_video_result("https://api.example.com", "vid-1")

        # 6. person_memory_debounce 达到字符硬上限时跳过长延迟立即刷盘
        flushed_payloads: list[str] = []

        class _FlushSvc:
            async def update_memory(self, **kw: Any) -> None:
                flushed_payloads.append(str(kw["user_message"]))

        cid_db = UUID("01964000-0000-7000-8000-000000000321")
        debounce_mod.cancel_pending_person_memory_debounce(cid_db, "u-fast")
        task = debounce_mod.schedule_debounced_person_memory_update(
            service=cast(Any, _FlushSvc()),
            character_id=cid_db,
            character_name="林汐",
            user_id="u-fast",
            platform="web",
            user_message="长消息内容" * 160,
            character_reply="好呀",
            debounce_seconds=60.0,
        )
        await asyncio.wait_for(task, timeout=1.0)
        assert len(flushed_payloads) == 1

        # 7. SocialMixin 累加 last_relation_delta 并用 savepoint 隔离 CharacterFactService 异常
        from src.actions import DecisionResult

        cid_a = UUID("01964000-0000-7000-8000-000000000401")
        cid_b = UUID("01964000-0000-7000-8000-000000000402")
        nested_entered = 0

        class _SavepointRelSession:
            async def commit(self) -> None:
                return None

            @asynccontextmanager
            async def begin_nested(self) -> Any:
                nonlocal nested_entered
                nested_entered += 1
                yield self

        @asynccontextmanager
        async def _social_sess() -> Any:
            yield _SavepointRelSession()

        class _SocialRedis:
            async def hgetall(self, _k: str) -> dict[bytes, bytes]:
                return {b"location": b'"cafe"', b"mood": b'"happy"'}

            async def set(self, *_a: Any, **_kw: Any) -> bool:
                return True

            async def eval(self, *_a: Any) -> int:
                return 1

        class _SocialGraph:
            def __init__(self, _s: Any, _r: Any, defer_cache: bool = False) -> None:
                self.defer_cache = defer_cache

            async def get_relation(self, _a: UUID, _b: UUID) -> Any:
                return SimpleNamespace(relationship_type="friend", strength=50)

            async def update_on_interaction(self, *_a: Any, **_kw: Any) -> tuple[Any, Any]:
                snap = SimpleNamespace(relationship_type="friend", strength=55)
                return snap, snap

            async def flush_cache(self) -> int:
                return 2

        class _SocialCharRepo:
            def __init__(self, _s: Any) -> None:
                pass

            async def get_character_with_state(self, _cid: UUID) -> tuple[Any, Any]:
                return (
                    SimpleNamespace(id=cid_b, name="小春", traits={}, backstory=""),
                    SimpleNamespace(location="cafe", mood="calm"),
                )

        class _SocialMemRepo:
            def __init__(self, _s: Any) -> None:
                pass

            async def search_shared_with(self, *_a: Any, **_kw: Any) -> list[Any]:
                return []

        class _SocialEpSvc:
            def __init__(self, *_a: Any, **_kw: Any) -> None:
                pass

            async def create_episode(self, *_a: Any, **_kw: Any) -> None:
                return None

        class _ExplodingFactSvc:
            def __init__(self, _s: Any) -> None:
                pass

            async def upsert_fact(self, *_a: Any, **_kw: Any) -> None:
                raise RuntimeError("fact_table_error")

        class _HostSocial(SocialMixin):
            def __init__(self) -> None:
                self.redis = cast(Any, _SocialRedis())
                self.llm = cast(Any, SimpleNamespace())
                self.prompts = cast(Any, SimpleNamespace())

            async def _generate_chat_turn(self, **_kw: Any) -> str:
                return "今天咖啡店的拿铁真香！"

            async def _assess_chat_quality(self, **_kw: Any) -> tuple[int, int, str | None, str | None]:
                return (4, 3, "很聊得来", "很亲切")

        monkeypatch.setattr(social_mod.db, "session", _social_sess)
        monkeypatch.setattr(social_mod, "CharacterRepository", _SocialCharRepo)
        monkeypatch.setattr(social_mod, "RelationGraph", _SocialGraph)
        monkeypatch.setattr(social_mod, "MemoryRepository", _SocialMemRepo)
        monkeypatch.setattr(social_mod, "EpisodeService", _SocialEpSvc)
        monkeypatch.setattr("src.memory.fact_ledger_service.CharacterFactService", _ExplodingFactSvc)
        monkeypatch.setattr(app_settings, "chat_with_max_rounds", 1)

        s_ctx: dict[str, Any] = {
            "character": SimpleNamespace(id=cid_a, name="林汐", traits={}, backstory=""),
            "state": {"location": "cafe", "mood": "calm"},
            "world": {"world_time": "2026-12-29T10:00:00+08:00", "weather": "sunny"},
            "nearby_characters": [{"id": str(cid_b), "name": "小春"}],
            "last_relation_delta": 6,
        }
        transcript = await _HostSocial()._handle_character_chat(
            cid_a,
            DecisionResult(action="chat_with", reason="打招呼", params={"target_character_id": str(cid_b)}),
            s_ctx,
        )
        assert transcript is not None and s_ctx["last_relation_delta"] == 10 and nested_entered == 1

    async def test_onebot_failover_early_dedup_event_queue_bytes_social_conv_and_world_pack_validator(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from fastapi import WebSocketDisconnect
        from starlette.websockets import WebSocketState

        import scripts.validate_world_pack as vwp_mod
        import src.adapters.onebot as onebot_mod
        from src.adapters.onebot import OneBotAdapter
        from src.config import settings as app_settings
        from src.core.world.evolutions.event_evolution import _load_festival_calendar
        from src.memory.social_conversation import SocialConversation
        from src.messaging.event_queue import EventQueue

        # 1. OneBot _send_with_failover 捕获 WebSocketDisconnect 与 OSError 并故障转移至健康连接
        adapter = OneBotAdapter()
        sent_frames: list[str] = []

        class _BrokenDisconnectWs:
            client_state = WebSocketState.CONNECTED

            async def send_text(self, _data: str) -> None:
                raise WebSocketDisconnect(code=1006)

        class _BrokenOsWs:
            client_state = WebSocketState.CONNECTED

            async def send_text(self, _data: str) -> None:
                raise ConnectionResetError("peer reset")

        class _HealthyWs:
            client_state = WebSocketState.CONNECTED

            async def send_text(self, data: str) -> None:
                sent_frames.append(data)

        ws_disc = _BrokenDisconnectWs()
        ws_os = _BrokenOsWs()
        ws_ok = _HealthyWs()
        adapter._connections = {cast(Any, ws_disc), cast(Any, ws_os), cast(Any, ws_ok)}
        await adapter._send_with_failover(cast(Any, ws_disc), lambda: {"action": "send_private_msg"})
        assert len(sent_frames) == 1
        assert cast(Any, ws_disc) not in adapter._connections
        assert cast(Any, ws_ok) in adapter._connections

        # stop() 同步清理 _last_heartbeat 与 _conn_self_id
        adapter._last_heartbeat[cast(Any, ws_ok)] = 1.0
        adapter._conn_self_id[cast(Any, ws_ok)] = "10001"
        await adapter.stop()
        assert adapter._last_heartbeat == {} and adapter._conn_self_id == {}

        # 2. _get_group_character_map 拦截非 dict JSON + _is_already_replied 在 LLM 前早退 + _release_reply_slot 容错
        monkeypatch.setattr(onebot_mod, "_group_map_cache", None)
        monkeypatch.setattr(app_settings, "onebot_group_character_map", '["not-a-dict"]')
        assert onebot_mod._get_group_character_map() == {}

        class _DedupRedis:
            async def eval(self, *_a: Any, **_kw: Any) -> int:
                return 1

            async def exists(self, _k: str) -> int:
                return 1

            async def delete(self, _k: str) -> None:
                raise RuntimeError("redis_down")

        cid_ob = UUID("01964000-0000-7000-8000-000000000505")
        monkeypatch.setattr(onebot_mod, "_resolve_character_id", lambda *_a, **_kw: cid_ob)
        monkeypatch.setattr(
            onebot_mod, "_get_llm_globals", lambda: (SimpleNamespace(), SimpleNamespace(), _DedupRedis())
        )
        monkeypatch.setattr("src.runtime.get_redis", lambda: _DedupRedis())
        msg_svc_called = False

        def _should_not_call_msg_svc(*_a: Any, **_kw: Any) -> Any:
            nonlocal msg_svc_called
            msg_svc_called = True
            raise AssertionError("should have short-circuited before MessageService")

        monkeypatch.setattr(onebot_mod, "MessageService", _should_not_call_msg_svc)
        await adapter._handle_message_event(
            {
                "post_type": "message",
                "message_type": "private",
                "user_id": 999,
                "self_id": 10001,
                "message_id": "dup-msg-1",
                "raw_message": "你好呀",
            },
            cast(Any, ws_ok),
        )
        assert msg_svc_called is False
        await adapter._release_reply_slot("10001", cid_ob, "dup-msg-1")

        # 3. EventQueue.enqueue 兼容 bytes 条目 ID
        class _BytesXaddRedis:
            async def xadd(self, *_a: Any, **_kw: Any) -> bytes:
                return b"1735430000000-0"

        eq = EventQueue(cast(Any, _BytesXaddRedis()))
        entry_id = await eq.enqueue({"post_type": "message"})
        assert entry_id == "1735430000000-0"

        # 4. SocialConversation.from_redis 容忍空串与引号数值
        sc = SocialConversation.from_redis(
            {"id": "c1", "char_a": "a", "char_b": "b", "turn_count": '"3"', "last_turn_at": ""}
        )
        assert sc.turn_count == 3 and sc.last_turn_at == 0.0

        # 5. _load_festival_calendar 显式校验日期越界（不依赖 assert）
        bad_events = tmp_path / "events.yaml"
        bad_events.write_text('events:\n  - id: bad\n    name: 越界节\n    date: "13-40"\n', encoding="utf-8")
        with pytest.raises(ValueError, match="date 非法"):
            _load_festival_calendar(bad_events)

        # 6. validate_world_pack 通过内置 configs/ 且对错误配置不产生重复报错
        builtin_report = vwp_mod.validate_world_pack()
        assert builtin_report.ok, builtin_report.errors
        assert builtin_report.stats.get("festivals", 0) >= 1

        bad_pack = tmp_path / "pack"
        bad_pack.mkdir()
        (bad_pack / "scenes.yaml").write_text(
            "scenes:\n  - id: home\n    name: 家\n    type: indoor\n    open_hours: [0, 24]\n    capacity: 10\n",
            encoding="utf-8",
        )
        (bad_pack / "world-map.yaml").write_text("adjacency:\n  home: {}\n", encoding="utf-8")
        (bad_pack / "actions.yaml").write_text(
            "actions:\n  - id: a1\n    name: 测试\n    category: life\n    scene_tags: [missing_tag]\n",
            encoding="utf-8",
        )
        (bad_pack / "resources.yaml").write_text("goods: []\n", encoding="utf-8")
        (bad_pack / "prompts").mkdir()
        (bad_pack / "characters").mkdir()
        (bad_pack / "characters" / "c1.yml").write_text(
            "name: 测试角色\nage: 18\noccupation: 学生\nbackstory: 测试\ninitial_state:\n  location: home\n",
            encoding="utf-8",
        )
        (bad_pack / "seed_lore.yaml").write_text(
            "diaries:\n  - character: 不存在的角色\n    title: t\n    content: c\n",
            encoding="utf-8",
        )
        bad_report = vwp_mod.validate_world_pack(bad_pack)
        assert bad_report.stats.get("characters") == 1
        assert sum(1 for e in bad_report.errors if "missing_tag" in e) == 1
        assert sum(1 for e in bad_report.errors if "不存在的角色" in e) == 1

    async def test_retention_compression_llm_none_guard_reset_time_validate_weather_unquote_notif_non_dict(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import src.messaging.event_subscriber as sub_mod
        import src.runtime as runtime_mod
        from src.config import settings as app_settings
        from src.core.world.engine import collect_changed_events
        from src.llm.fallback import ModelSourcePool, invoke_with_fallback
        from src.messaging.event_subscriber import DomainEventSubscriber
        from src.messaging.share_preferences import should_suppress_share
        from src.runtime import fetch_notifications
        from src.scheduler.retention import run_memory_retention_cycle

        # 1. 启用压缩归档且 LLM 未就绪时跳过本轮清理，绝不未压缩先删除
        monkeypatch.setattr(app_settings, "memory_retention_enabled", True)
        monkeypatch.setattr(app_settings, "memory_compression_enabled", True)
        monkeypatch.setattr(runtime_mod, "get_llm", lambda: None)
        db_touched = False

        @asynccontextmanager
        async def _must_not_touch_db() -> Any:
            nonlocal db_touched
            db_touched = True
            yield SimpleNamespace()

        archived, deleted = await run_memory_retention_cycle(_must_not_touch_db)
        assert (archived, deleted) == (0, 0) and db_touched is False

        # 2. world.reset_time 收到非法时间字符串时在清理 Redis 前直接拒绝，不破坏现役时钟
        redis_mutated = False

        class _GuardRedis:
            async def delete(self, *_a: Any) -> int:
                nonlocal redis_mutated
                redis_mutated = True
                return 1

            async def hdel(self, *_a: Any) -> int:
                nonlocal redis_mutated
                redis_mutated = True
                return 1

            async def hset(self, *_a: Any, **_kw: Any) -> int:
                nonlocal redis_mutated
                redis_mutated = True
                return 1

        class _LeaderEngine:
            is_leader = True
            tick_id = 42

            async def _is_still_leader(self) -> bool:
                return True

        monkeypatch.setattr(sub_mod, "get_world_engine", lambda: _LeaderEngine())
        sub = DomainEventSubscriber(cast(Any, _GuardRedis()), handle_shares=False, handle_admin_commands=True)
        ok = await sub._handle_admin_command({"command": "world.reset_time", "new_time": "not-a-valid-time"})
        assert ok is False and redis_mutated is False

        # 3. collect_changed_events 剥离字符串 weather 的 JSON 引号包裹
        events, baseline = collect_changed_events(
            {"time": {}, "weather": '"rainy"', "scenes": {}, "resources": {}, "events": {}},
            {"time": "", "weather": "sunny", "_scenes_json": "", "_resources_json": ""},
            tick_id=10,
        )
        assert len(events) == 1 and events[0].payload == {"weather": "rainy"} and baseline["weather"] == "rainy"

        # 4. should_suppress_share 兼容带引号的连续忽略计数
        class _QuotedIgnoredRedis:
            async def get(self, key: str) -> bytes | None:
                if "share_ignored" in key:
                    return b'"5"'
                return None

        monkeypatch.setattr(app_settings, "share_adaptive_max_ignored", 3)
        suppressed, reason = await should_suppress_share(_QuotedIgnoredRedis(), "u1", "c1")
        assert suppressed is True and reason == "adaptive_backoff"

        # 5. fetch_notifications 跳过损坏的非字典 JSON 条目而不抛 AttributeError
        class _CorruptNotifRedis:
            async def zrevrange(self, *_a: Any, **_kw: Any) -> list[bytes]:
                return [b"n1", b"n2"]

            async def hmget(self, *_a: Any, **_kw: Any) -> list[str]:
                return ['["not-a-dict"]', json.dumps({"id": "n2", "title": "正常通知", "read": False})]

        notifs = await fetch_notifications(_CorruptNotifRedis(), "u1", limit=10)
        assert len(notifs) == 1 and notifs[0]["id"] == "n2"

        # 6. invoke_with_fallback 候选为空时显式抛 RuntimeError（不依赖 assert）
        pool = ModelSourcePool(api_key="k", base_url="https://example.com/v1", model="m", fallback_sources="[]")
        monkeypatch.setattr(pool, "ordered_candidates", lambda: [])
        with pytest.raises(RuntimeError, match="No LLM model sources available"):
            await invoke_with_fallback(pool, lambda _c: async_val("ok"))

    async def test_api_messages_memory_admin_status_batch_import_and_story_stock_hardening(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import src.api.admin as admin_mod
        import src.api.admin_characters as admin_chars_mod
        import src.api.memory as memory_api
        import src.api.messages as messages_api
        import src.api.town as town_api
        from src.core.world.story_director import restore_story_stock, try_consume_story_stock
        from src.db.session import db as app_db

        # 1. send_message / send_message_stream 拒绝仅含空白字符的 user_id
        with pytest.raises(HTTPException) as exc_send:
            await messages_api.send_message(
                principal={"user_id": "static", "auth_method": "api_key", "role": "admin"},
                character_id=str(CHAR_ID),
                user_id="   ",
                content="hi",
            )
        assert exc_send.value.status_code == 400

        with pytest.raises(HTTPException) as exc_stream:
            await messages_api.send_message_stream(
                principal={"user_id": "static", "auth_method": "api_key", "role": "admin"},
                character_id=str(CHAR_ID),
                user_id="   ",
                content="hi",
            )
        assert exc_stream.value.status_code == 400

        # 2. get_message_stats 子查询异常由 savepoint 隔离，不毒化后续查询与外层会话
        nested_count = 0

        class _StatsSession:
            def __init__(self) -> None:
                self.calls = 0

            @asynccontextmanager
            async def begin_nested(self) -> Any:
                nonlocal nested_count
                nested_count += 1
                yield self

            async def execute(self, *_a: Any, **_kw: Any) -> Any:
                self.calls += 1
                if self.calls == 1:
                    return SimpleNamespace(
                        one=lambda: SimpleNamespace(total_messages=3, total_tokens=120, total_cost=0.01)
                    )
                if self.calls == 2:
                    raise RuntimeError("by_char_sql_error")
                return [SimpleNamespace(date="2026-12-29", messages=3, tokens=120, cost=0.01)]

        @asynccontextmanager
        async def _stats_sess() -> Any:
            yield _StatsSession()

        monkeypatch.setattr(app_db, "session", _stats_sess)
        stats_res = await messages_api.get_message_stats(_user={"user_id": "admin", "role": "admin"})
        assert stats_res["total_messages"] == 3
        assert stats_res["by_character"] == {}
        assert "2026-12-29" in stats_res["by_day"]
        assert nested_count == 2

        # 3. memory API _resolve_target_user_id 对空白 user_id 回退至当前登录主体
        assert memory_api._resolve_target_user_id("   ", {"user_id": "alice"}) == "alice"
        assert memory_api._resolve_target_user_id(" bob ", {"user_id": "alice"}) == "bob"
        with pytest.raises(HTTPException) as exc_pm:
            await memory_api.get_person_memory(
                character_id=str(CHAR_ID),
                user={"user_id": "admin", "role": "admin", "auth_method": "jwt"},
                user_id="   ",
            )
        assert exc_pm.value.status_code == 400

        # 4. get_admin_status 在 Redis ping 失败时真实上报 disconnected 而非误报 connected
        class _DeadRedis:
            async def ping(self) -> None:
                raise ConnectionError("redis_unreachable")

        monkeypatch.setattr(admin_mod, "get_redis", lambda: _DeadRedis())
        monkeypatch.setattr(admin_mod, "get_world_engine", lambda: None)
        monkeypatch.setattr(admin_mod, "get_character_engine", lambda: None)
        admin_status = await admin_mod.get_admin_status(user={"user_id": "admin", "role": "admin"})
        assert admin_status["redis"] == "disconnected"

        # 5. import_characters_batch 失败条目返回 failed 计数与 errors 明细
        class _FailImporter:
            def __init__(self, _s: Any, _r: Any) -> None:
                pass

            async def import_from_dict(self, _d: Any) -> Any:
                raise ValueError("missing required field")

        class _NoopBatchSession:
            @asynccontextmanager
            async def begin_nested(self) -> Any:
                yield self

        @asynccontextmanager
        async def _batch_sess() -> Any:
            yield _NoopBatchSession()

        class _NoopCharRepo:
            def __init__(self, _s: Any) -> None:
                pass

            async def get_by_name(self, _name: str) -> Any:
                return None

        monkeypatch.setattr(admin_mod, "get_redis", lambda: SimpleNamespace())
        monkeypatch.setattr(admin_mod.db, "session", _batch_sess)
        monkeypatch.setattr(admin_mod, "CharacterRepository", _NoopCharRepo)
        monkeypatch.setattr(admin_mod, "CharacterImporter", _FailImporter)
        batch_res = await admin_chars_mod.import_characters_batch(
            payload={"yaml": "name: 坏角色\n"},
            user={"user_id": "admin", "role": "admin"},
        )
        assert batch_res["total"] == 0 and batch_res["failed"] == 1 and len(batch_res["errors"]) == 1

        # 6. story_director 无 eval 回退路径容忍损坏的非整型库存值
        class _CorruptStockRedis:
            async def get(self, _k: str) -> bytes:
                return b"not-an-int"

            async def set(self, _k: str, _v: str) -> None:
                return None

        ok_consume, left_consume = await try_consume_story_stock(_CorruptStockRedis(), "ev-1", 1)
        assert (ok_consume, left_consume) == (False, 0)
        assert await restore_story_stock(_CorruptStockRedis(), "ev-1", 1) is None

        # 7. town.py get_town_map 内部 recent_social 查询异常经 savepoint 隔离不导致 500
        map_nested = 0

        class _MapSession:
            def __init__(self) -> None:
                self.calls = 0

            @asynccontextmanager
            async def begin_nested(self) -> Any:
                nonlocal map_nested
                map_nested += 1
                yield self

            async def execute(self, *_a: Any, **_kw: Any) -> Any:
                self.calls += 1
                if self.calls == 1:
                    return SimpleNamespace(all=lambda: [])
                raise RuntimeError("action_records_partition_error")

        @asynccontextmanager
        async def _map_sess() -> Any:
            yield _MapSession()

        class _MinLoader:
            def get_all_scenes(self) -> dict[str, Any]:
                return {}

            def get_neighbors(self, _sid: str) -> dict[str, int]:
                return {}

        monkeypatch.setattr(town_api, "get_scene_loader", lambda: _MinLoader())
        monkeypatch.setattr(town_api, "get_redis", lambda: None)
        monkeypatch.setattr(town_api.db, "session", _map_sess)
        map_out = await town_api.get_town_map()
        assert map_out["total_characters"] == 0 and map_nested == 1

    async def test_memory_repo_empty_vec_receive_alerts_malformed_move_repair_stats_end_date_keepsake_and_map_validator(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from datetime import timedelta

        import src.api.characters as chars_api
        import src.api.memory as mem_api
        import src.api.messages as msg_api
        import src.api.system as sys_api
        from src.config import settings as app_settings
        from src.db.repositories.memory_repo import MemoryRepository
        from src.modules.town.loader import SceneLoader

        # 1. MemoryRepository 空向量早退保护，不触发 pgvector 0 维 SQL 报错
        class _MustNotQuerySession:
            async def connection(self) -> Any:
                raise AssertionError("empty vector should return before touching DB connection")

        mrepo = MemoryRepository(cast(Any, _MustNotQuerySession()))
        assert await mrepo.find_paraphrase_duplicate(CHAR_ID, [], datetime.now(UTC)) is False
        assert await mrepo.search_hybrid(CHAR_ID, [], top_k=5) == []
        assert await mrepo.search_hybrid_global([], top_k=5, allow_cross_character=True) == []

        # 2. receive_alerts 面对非列表 alerts / 非字典 alert、labels、annotations 不抛 500
        monkeypatch.setattr(app_settings, "alert_webhook_token", "hook-secret")

        class _MalformedAlertReq:
            headers = {"Authorization": "Bearer hook-secret"}

            def __init__(self, body: Any) -> None:
                self._body = body

            async def json(self) -> Any:
                return self._body

        for bad_payload in (
            {"alerts": None},
            {"alerts": "not-a-list"},
            {"alerts": ["bad-item", {"status": "firing", "labels": None, "annotations": []}]},
        ):
            resp = await sys_api.receive_alerts(cast(Any, _MalformedAlertReq(bad_payload)))
            assert resp.status_code == 204

        # 3. move_character 在 PG 已提交但 fenced_state_write 返回 False 时自动入队 request_character_repair
        repaired_ids: list[Any] = []

        class _MoveRedis:
            async def hgetall(self, key: str) -> dict[str, str]:
                if key == "world:state":
                    return {"world_time": "2026-12-29T10:00:00+08:00"}
                return {"location": "home"}

            async def set(self, *_a: Any, **_kw: Any) -> bool:
                return True

            async def eval(self, script: str, *_a: Any) -> int:
                # fenced_state_write 返回 0（失锁），release_lock 返回 1
                return 0 if "HSET" in script else 1

        class _MoveSys:
            async def calculate_move(self, *_a: Any, **_kw: Any) -> Any:
                return SimpleNamespace(success=True, path=["home", "cafe"], total_minutes=8, reason=None)

        class _FakeActionRepo:
            def __init__(self, _s: Any) -> None:
                pass

            async def add(self, _obj: Any) -> None:
                return None

        class _FakeCharRepo:
            def __init__(self, _s: Any) -> None:
                pass

            async def update_state_cas(self, *_a: Any, **_kw: Any) -> bool:
                return True

        @asynccontextmanager
        async def _noop_db_sess() -> Any:
            yield SimpleNamespace()

        async def _record_repair(_r: Any, cid: Any) -> None:
            repaired_ids.append(cid)

        monkeypatch.setattr(chars_api, "get_movement_system", lambda: _MoveSys())
        monkeypatch.setattr(chars_api, "get_redis", lambda: _MoveRedis())
        monkeypatch.setattr(chars_api, "ActionRepository", _FakeActionRepo)
        monkeypatch.setattr(chars_api, "CharacterRepository", _FakeCharRepo)
        monkeypatch.setattr("src.api.characters.db.session", _noop_db_sess)
        monkeypatch.setattr("src.core.reconcile.request_character_repair", _record_repair)
        with pytest.raises(HTTPException) as move_exc:
            await chars_api.move_character(str(CHAR_ID), to_scene="cafe", _user={"user_id": "admin", "role": "admin"})
        assert move_exc.value.status_code == 409 and repaired_ids == [CHAR_ID]

        # 4. get_message_stats 对纯日期 end_date（YYYY-MM-DD）按次日零点严格小于过滤，包含当日全天
        captured_sqls: list[str] = []

        class _StatsResult:
            def one(self) -> Any:
                return SimpleNamespace(total_messages=0, total_tokens=0, total_cost=0.0)

            def __iter__(self) -> Any:
                return iter([])

        class _StatsSession:
            async def execute(self, stmt: Any) -> _StatsResult:
                compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
                captured_sqls.append(compiled)
                return _StatsResult()

        @asynccontextmanager
        async def _stats_sess() -> Any:
            yield _StatsSession()

        monkeypatch.setattr("src.api.messages.db.session", _stats_sess)
        await msg_api.get_message_stats(
            _user={"user_id": "admin", "role": "admin"},
            start_date="2026-12-28",
            end_date="2026-12-29",
        )
        assert captured_sqls and "2026-12-30" in captured_sqls[0] and "< '2026-12-30" in captured_sqls[0]

        # 5. export_character_keepsake 放宽拉取窗口以便过滤无痕消息后仍保留常规消息摘录
        seen_fetch_limits: list[int] = []

        class _KeepsakeCharRepo:
            def __init__(self, _s: Any) -> None:
                pass

            async def get_by_id(self, _cid: UUID) -> Any:
                return SimpleNamespace(id=CHAR_ID, name="林汐", occupation="咖啡师", traits={})

        class _KeepsakeConvRepo:
            def __init__(self, _s: Any) -> None:
                pass

            async def list_by_user_and_character(self, *_a: Any, **_kw: Any) -> list[Any]:
                return [SimpleNamespace(id=UUID(int=9), user_id="u1")]

        class _KeepsakeMsgRepo:
            def __init__(self, _s: Any) -> None:
                pass

            async def list_by_conversation(self, _conv_id: UUID, limit: int = 50, **_kw: Any) -> list[Any]:
                seen_fetch_limits.append(limit)
                now_dt = datetime.now(UTC)
                return [
                    SimpleNamespace(
                        id=UUID(int=1),
                        sender="user",
                        content="私密无痕",
                        created_at=now_dt,
                        extra_data={"incognito": True},
                    ),
                    SimpleNamespace(
                        id=UUID(int=2),
                        sender="user",
                        content="普通聊天",
                        created_at=now_dt - timedelta(seconds=10),
                        extra_data=None,
                    ),
                ]

        class _KeepsakeSession:
            async def execute(self, *_a: Any, **_kw: Any) -> Any:
                return SimpleNamespace(scalars=lambda: [])

        @asynccontextmanager
        async def _ks_sess() -> Any:
            yield _KeepsakeSession()

        class _KeepsakePmSvc:
            async def get_memory(self, *_a: Any) -> dict[str, Any]:
                return {"content": "喜欢乌龙茶"}

            async def list_active_entries(self, *_a: Any, **_kw: Any) -> list[dict[str, Any]]:
                return []

        monkeypatch.setattr(mem_api.db, "session", _ks_sess)
        monkeypatch.setattr(mem_api, "CharacterRepository", _KeepsakeCharRepo)
        monkeypatch.setattr(mem_api, "ConversationRepository", _KeepsakeConvRepo)
        monkeypatch.setattr(mem_api, "MessageRepository", _KeepsakeMsgRepo)
        monkeypatch.setattr(mem_api, "_get_person_memory_service", lambda: _KeepsakePmSvc())
        ks_out = await mem_api.export_character_keepsake(
            str(CHAR_ID),
            user={"user_id": "u1", "role": "viewer"},
            format="json",
            message_limit=10,
        )
        assert seen_fetch_limits == [20] and len(ks_out["recent_messages"]) == 1
        assert ks_out["recent_messages"][0]["content"] == "普通聊天"

        # 6. SceneLoader 拒绝空 scenes.yaml 与 world-map.yaml 悬空未知源场景
        empty_scenes = tmp_path / "empty_scenes.yaml"
        empty_scenes.write_text("scenes: []\n", encoding="utf-8")
        simple_map = tmp_path / "map.yaml"
        simple_map.write_text("adjacency: {}\n", encoding="utf-8")
        with pytest.raises(ValueError, match="必须至少包含一个场景"):
            SceneLoader(cast(Any, SimpleNamespace())).load_configs_sync(empty_scenes, simple_map)

        valid_scenes = tmp_path / "valid_scenes.yaml"
        valid_scenes.write_text(
            "scenes:\n  - id: home\n    name: 家\n    type: indoor\n    open_hours: [0, 24]\n    capacity: 10\n",
            encoding="utf-8",
        )
        ghost_map = tmp_path / "ghost_map.yaml"
        ghost_map.write_text("adjacency:\n  home: {}\n  ghost_scene: {}\n", encoding="utf-8")
        with pytest.raises(ValueError, match="ghost_scene"):
            SceneLoader(cast(Any, SimpleNamespace())).load_configs_sync(valid_scenes, ghost_map)

    async def test_no_bare_except_exception_pass_and_share_routine_and_batch_maintenance(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import ast

        import src.runtime as runtime_mod
        import src.scheduler.loops as loops_mod
        from src.db.session import db as app_db
        from src.messaging.proactive_sharing import ProactiveSharingService

        # 1. AST 架构门禁：src/ 内严禁出现静默吞错的 `except Exception: pass`、裸 `except: pass` 或生产 `assert`
        src_root = Path(__file__).resolve().parents[2] / "src"
        violations: list[str] = []
        assert_violations: list[str] = []
        for py_file in sorted(src_root.rglob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            rel = py_file.relative_to(src_root.parent).as_posix()
            for node in ast.walk(tree):
                if isinstance(node, ast.Assert):
                    assert_violations.append(f"{rel}:{node.lineno}")
                    continue
                if not isinstance(node, ast.ExceptHandler):
                    continue
                if len(node.body) != 1 or not isinstance(node.body[0], ast.Pass):
                    continue
                is_broad = False
                if node.type is None:
                    is_broad = True
                elif isinstance(node.type, ast.Name) and node.type.id in ("Exception", "BaseException"):
                    is_broad = True
                elif isinstance(node.type, ast.Tuple):
                    for elt in node.type.elts:
                        if isinstance(elt, ast.Name) and elt.id in ("Exception", "BaseException"):
                            is_broad = True
                            break
                if is_broad:
                    violations.append(f"{rel}:{node.lineno}")
        assert violations == [], f"Found forbidden bare except Exception: pass: {violations}"
        assert assert_violations == [], f"Found forbidden production assert statements: {assert_violations}"

        # 2. ProactiveSharingService 对日常行为（relax/use_phone/eat_at_home）路由至 share_routine 模板
        rendered_templates: list[str] = []

        class _SharePrompts:
            templates = {"share_routine": "...", "share_event": "...", "safety": "..."}

            def render(self, name: str, **kw: Any) -> str:
                del kw
                rendered_templates.append(name)
                return f"rendered:{name}"

        class _ShareLLM:
            async def chat(self, prompt: str, **_kw: Any) -> str:
                return f"今天真悠闲呀，{prompt}"

        svc = ProactiveSharingService(
            session=cast(Any, SimpleNamespace()),
            llm=cast(Any, _ShareLLM()),
            prompts=cast(Any, _SharePrompts()),
            redis=None,
        )
        char_obj = cast(Any, SimpleNamespace(id=CHAR_ID, name="林汐", traits={"personality": ["温柔"]}))
        state_obj = cast(Any, SimpleNamespace(mood="calm", location="home"))
        routine_act = cast(Any, SimpleNamespace(action_id="relax", action_name="小憩", result="放松了一下"))
        event_act = cast(Any, SimpleNamespace(action_id="chat_with", action_name="聊天", result="聊得很开心"))

        await svc._generate_share_content(char_obj, routine_act, state_obj)
        await svc._generate_share_content(char_obj, event_act, state_obj)
        assert rendered_templates[:4] == ["share_routine", "safety", "share_event", "safety"]

        # 3. run_person_memory_compaction 多对关系在阶段一仅执行 3 次 SQL（非 2N+1）并并发调用 LLM
        cid1, cid2 = UUID(int=101), UUID(int=102)
        phase1_execs = 0

        class _BatchCompactSession:
            def __init__(self, idx: int) -> None:
                self.idx = idx

            async def execute(self, *_a: Any, **_kw: Any) -> Any:
                nonlocal phase1_execs
                if self.idx == 0:
                    phase1_execs += 1
                    if phase1_execs == 1:
                        return SimpleNamespace(all=lambda: [(cid1, "u1", 20), (cid2, "u2", 20)])
                    if phase1_execs == 2:
                        return SimpleNamespace(
                            scalars=lambda: [
                                SimpleNamespace(id=UUID(int=201), character_id=cid1, user_id="u1", content="喜欢红茶"),
                                SimpleNamespace(id=UUID(int=202), character_id=cid2, user_id="u2", content="喜欢看书"),
                            ]
                        )
                    return SimpleNamespace(all=lambda: [(cid1, "u1", "旧主档1"), (cid2, "u2", "旧主档2")])
                return SimpleNamespace(rowcount=1)

            async def scalar(self, *_a: Any, **_kw: Any) -> Any:
                return 0

            def add(self, _obj: Any) -> None:
                return None

        sess_counter = 0

        @asynccontextmanager
        async def _compact_factory() -> Any:
            nonlocal sess_counter
            s = _BatchCompactSession(sess_counter)
            sess_counter += 1
            yield s

        monkeypatch.setattr(runtime_mod, "get_llm", lambda: SimpleNamespace())
        monkeypatch.setattr(runtime_mod, "get_prompts", lambda: SimpleNamespace())
        monkeypatch.setattr(loops_mod, "_merge_profile", lambda *_a, **_kw: async_val("合并后主档"))

        compacted = await loops_mod.run_person_memory_compaction(_compact_factory)
        assert compacted == 2 and phase1_execs == 3

        # 4. expire_short_term_plans 单会话 + SAVEPOINT 隔离并批量 unlink Redis 承诺键
        unlinked_batches: list[tuple[str, ...]] = []
        opened_sessions = 0

        class _UnlinkRedis:
            async def unlink(self, *keys: str) -> int:
                unlinked_batches.append(keys)
                return len(keys)

        class _PlanMaintSession:
            def __init__(self) -> None:
                self.added: list[Any] = []

            @asynccontextmanager
            async def begin_nested(self) -> Any:
                yield self

            def add(self, obj: Any) -> None:
                self.added.append(obj)

        @asynccontextmanager
        async def _plan_sess() -> Any:
            nonlocal opened_sessions
            opened_sessions += 1
            yield _PlanMaintSession()

        class _FakeCharRepo:
            def __init__(self, _s: Any) -> None:
                pass

            async def get_active_characters(self) -> list[Any]:
                return [SimpleNamespace(id=cid1), SimpleNamespace(id=cid2)]

        class _FakePlanRepo:
            def __init__(self, _s: Any) -> None:
                pass

        async def _fake_remedy(_repo: Any, cid: UUID, _now: datetime, expired_out: list[Any]) -> int:
            expired_out.append(SimpleNamespace(id=UUID(int=cid.int + 500), title="约定喝咖啡", source_user_id="u1"))
            return 1

        monkeypatch.setattr(app_db, "session", _plan_sess)
        monkeypatch.setattr(loops_mod, "CharacterRepository", _FakeCharRepo)
        monkeypatch.setattr(loops_mod, "PlanRepository", _FakePlanRepo)
        monkeypatch.setattr(runtime_mod, "get_redis", lambda: _UnlinkRedis())
        monkeypatch.setattr(
            "src.core.character.plan_applier.PlanChangeApplier.remedy_short_term_plans",
            staticmethod(_fake_remedy),
        )

        handled_total = await loops_mod.expire_short_term_plans(datetime.now(UTC))
        assert handled_total == 2 and opened_sessions == 1
        assert len(unlinked_batches) == 1 and len(unlinked_batches[0]) == 2

    async def test_character_messages_batch_query_and_partition_default_savepoint(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from datetime import timedelta

        import src.api.characters as chars_api
        from src.db.session import db as app_db
        from src.scheduler.partition_scheduler import drop_old_partitions

        # 1. get_character_messages 在多会话时走单次 list_by_conversations 消除 N+1
        conv1, conv2 = UUID(int=401), UUID(int=402)
        batch_calls: list[tuple[list[UUID], int, bool]] = []
        single_calls = 0

        class _BatchConvRepo:
            def __init__(self, _s: Any) -> None:
                pass

            async def list_by_character(self, _cid: UUID, limit: int = 100) -> list[Any]:
                del limit
                return [SimpleNamespace(id=conv1, user_id="u1"), SimpleNamespace(id=conv2, user_id="u2")]

        class _BatchMsgRepo:
            def __init__(self, _s: Any) -> None:
                pass

            async def list_by_conversations(
                self, conversation_ids: list[UUID], limit: int = 50, *, order_desc: bool = True
            ) -> list[Any]:
                batch_calls.append((conversation_ids, limit, order_desc))
                now_dt = datetime.now(UTC)
                # 倒序返回（新到旧），路由反转后应为旧到新
                return [
                    SimpleNamespace(
                        id=UUID(int=502),
                        conversation_id=conv2,
                        sender="character",
                        content="最新回复",
                        created_at=now_dt,
                        extra_data=None,
                    ),
                    SimpleNamespace(
                        id=UUID(int=501),
                        conversation_id=conv1,
                        sender="user",
                        content="较早消息",
                        created_at=now_dt - timedelta(seconds=30),
                        extra_data=None,
                    ),
                ]

            async def list_by_conversation(self, *_a: Any, **_kw: Any) -> list[Any]:
                nonlocal single_calls
                single_calls += 1
                return []

        @asynccontextmanager
        async def _noop_sess() -> Any:
            yield SimpleNamespace()

        monkeypatch.setattr(app_db, "session", _noop_sess)
        monkeypatch.setattr(chars_api, "ConversationRepository", _BatchConvRepo)
        monkeypatch.setattr(chars_api, "MessageRepository", _BatchMsgRepo)

        res = await chars_api.get_character_messages(
            CHAR_ID,
            user={"user_id": "admin", "role": "admin"},
            limit=20,
        )
        assert single_calls == 0
        assert batch_calls == [([conv1, conv2], 20, True)]
        assert [m["content"] for m in res["data"]] == ["较早消息", "最新回复"]

        # 2. drop_old_partitions 默认分区清理使用 savepoint 隔离，首表缺失不阻断第二表清理
        nested_count = 0

        class _DefaultCleanupSession:
            @asynccontextmanager
            async def begin_nested(self) -> Any:
                nonlocal nested_count
                nested_count += 1
                yield self

            async def execute(self, stmt: Any, _params: Any = None) -> Any:
                sql = str(stmt)
                if "pg_inherits" in sql:
                    return []
                if "action_records_default" in sql:
                    raise RuntimeError("relation action_records_default does not exist")
                if "character_state_history_default" in sql:
                    return SimpleNamespace(rowcount=4)
                return SimpleNamespace(rowcount=0)

        dropped, deleted_default = await drop_old_partitions(cast(Any, _DefaultCleanupSession()))
        assert dropped == 0 and deleted_default == 4 and nested_count == 2
