"""OneBot 反向 WebSocket 连接池、心跳驱逐与会话 FIFO 异步派发 Mixin（从 adapters/onebot.py 抽离）。"""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from functools import partial
from typing import TYPE_CHECKING, Any

from fastapi import WebSocket, WebSocketDisconnect
from starlette.websockets import WebSocketState
from structlog import get_logger

from src.adapters.onebot_protocol import _dispatch_chat_key, _parse_action_response

if TYPE_CHECKING:
    from src.messaging.event_queue import EventQueue

logger = get_logger(__name__)


class OneBotDispatchMixin:
    """OneBot 连接管理与异步会话任务链派发 Mixin；常量与依赖经 `src.adapters.onebot` 解析。"""

    _connections: set[WebSocket]
    _last_heartbeat: dict[WebSocket, float]
    _conn_self_id: dict[WebSocket, str]
    _lock: asyncio.Lock
    _running: bool
    _chat_chains: dict[str, asyncio.Task[None]]
    _chat_pending: dict[str, int]
    _dispatch_semaphore: asyncio.Semaphore
    _pending_actions: dict[str, tuple[float, str]]

    if TYPE_CHECKING:

        async def handle_event(self, event: dict[str, Any], onebot_ws: WebSocket) -> None: ...

        async def _evict_connection(self, onebot_ws: WebSocket, reason: str) -> None: ...

    async def _recovery_loop(self) -> None:
        """周期性重放队列中未确认的消息事件。"""
        from src.messaging.event_queue import EventQueue
        from src.runtime import get_redis

        while self._running:
            try:
                redis_client = get_redis()
                if redis_client is None:
                    await asyncio.sleep(30)
                    continue
                queue = EventQueue(redis_client)

                async def _replay(ev: dict[str, Any]) -> None:
                    ws = await self._ws_for_self_id(ev.get("self_id")) or await self._any_ws()
                    if ws is None:
                        raise RuntimeError("onebot_replay_no_connection")
                    await self.handle_event(ev, ws)

                replayed = await queue.recover_drain(_replay, max_entries=100)
                if replayed:
                    logger.info("onebot_events_replayed", count=replayed)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("onebot_recovery_failed", error=str(e))
            await asyncio.sleep(15)

    async def _eviction_loop(self) -> None:
        """周期性驱逐心跳过期的连接。"""
        import src.adapters.onebot as ob_mod

        while self._running:
            await asyncio.sleep(ob_mod._HEARTBEAT_EVICTION_SCAN_INTERVAL)
            try:
                await self._evict_stale_connections()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("onebot_stale_eviction_failed", error=str(e))

    async def _evict_stale_connections(self) -> int:
        """关闭超过心跳过期阈值的连接并清理其登记，返回驱逐数量。"""
        import src.adapters.onebot as ob_mod

        now = time.monotonic()
        threshold = ob_mod._get_heartbeat_stale_seconds()
        async with self._lock:
            stale = [
                ws
                for ws in self._connections
                if ws.client_state == WebSocketState.CONNECTED and now - self._last_heartbeat.get(ws, now) > threshold
            ]
        for ws in stale:
            logger.warning(
                "onebot_connection_heartbeat_stale",
                stale_seconds=round(now - self._last_heartbeat.get(ws, now), 1),
                threshold_seconds=threshold,
            )
            await self._evict_connection(ws, "heartbeat_stale")
            try:
                await ws.close(code=1001, reason="heartbeat stale")
            except Exception as e:
                logger.debug("onebot_stale_conn_close_failed", error=str(e))
        return len(stale)

    async def _any_ws(self) -> WebSocket | None:
        """取一个活跃 OneBot 连接；近期有心跳的连接优先于陈旧连接。"""
        connected = await self._connected_snapshot()
        if not connected:
            return None
        fresh = self._fresh_first(connected)
        return fresh[0] if fresh else connected[0]

    async def _ws_for_self_id(self, self_id: Any) -> WebSocket | None:
        """选择 self_id 匹配的活跃连接（多账号部署下重放必须走同账号出口）。"""
        target = str(self_id) if self_id is not None else ""
        if not target:
            return None
        connected = await self._connected_snapshot()
        matches = [ws for ws in connected if self._conn_self_id.get(ws) == target]
        if not matches:
            return None
        fresh = self._fresh_first(matches)
        return fresh[0] if fresh else matches[0]

    async def _connected_snapshot(self) -> list[WebSocket]:
        """锁内快照当前 CONNECTED 的连接列表。"""
        async with self._lock:
            return [ws for ws in self._connections if ws.client_state == WebSocketState.CONNECTED]

    def _fresh_first(self, conns: list[WebSocket]) -> list[WebSocket]:
        """按心跳新鲜度过滤：从未收到心跳的新连接视为新鲜（delta=0）。"""
        import src.adapters.onebot as ob_mod

        now = time.monotonic()
        return [ws for ws in conns if now - self._last_heartbeat.get(ws, now) < ob_mod._HEARTBEAT_FRESH_SECONDS]

    async def _register(self, websocket: WebSocket) -> None:
        async with self._lock:
            self._connections.add(websocket)

    async def _unregister(self, websocket: WebSocket) -> None:
        async with self._lock:
            self._connections.discard(websocket)
            self._last_heartbeat.pop(websocket, None)
            self._conn_self_id.pop(websocket, None)

    async def _ws_endpoint(self, websocket: WebSocket) -> None:
        """OneBot v11/v12 反向 WebSocket 入口端点。"""
        from src.config import settings

        expected = settings.onebot_access_token
        if expected:
            presented = websocket.query_params.get("access_token")
            if not presented:
                auth_header = websocket.headers.get("authorization", "")
                auth_parts = auth_header.split(" ", 1)
                if len(auth_parts) == 2 and auth_parts[0].lower() == "bearer":
                    presented = auth_parts[1].strip() or None
            if not presented or not secrets.compare_digest(presented, expected):
                logger.warning("onebot_auth_failed")
                await websocket.close(code=1008, reason="invalid access token")
                return
        await websocket.accept()
        await self._register(websocket)
        logger.info("onebot_client_connected", total_connections=len(self._connections))

        try:
            while True:
                try:
                    raw = await websocket.receive_text()
                except WebSocketDisconnect:
                    logger.info("onebot_client_disconnected")
                    break

                try:
                    event = json.loads(raw)
                except json.JSONDecodeError:
                    logger.warning("onebot_invalid_json", raw=raw[:200])
                    continue

                if not isinstance(event, dict):
                    logger.warning("onebot_event_not_dict", event=event)
                    continue

                action_resp = _parse_action_response(event)
                if action_resp is not None:
                    self._record_action_response(action_resp)
                    continue

                if (event.get("type") or event.get("post_type")) == "message":
                    from src.runtime import get_redis

                    queue_entry: tuple[EventQueue, str] | None = None
                    redis_client = get_redis()
                    if redis_client is not None:
                        from src.messaging.event_queue import EventQueue

                        queue = EventQueue(redis_client)
                        try:
                            queue_entry = (queue, await queue.enqueue(event))
                        except Exception as e:
                            logger.warning("onebot_event_enqueue_failed", error=str(e))
                    self._spawn_dispatch(event, websocket, queue_entry)
                else:
                    try:
                        await self.handle_event(event, websocket)
                    except Exception as e:
                        logger.error(
                            "onebot_event_handle_failed",
                            error=str(e),
                            exc_info=True,
                            event_type=event.get("type") or event.get("post_type"),
                        )
        except WebSocketDisconnect:
            logger.info("onebot_client_disconnected_outer")
        except Exception as e:
            logger.error("onebot_ws_unexpected_error", error=str(e), exc_info=True)
        finally:
            await self._unregister(websocket)
            try:
                if websocket.client_state == WebSocketState.CONNECTED:
                    await websocket.close(code=1000, reason="closing")
            except Exception as exc:
                logger.debug("onebot_ws_close_ignored", error=str(exc))

    def _spawn_dispatch(
        self,
        event: dict[str, Any],
        websocket: WebSocket,
        queue_entry: tuple[EventQueue, str] | None,
    ) -> None:
        """将消息事件挂到所属会话的 FIFO 任务链上异步执行。"""
        import src.adapters.onebot as ob_mod
        from src.core.background import spawn_background

        chat_key = _dispatch_chat_key(event)
        pending = self._chat_pending.get(chat_key, 0)
        if pending >= ob_mod._DISPATCH_CHAIN_MAX_PER_CHAT:
            ob_mod.ONEBOT_DISPATCH_DROPPED_TOTAL.labels(reason="chain_overflow").inc()
            logger.warning("onebot_dispatch_chain_overflow", chat_key=chat_key, chain_length=pending)
            return

        previous = self._chat_chains.get(chat_key)

        async def _runner(prev: asyncio.Task[None] | None) -> None:
            if prev is not None:
                try:
                    await prev
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.warning("onebot_dispatch_predecessor_failed", chat_key=chat_key, error=str(e))
            async with self._dispatch_semaphore:
                try:
                    await self.handle_event(event, websocket)
                except Exception as e:
                    logger.error(
                        "onebot_event_handle_failed",
                        error=str(e),
                        exc_info=True,
                        event_type=event.get("type") or event.get("post_type"),
                    )
                    return
                if queue_entry is not None:
                    try:
                        await queue_entry[0].remove(queue_entry[1])
                    except Exception as e:
                        logger.warning("onebot_event_remove_failed", error=str(e))

        task = spawn_background(_runner(previous), name=f"onebot-dispatch:{chat_key}")
        self._chat_chains[chat_key] = task
        self._chat_pending[chat_key] = pending + 1
        task.add_done_callback(partial(self._on_dispatch_done, chat_key))

    def _on_dispatch_done(self, chat_key: str, task: asyncio.Task[None]) -> None:
        """链任务结束回调：仅当它仍是该会话链尾时才摘除，避免误删后继任务。"""
        if self._chat_chains.get(chat_key) is task:
            self._chat_chains.pop(chat_key, None)
        remaining = self._chat_pending.get(chat_key, 1) - 1
        if remaining <= 0:
            self._chat_pending.pop(chat_key, None)
        else:
            self._chat_pending[chat_key] = remaining

    def _record_action_response(self, resp: dict[str, Any]) -> None:
        """按 echo 关联 action 响应：计数并记录单次动作时延。"""
        import src.adapters.onebot as ob_mod

        echo = resp["echo"]
        started = self._pending_actions.pop(str(echo), None) if echo else None
        action_name = started[1] if started is not None else "unknown"
        outcome = "success" if resp["ok"] else "failed"
        ob_mod.ONEBOT_ACTION_RESPONSE_TOTAL.labels(outcome=outcome, action=action_name).inc()
        log = logger.debug if resp["ok"] else logger.warning
        log(
            "onebot_action_response_ok" if resp["ok"] else "onebot_action_response_failed",
            status=resp["status"],
            retcode=resp["retcode"],
            echo=echo,
            action=action_name,
            latency_ms=round((time.monotonic() - started[0]) * 1000, 1) if started is not None else None,
        )
