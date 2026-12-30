"""消息服务 API 路由

包含：
- 用户消息发送与角色回复
- 会话消息历史（游标分页）
- 会话列表查询
- 消息统计（token/cost 监控）
"""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import suppress
from datetime import datetime, timedelta
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from structlog import get_logger

from src.auth import get_current_user
from src.auth.rbac import require_role
from src.core.clock import parse_world_time
from src.core.idle_monitor import record_human_activity
from src.db.models import Character, Conversation, Message
from src.db.repositories import ConversationRepository, MessageRepository
from src.db.session import db, savepoint
from src.messaging import MessageService
from src.runtime import get_llm, get_prompts, get_redis
from src.schemas.api_out import ConversationsListOut, MessageHistoryListOut, MessageStatsOut, SendMessageOut
from src.security.rate_limit_dep import rate_limit

logger = get_logger(__name__)

router = APIRouter(prefix="/api/v1", tags=["messages"])

# 依赖类型别名（规避 B008：不在函数默认参数中调用 Depends）
CurrentUser = Annotated[dict[str, Any], Depends(get_current_user)]
AdminOrOperator = Annotated[dict[str, Any], Depends(require_role("admin", "operator"))]


# === 消息收发与会话历史 ===


@router.post("/messages/send", response_model=SendMessageOut, dependencies=[Depends(rate_limit("msg_send", 60, 60))])
async def send_message(
    principal: CurrentUser,
    character_id: Annotated[str, Body(...)],
    user_id: Annotated[str, Body(...)],
    platform: Annotated[str, Body()] = "web",
    content: Annotated[str, Body()] = "",
    incognito: Annotated[bool, Body()] = False,
) -> dict[str, Any]:
    """发送消息给角色并获取回复

    身份绑定：JWT 用户只能以本人身份发言（user_id 必须等于 token sub）；
    API Key 属机器对机器桥接（如 OneBot REST 调用方），允许代发任意 user_id。

    Args:
        principal: 鉴权主体（{"user_id", "auth_method"}）
        character_id: 角色 UUID
        user_id: 用户标识
        platform: 来源平台（web/qq/lark/internal）
        content: 用户消息内容

    Returns:
        角色回复内容与元数据（token/cost/conversation_id）

    Raises:
        HTTPException: 403 当 JWT 用户的 user_id 与 token sub 不一致
    """
    user_id = user_id.strip()
    if not user_id:
        raise HTTPException(status_code=400, detail="user_id cannot be empty")
    if principal["auth_method"] == "jwt" and user_id != principal["user_id"]:
        raise HTTPException(status_code=403, detail="user_id does not match authenticated principal")

    llm = get_llm()
    prompts = get_prompts()
    redis = get_redis()
    if not llm or not prompts:
        raise HTTPException(status_code=503, detail="LLM client not initialized")

    try:
        cid = UUID(character_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid UUID format") from None

    if not content.strip():
        raise HTTPException(status_code=400, detail="Message content cannot be empty")

    if platform not in ("web", "qq", "lark", "internal"):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid platform: {platform}",
        )

    await record_human_activity(redis)

    async with db.session() as session:
        svc = MessageService(
            session=session,
            llm=llm,
            prompts=prompts,
            redis=redis,
        )
        try:
            try:
                result = await svc.handle_user_message(
                    character_id=cid,
                    user_id=user_id,
                    platform=platform,
                    content=content,
                    incognito=incognito,
                )
            except TypeError:
                result = await svc.handle_user_message(
                    character_id=cid,
                    user_id=user_id,
                    platform=platform,
                    content=content,
                )
        except Exception as e:
            logger.error(
                "message_handle_failed",
                character_id=character_id,
                user_id=user_id,
                error=str(e),
                exc_info=True,
            )
            # 500 响应不暴露内部异常详情（与 exceptions.py 策略一致），
            # 完整堆栈已在上方日志带 exc_info 记录
            raise HTTPException(
                status_code=500,
                detail="Internal server error",
            ) from e

    return {
        "data": {
            "conversation_id": str(result["conversation_id"]) if result["conversation_id"] else None,
            "message_id": str(result["message_id"]) if result["message_id"] else None,
            "content": result["content"],
            "tokens": result["tokens"],
            "cost": result["cost"],
            "error": result["error"],
            "memory_cues": result.get("memory_cues") or None,
            "incognito": bool(result.get("incognito", incognito)),
        }
    }


@router.post("/messages/send/stream", dependencies=[Depends(rate_limit("msg_send", 60, 60))])
async def send_message_stream(
    principal: CurrentUser,
    character_id: Annotated[str, Body(...)],
    user_id: Annotated[str, Body(...)],
    platform: Annotated[str, Body()] = "web",
    content: Annotated[str, Body()] = "",
    incognito: Annotated[bool, Body()] = False,
) -> StreamingResponse:
    """SSE Token 级流式发送消息接口（`text/event-stream`）。

    事件协议：
    - `event: delta` -> `data: {"delta": "..."}`
    - `event: done`  -> `data: {"conversation_id", "message_id", "content", "tokens", "cost", "error"}`
    - `event: error` -> `data: {"message": "..."}`
    """
    user_id = user_id.strip()
    if not user_id:
        raise HTTPException(status_code=400, detail="user_id cannot be empty")
    if principal["auth_method"] == "jwt" and user_id != principal["user_id"]:
        raise HTTPException(status_code=403, detail="user_id does not match authenticated principal")

    llm = get_llm()
    prompts = get_prompts()
    redis = get_redis()
    if not llm or not prompts:
        raise HTTPException(status_code=503, detail="LLM client not initialized")

    try:
        cid = UUID(character_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid UUID format") from None

    if not content.strip():
        raise HTTPException(status_code=400, detail="Message content cannot be empty")
    if platform not in ("web", "qq", "lark", "internal"):
        raise HTTPException(status_code=400, detail=f"Invalid platform: {platform}")

    await record_human_activity(redis)

    queue: asyncio.Queue[str | None] = asyncio.Queue(maxsize=256)

    async def _on_delta(delta: str) -> None:
        payload = json.dumps({"delta": delta}, ensure_ascii=False)
        await queue.put(f"event: delta\ndata: {payload}\n\n")

    async def _producer() -> None:
        try:
            async with db.session() as session:
                svc = MessageService(session=session, llm=llm, prompts=prompts, redis=redis)
                try:
                    result = await svc.handle_user_message(
                        character_id=cid,
                        user_id=user_id,
                        platform=platform,
                        content=content,
                        on_delta=_on_delta,
                        incognito=incognito,
                    )
                except TypeError:
                    result = await svc.handle_user_message(
                        character_id=cid,
                        user_id=user_id,
                        platform=platform,
                        content=content,
                        on_delta=_on_delta,
                    )
            done_payload = json.dumps(
                {
                    "conversation_id": str(result["conversation_id"]) if result["conversation_id"] else None,
                    "message_id": str(result["message_id"]) if result["message_id"] else None,
                    "content": result["content"],
                    "tokens": result["tokens"],
                    "cost": result["cost"],
                    "error": result["error"],
                    "memory_cues": result.get("memory_cues") or None,
                    "incognito": bool(result.get("incognito", incognito)),
                },
                ensure_ascii=False,
            )
            await queue.put(f"event: done\ndata: {done_payload}\n\n")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(
                "message_stream_failed",
                character_id=character_id,
                user_id=user_id,
                error=str(exc),
                exc_info=True,
            )
            err_payload = json.dumps({"message": "Internal server error"}, ensure_ascii=False)
            with suppress(asyncio.QueueFull):
                queue.put_nowait(f"event: error\ndata: {err_payload}\n\n")
        finally:
            # 非阻塞投递结束哨兵：若客户端断连导致队列已满，先腾出 1 个槽位避免 await queue.put(None) 永久死锁
            try:
                queue.put_nowait(None)
            except asyncio.QueueFull:
                with suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
                with suppress(asyncio.QueueFull):
                    queue.put_nowait(None)

    async def _event_stream() -> AsyncIterator[str]:
        task = asyncio.create_task(_producer())
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                yield item
        finally:
            if not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    return StreamingResponse(
        _event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/messages/history", response_model=MessageHistoryListOut)
async def get_message_history(
    conversation_id: str,
    user: CurrentUser,
    limit: int = 50,
    before: str | None = None,
) -> dict[str, Any]:
    """获取会话消息历史（支持游标分页）

    Args:
        conversation_id: 会话 UUID
        limit: 返回数量上限（默认 50）
        before: 游标时间（ISO 8601），仅返回该时间点之前的消息

    Returns:
        消息列表（按时间倒序）
    """
    try:
        conv_id = UUID(conversation_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid UUID format") from None

    before_dt = None
    if before:
        before_dt = parse_world_time(before)
        if before_dt is None:
            raise HTTPException(
                status_code=400,
                detail="Invalid 'before' datetime format (use ISO 8601)",
            )

    limit = min(max(limit, 1), 200)
    async with db.session() as session:
        # 会话归属校验：仅会话所属用户可读，防止任意人读取任意用户私信
        conv = await ConversationRepository(session).get_by_id(conv_id)
        if conv is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        if conv.user_id != user["user_id"]:
            raise HTTPException(
                status_code=403,
                detail="Not allowed to access this conversation",
            )
        repo = MessageRepository(session)
        messages = await repo.list_by_conversation(
            conversation_id=conv_id,
            limit=limit,
            before=before_dt,
            order_desc=True,
        )

    return {
        "data": [
            {
                "id": str(m.id),
                "conversation_id": str(m.conversation_id),
                "sender": m.sender,
                "content": m.content,
                "tokens": m.tokens,
                "cost": float(m.cost) if m.cost else None,
                "created_at": m.created_at.isoformat(),
                "share_type": (m.extra_data or {}).get("share_type") if isinstance(m.extra_data, dict) else None,
                "memory_cues": (
                    m.extra_data.get("memory_cues")
                    if isinstance(m.extra_data, dict) and isinstance(m.extra_data.get("memory_cues"), list)
                    else None
                ),
                "incognito": bool(isinstance(m.extra_data, dict) and m.extra_data.get("incognito")),
            }
            for m in messages
        ],
        "total": len(messages),
        "has_more": len(messages) == limit,
    }


@router.get("/conversations", response_model=ConversationsListOut)
async def list_conversations(
    current_user: CurrentUser,
    character_id: str | None = None,
    user_id: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """查询会话列表（仅返回当前用户的会话）

    Args:
        current_user: 当前认证用户（JWT/API Key）
        character_id: 可选，按角色过滤
        user_id: 可选，按用户过滤；与当前用户不一致时拒绝
        limit: 返回数量上限

    Returns:
        会话列表（按 last_message_at 倒序）
    """
    auth_user_id = current_user["user_id"]
    if user_id is not None and user_id != auth_user_id:
        raise HTTPException(status_code=403, detail="Forbidden: cannot access other user's conversations")

    limit = min(max(limit, 1), 200)
    async with db.session() as session:
        if character_id:
            try:
                cid = UUID(character_id)
            except ValueError:
                raise HTTPException(status_code=400, detail="Invalid UUID format") from None
            stmt = (
                select(Conversation)
                .where(
                    Conversation.character_id == cid,
                    Conversation.user_id == auth_user_id,
                )
                .order_by(Conversation.last_message_at.desc().nullslast())
                .limit(limit)
            )
            result = await session.execute(stmt)
            conversations = list(result.scalars())
        else:
            # 无过滤条件：返回当前用户的所有会话（按 last_message_at 倒序）
            stmt = (
                select(Conversation)
                .where(Conversation.user_id == auth_user_id)
                .order_by(Conversation.last_message_at.desc().nullslast())
                .limit(limit)
            )
            result = await session.execute(stmt)
            conversations = list(result.scalars())

    return {
        "data": [
            {
                "id": str(c.id),
                "character_id": str(c.character_id),
                "user_id": c.user_id,
                "platform": c.platform,
                "last_message_at": c.last_message_at.isoformat() if c.last_message_at else None,
                "created_at": c.created_at.isoformat(),
            }
            for c in conversations
        ],
        "total": len(conversations),
    }


@router.get("/messages/stats", response_model=MessageStatsOut)
async def get_message_stats(
    _user: AdminOrOperator,
    character_id: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict[str, Any]:
    """获取消息统计（支持按角色与日期范围过滤，需 admin/operator 权限）。"""
    cid: UUID | None = None
    if character_id:
        try:
            cid = UUID(character_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid UUID format") from None

    start_dt: datetime | None = None
    if start_date:
        start_dt = parse_world_time(start_date)
        if start_dt is None:
            raise HTTPException(status_code=400, detail="Invalid 'start_date' ISO format")

    end_dt: datetime | None = None
    end_is_date_only = False
    if end_date:
        end_trimmed = end_date.strip()
        end_dt = parse_world_time(end_trimmed)
        if end_dt is None:
            raise HTTPException(status_code=400, detail="Invalid 'end_date' ISO format")
        end_is_date_only = len(end_trimmed) == 10 and "T" not in end_trimmed and " " not in end_trimmed

    filters: list[Any] = []
    if cid is not None:
        filters.append(Conversation.character_id == cid)
    if start_dt is not None:
        filters.append(Message.created_at >= start_dt)
    if end_dt is not None:
        if end_is_date_only:
            # 纯日期上界（YYYY-MM-DD）包含当日全天直至次日零点前
            filters.append(Message.created_at < end_dt + timedelta(days=1))
        else:
            filters.append(Message.created_at <= end_dt)

    async with db.session() as session:
        base = (
            select(
                func.count(Message.id).label("total_messages"),
                func.coalesce(func.sum(Message.tokens), 0).label("total_tokens"),
                func.coalesce(func.sum(Message.cost), 0).label("total_cost"),
            )
            .select_from(Message)
            .join(Conversation, Message.conversation_id == Conversation.id)
        )
        if filters:
            base = base.where(*filters)

        row = (await session.execute(base)).one()
        total_messages = int(row.total_messages or 0)
        total_tokens = int(row.total_tokens or 0)
        total_cost = float(row.total_cost or 0)

        by_char_stmt = (
            select(
                Character.name.label("name"),
                func.count(Message.id).label("messages"),
                func.coalesce(func.sum(Message.tokens), 0).label("tokens"),
                func.coalesce(func.sum(Message.cost), 0).label("cost"),
            )
            .select_from(Message)
            .join(Conversation, Message.conversation_id == Conversation.id)
            .join(Character, Conversation.character_id == Character.id)
        )
        if filters:
            by_char_stmt = by_char_stmt.where(*filters)
        by_char_stmt = by_char_stmt.group_by(Character.name)
        try:
            async with savepoint(session):
                char_result = await session.execute(by_char_stmt)
                by_character = {
                    r.name: {
                        "messages": int(r.messages),
                        "tokens": int(r.tokens),
                        "cost": float(r.cost),
                    }
                    for r in char_result
                }
        except Exception as exc:
            logger.warning("message_stats_by_character_failed", error=str(exc))
            by_character = {}

        by_day_stmt = (
            select(
                # 显式按 Asia/Shanghai 切分日界，避免云托管 PG（默认 UTC）出现 8 小时统计错位
                func.to_char(func.timezone("Asia/Shanghai", Message.created_at), "YYYY-MM-DD").label("date"),
                func.count(Message.id).label("messages"),
                func.coalesce(func.sum(Message.tokens), 0).label("tokens"),
                func.coalesce(func.sum(Message.cost), 0).label("cost"),
            )
            .select_from(Message)
            .join(Conversation, Message.conversation_id == Conversation.id)
        )
        if filters:
            by_day_stmt = by_day_stmt.where(*filters)
        by_day_stmt = by_day_stmt.group_by("date").order_by("date")
        try:
            async with savepoint(session):
                day_result = await session.execute(by_day_stmt)
                by_day = {
                    r.date: {
                        "messages": int(r.messages),
                        "tokens": int(r.tokens),
                        "cost": float(r.cost),
                    }
                    for r in day_result
                }
        except Exception as exc:
            logger.warning("message_stats_by_day_failed", error=str(exc))
            by_day = {}

    return {
        "total_messages": total_messages,
        "total_tokens": total_tokens,
        "total_cost": total_cost,
        "by_character": by_character,
        "by_day": by_day,
    }
