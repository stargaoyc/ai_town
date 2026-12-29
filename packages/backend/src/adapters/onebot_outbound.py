"""OneBot 出站发送、连接故障转移、节拍限速与主动分享推送 Mixin（从 adapters/onebot.py 抽离）。"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from fastapi import WebSocket, WebSocketDisconnect
from starlette.websockets import WebSocketState
from structlog import get_logger

from src.adapters.onebot_protocol import _split_message, sanitize_outbound_qq_text

logger = get_logger(__name__)


class OneBotOutboundMixin:
    """OneBot 出站发送管线 Mixin；常量与依赖经 `src.adapters.onebot` 解析，100% 兼容既有单测 monkeypatch。"""

    _connections: set[WebSocket]
    _last_heartbeat: dict[WebSocket, float]
    _conn_self_id: dict[WebSocket, str]
    _lock: asyncio.Lock
    _pending_actions: dict[str, tuple[float, str]]
    _last_outbound_at: dict[str, float]

    if TYPE_CHECKING:

        async def _connected_snapshot(self) -> list[WebSocket]: ...

        async def _record_group_message(self, redis_client: Any, group_id: str, sender: str, text: str) -> None: ...

    async def send_message(
        self,
        onebot_ws: WebSocket,
        event_type: str,
        user_id: str | int | None,
        group_id: str | int | None,
        message: str,
    ) -> None:
        """通过 OneBot action 回推消息（兼容 OneBot 11 和 v12，支持多段拆分与出站净化）。"""
        import src.adapters.onebot as ob_mod

        message = sanitize_outbound_qq_text(message)
        segments = _split_message(message)
        if not segments:
            return

        for idx, seg in enumerate(segments):
            await self._send_single(
                onebot_ws=onebot_ws,
                event_type=event_type,
                user_id=user_id,
                group_id=group_id,
                message=seg,
                segment_index=idx,
                segment_total=len(segments),
            )
            if idx < len(segments) - 1:
                await asyncio.sleep(ob_mod.SEGMENT_SEND_INTERVAL)

        if event_type == "group":
            await self._record_bot_group_reply(group_id, message)

    async def _record_bot_group_reply(self, group_id: str | int | None, text: str) -> None:
        """角色群回复写入共享上下文环；失败就地吞掉，避免误触发回复重放。"""
        import src.adapters.onebot as ob_mod

        if group_id is None:
            return
        character_id = ob_mod._resolve_character_id(is_group=True, group_id=group_id)
        if character_id is None:
            return
        try:
            from src.runtime import get_redis

            redis_client = get_redis()
            if redis_client is None:
                return
            sender = await self._resolve_character_name(character_id)
            await self._record_group_message(redis_client, str(group_id), sender, text)
        except Exception as e:
            logger.warning("onebot_bot_reply_record_failed", group_id=group_id, error=str(e))

    async def _resolve_character_name(self, character_id: UUID) -> str:
        """解析角色名用于环内 sender 标识；档案缺失时以 ID 代替保持可追溯。"""
        import src.adapters.onebot as ob_mod

        async with ob_mod.db.session() as session:
            from src.db.repositories import CharacterRepository

            char_repo = CharacterRepository(session)
            character = await char_repo.get_by_id(character_id)
        return character.name if character is not None else str(character_id)

    async def _send_single(
        self,
        onebot_ws: WebSocket,
        event_type: str,
        user_id: str | int | None,
        group_id: str | int | None,
        message: str,
        segment_index: int = 0,
        segment_total: int = 1,
    ) -> None:
        """发送单条消息（内部使用，send_message 调用）。"""
        is_group = event_type == "group"

        if is_group:
            if group_id is None:
                logger.warning("onebot_send_missing_group_id", user_id=user_id)
                return
            action_name = "send_group_msg"
            params: dict[str, Any] = {"group_id": group_id, "message": message}
        else:
            if user_id is None:
                logger.warning("onebot_send_missing_user_id", group_id=group_id)
                return
            action_name = "send_private_msg"
            params = {"user_id": user_id, "message": message}

        echo = uuid4().hex
        action = {"action": action_name, "params": params, "echo": echo}
        self._track_pending_action(echo, action_name)

        chat_key = f"g:{group_id}" if is_group else f"u:{user_id}"
        await self._pace_outbound(chat_key)

        await self._send_with_failover(onebot_ws, lambda: action)
        logger.info(
            "onebot_message_sent",
            event_type=event_type,
            user_id=user_id,
            group_id=group_id,
            message_length=len(message),
            segment_index=segment_index,
            segment_total=segment_total,
        )

    async def _send_with_failover(
        self,
        preferred_ws: WebSocket,
        build_payload_fn: Callable[[], dict[str, Any]],
    ) -> None:
        """优先经 preferred_ws 发送一帧，失败时降级到其余活跃连接并驱逐故障连接。"""
        connected = await self._connected_snapshot()
        ordered = [preferred_ws] + [ws for ws in connected if ws is not preferred_ws]

        last_error: Exception | None = None
        for ws in ordered:
            if ws.client_state != WebSocketState.CONNECTED:
                continue
            try:
                await self._send_json(ws, build_payload_fn())
            except (RuntimeError, TimeoutError, OSError, WebSocketDisconnect) as e:
                last_error = e
                logger.warning("onebot_send_failover_try_next", error=str(e))
                await self._evict_connection(ws, f"send_failed:{type(e).__name__}")
            else:
                return

        if last_error is None:
            raise RuntimeError("onebot_no_connected_connection")
        raise last_error

    async def _send_json(self, onebot_ws: WebSocket, payload: dict[str, Any]) -> None:
        """带超时的出站帧发送，避免半开连接永久阻塞。"""
        import src.adapters.onebot as ob_mod

        await asyncio.wait_for(
            onebot_ws.send_text(json.dumps(payload, ensure_ascii=False)),
            timeout=ob_mod._SEND_TIMEOUT_SECONDS,
        )

    def _track_pending_action(self, echo: str, action_name: str) -> None:
        """登记 echo -> (发起时刻, action 名)，供响应帧关联时延。"""
        import src.adapters.onebot as ob_mod

        if len(self._pending_actions) >= ob_mod._PENDING_ACTIONS_MAX:
            for old in list(self._pending_actions)[: ob_mod._PENDING_ACTIONS_MAX // 2]:
                del self._pending_actions[old]
        self._pending_actions[echo] = (time.monotonic(), action_name)

    async def _pace_outbound(self, chat_key: str) -> None:
        """出站节拍控制：同一会话两次发送之间的最小间隔。"""
        import src.adapters.onebot as ob_mod

        interval_ms = ob_mod._get_send_min_interval_ms()
        if interval_ms <= 0:
            return
        now = time.monotonic()
        last = self._last_outbound_at.get(chat_key)
        slot = now if last is None else max(now, last + interval_ms / 1000.0)
        if len(self._last_outbound_at) >= ob_mod._OUTBOUND_TS_MAX_ENTRIES:
            self._last_outbound_at = {k: v for k, v in self._last_outbound_at.items() if v > now - 3600.0}
            if len(self._last_outbound_at) >= ob_mod._OUTBOUND_TS_MAX_ENTRIES:
                # 1 小时内高基数突发仍超上限时按最旧时间戳淘汰一半，严格保证内存有界
                keep_count = max(1, ob_mod._OUTBOUND_TS_MAX_ENTRIES // 2)
                newest_items = sorted(self._last_outbound_at.items(), key=lambda kv: kv[1], reverse=True)[:keep_count]
                self._last_outbound_at = dict(newest_items)
        self._last_outbound_at[chat_key] = slot
        wait = slot - now
        if wait > 0:
            await asyncio.sleep(wait)

    async def _evict_connection(self, onebot_ws: WebSocket, reason: str) -> None:
        """驱逐发送失败的连接及其心跳/账号记录，避免再次被选中。"""
        async with self._lock:
            if onebot_ws not in self._connections:
                return
            self._connections.discard(onebot_ws)
            self._last_heartbeat.pop(onebot_ws, None)
            self._conn_self_id.pop(onebot_ws, None)
        logger.warning("onebot_connection_evicted", reason=reason)

    async def push_share(
        self,
        user_id: str | int | None = None,
        group_id: str | int | None = None,
        message: str = "",
    ) -> bool:
        """主动推送分享消息给指定用户/群（支持多连接依次故障转移）。"""
        if not message:
            return False

        if group_id is not None:
            event_type = "group"
        elif user_id is not None:
            event_type = "private"
        else:
            logger.warning("onebot_push_share_no_target")
            return False

        async with self._lock:
            conns = [ws for ws in self._connections if ws.client_state == WebSocketState.CONNECTED]
        if not conns:
            logger.warning("onebot_push_share_no_connection", user_id=user_id, group_id=group_id)
            return False

        last_error: Exception | None = None
        for ws in conns:
            try:
                await self.send_message(
                    onebot_ws=ws,
                    event_type=event_type,
                    user_id=user_id,
                    group_id=group_id,
                    message=message,
                )
                logger.info(
                    "onebot_share_pushed",
                    event_type=event_type,
                    user_id=user_id,
                    group_id=group_id,
                    message_length=len(message),
                )
                return True
            except Exception as e:
                last_error = e
                logger.warning("onebot_push_share_send_failed_try_next", error=str(e))

        logger.error(
            "onebot_push_share_failed",
            user_id=user_id,
            group_id=group_id,
            error=str(last_error),
            exc_info=last_error is not None,
        )
        return False
