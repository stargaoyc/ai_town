"""仪表盘 WebSocket 实时推送端点（从 messaging/websocket.py 拆分）。

提供 `/ws/dashboard` 实时推送世界状态、场景在场人数与 O(1) 未读通知数，
并响应前台可见页心跳 `ping` → `pong` 刷新跨进程人类活跃戳（Eco 模式）。
"""

from __future__ import annotations

import asyncio
import json
from contextlib import suppress
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from starlette.websockets import WebSocketState
from structlog import get_logger

logger = get_logger(__name__)

router = APIRouter()

_DASHBOARD_PUSH_INTERVAL = 5.0
_WS_SEND_TIMEOUT_SECONDS = 10.0


def _is_ping_frame(raw: str) -> bool:
    """判断入站帧是否为客户端活跃心跳帧（`"ping"` 或 `{"type": "ping"}`）。"""
    text = raw.strip()
    if text.lower() == "ping":
        return True
    if not text.startswith("{"):
        return False
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return False
    return isinstance(data, dict) and data.get("type") == "ping"


def _extract_bearer_header(auth_header: str) -> str | None:
    """按 RFC 7235 大小写无关解析 Authorization Bearer 令牌。"""
    parts = auth_header.split(" ", 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        candidate = parts[1].strip()
        return candidate or None
    return None


def _extract_bearer_subprotocol(websocket: WebSocket) -> str | None:
    """从 Sec-WebSocket-Protocol 头解析 `bearer, <token>` 子协议携带的 JWT。"""
    header = websocket.headers.get("sec-websocket-protocol", "")
    parts = [p.strip() for p in header.split(",") if p.strip()]
    if len(parts) >= 2 and parts[0].lower() == "bearer":
        return parts[1]
    return None


def _safe_tick_id(raw: Any) -> int:
    """容错解析 Redis tick_id，防止脏串或引号包裹导致仪表盘推送循环崩溃。"""
    if raw is None:
        return 0
    try:
        return int(str(raw).strip().strip('"'))
    except (TypeError, ValueError):
        return 0


def _safe_error(message: str) -> dict[str, Any]:
    """构造标准错误消息。"""
    return {"type": "error", "message": message}


async def _dashboard_snapshot(redis: Any, user_id: str) -> dict[str, Any]:
    """采集一帧仪表盘数据（世界状态 + O(1) 通知未读数 + 场景分布签名）。"""
    from src.modules.town.loader import SceneLoader
    from src.runtime import count_unread_notifications

    if hasattr(redis, "pipeline"):
        pipe = redis.pipeline(transaction=False)
        pipe.hgetall("world:state")
        pipe.hgetall(SceneLoader.VISITORS_KEY)
        raw_state, visitors_raw = await pipe.execute()
    else:
        raw_state = await redis.hgetall("world:state")
        visitors_raw = await redis.hgetall(SceneLoader.VISITORS_KEY)
    state: dict[str, Any] = {
        (k.decode("utf-8") if isinstance(k, bytes | bytearray) else str(k)): (
            v.decode("utf-8") if isinstance(v, bytes | bytearray) else v
        )
        for k, v in (raw_state or {}).items()
    }
    tick_id = _safe_tick_id(state.get("tick_id"))
    world_time_raw = str(state.get("world_time", ""))
    try:
        world_time = json.loads(world_time_raw)
        if not isinstance(world_time, str):
            world_time = world_time_raw
    except (json.JSONDecodeError, TypeError):
        world_time = world_time_raw

    scene_counts: dict[str, int] = {}
    for k, v in (visitors_raw or {}).items():
        v_str = (v.decode("utf-8") if isinstance(v, bytes | bytearray) else str(v)).strip().strip('"')
        if v_str.lstrip("-").isdigit():
            sid = k.decode("utf-8") if isinstance(k, bytes | bytearray) else str(k)
            scene_counts[sid] = int(v_str)

    unread = await count_unread_notifications(redis, user_id)

    temp_raw = state.get("temperature")
    temperature: int | None = None
    if temp_raw is not None:
        temp_clean = str(temp_raw).strip().strip('"')
        if temp_clean:
            try:
                temperature = int(float(temp_clean))
            except (TypeError, ValueError):
                temperature = None

    weather_str = str(state.get("weather", "sunny")).strip().strip('"') or "sunny"
    day_phase_str = str(state.get("day_phase", "")).strip().strip('"') or None

    return {
        "type": "dashboard",
        "world": {
            "tick_id": tick_id,
            "world_time": world_time,
            "weather": weather_str,
            "temperature": temperature,
            "day_phase": day_phase_str,
        },
        "notifications_unread": unread,
        "scene_counts": scene_counts,
    }


@router.websocket("/ws/dashboard")
async def ws_dashboard_endpoint(
    websocket: WebSocket,
    token: str | None = None,
) -> None:
    """仪表盘实时推送端点（支持 Sec-WebSocket-Protocol bearer 子协议鉴权与前台 ping/pong 保活）。"""
    subprotocol_token = _extract_bearer_subprotocol(websocket)
    chosen_subprotocol = "bearer" if subprotocol_token else None
    if not token and subprotocol_token:
        token = subprotocol_token
    if not token:
        token = _extract_bearer_header(websocket.headers.get("authorization", ""))
    if not token:
        await websocket.accept(subprotocol=chosen_subprotocol)
        await websocket.send_json(_safe_error("authentication required"))
        await websocket.close(code=1008, reason="missing token")
        return
    try:
        from src.auth import decode_token

        payload = decode_token(token)
    except Exception:
        await websocket.accept(subprotocol=chosen_subprotocol)
        await websocket.send_json(_safe_error("invalid token"))
        await websocket.close(code=1008, reason="invalid token")
        return

    user_id = str(payload.get("sub") or "").strip()
    if not user_id:
        await websocket.accept(subprotocol=chosen_subprotocol)
        await websocket.send_json(_safe_error("invalid token subject"))
        await websocket.close(code=1008, reason="invalid token subject")
        return

    from src.runtime import get_redis

    redis = get_redis()
    if redis is None:
        await websocket.accept(subprotocol=chosen_subprotocol)
        await websocket.send_json(_safe_error("redis not available"))
        await websocket.close(code=1011, reason="service unavailable")
        return

    await websocket.accept(subprotocol=chosen_subprotocol)
    logger.info("ws_dashboard_connected", user_id=user_id)

    # 仅在建连与前台可见页心跳 ping 时刷新人类活跃戳，避免后台静置标签页架空 Eco 模式
    from src.core.idle_monitor import record_human_activity

    await record_human_activity(redis)

    async def _push_frames() -> None:
        while True:
            snapshot = await _dashboard_snapshot(redis, user_id)
            await asyncio.wait_for(websocket.send_json(snapshot), timeout=_WS_SEND_TIMEOUT_SECONDS)
            await asyncio.sleep(_DASHBOARD_PUSH_INTERVAL)

    async def _receive_drain() -> None:
        while True:
            raw = await websocket.receive_text()
            if _is_ping_frame(raw):
                await record_human_activity(redis)
                with suppress(Exception):
                    await asyncio.wait_for(
                        websocket.send_json({"type": "pong"}),
                        timeout=_WS_SEND_TIMEOUT_SECONDS,
                    )

    push_task = asyncio.create_task(_push_frames())
    recv_task = asyncio.create_task(_receive_drain())
    done, pending = await asyncio.wait({push_task, recv_task}, return_when=asyncio.FIRST_COMPLETED)
    for task in pending:
        task.cancel()
    for task in pending:
        try:
            await task
        except (WebSocketDisconnect, asyncio.CancelledError):
            pass
        except Exception as pending_exc:
            logger.debug("ws_dashboard_pending_task_error", user_id=user_id, error=str(pending_exc))

    if recv_task in done and not recv_task.cancelled():
        exc = recv_task.exception()
        if isinstance(exc, WebSocketDisconnect):
            logger.info("ws_dashboard_disconnected", user_id=user_id)
        elif exc is not None:
            logger.warning("ws_dashboard_error", user_id=user_id, error=str(exc))
    elif push_task in done and not push_task.cancelled():
        exc = push_task.exception()
        if exc is not None:
            logger.warning("ws_dashboard_push_error", user_id=user_id, error=str(exc))

    try:
        if websocket.client_state == WebSocketState.CONNECTED:
            await websocket.close(code=1000)
    except Exception as exc:
        logger.debug("ws_dashboard_close_ignored", user_id=user_id, error=str(exc))
