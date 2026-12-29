"""通知中心 API 路由（基于 Redis Hash + ZSet 按 ID 幂等操作）。"""

import json
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, HTTPException
from structlog import get_logger

from src.auth import get_current_user
from src.messaging.share_preferences import (
    UserSharePreferences,
    get_user_share_preferences,
    save_user_share_preferences,
)
from src.runtime import (
    count_unread_notifications,
    fetch_notifications,
    get_redis,
    notification_index_key,
    notification_items_key,
    notification_key,
    notification_unread_key,
    notification_unread_ready_key,
)
from src.runtime import (
    create_notification as create_notification_record,
)
from src.schemas.api_out import (
    NotificationCreatedOut,
    NotificationDeletedOut,
    NotificationMarkedOut,
    NotificationsClearedOut,
    NotificationsListOut,
    NotificationsMarkedAllOut,
    SharePreferencesOut,
)
from src.security.rate_limit_dep import rate_limit

router = APIRouter(prefix="/api/v1/notifications", tags=["notifications"])
logger = get_logger(__name__)

CurrentUser = Annotated[dict[str, Any], Depends(get_current_user)]
BodyDict = Annotated[dict[str, Any], Body(...)]
_ALLOWED_NOTIFICATION_TYPES = frozenset({"share", "system", "character", "qq"})
_MAX_NOTIFICATION_TITLE_CHARS = 120
_MAX_NOTIFICATION_CONTENT_CHARS = 1000


@router.get("", response_model=NotificationsListOut)
async def list_notifications(
    user: CurrentUser,
    limit: int = 50,
    unread_only: bool = False,
) -> dict[str, Any]:
    """按时间倒序获取当前用户通知列表。"""
    user_id = user["user_id"]
    limit = min(max(limit, 1), 200)
    redis = get_redis()
    if redis is None:
        raise HTTPException(503, "Redis not available")

    notifications = await fetch_notifications(redis, user_id, limit=limit, unread_only=unread_only)
    if hasattr(redis, "scard") and hasattr(redis, "exists"):
        unread_count = await count_unread_notifications(redis, user_id)
    else:
        unread_count = sum(1 for n in notifications if not n.get("read"))
    return {
        "data": notifications,
        "total": len(notifications),
        "unread": unread_count,
    }


@router.post(
    "",
    response_model=NotificationCreatedOut,
    dependencies=[Depends(rate_limit("notifications_create", 30, 60))],
)
async def create_notification(
    payload: BodyDict,
    user: CurrentUser,
) -> dict[str, Any]:
    """创建一条用户通知（含类型白名单、长度钳制与限流，防止大载荷撑爆 Redis noeviction 内存）。"""
    user_id = user["user_id"]
    raw_type = str(payload.get("type") or "system").strip().lower()
    notif_type = raw_type if raw_type in _ALLOWED_NOTIFICATION_TYPES else "system"
    title = str(payload.get("title") or "通知").strip()[:_MAX_NOTIFICATION_TITLE_CHARS] or "通知"
    content = str(payload.get("content") or "").strip()[:_MAX_NOTIFICATION_CONTENT_CHARS]
    character_id = str(payload["character_id"]).strip()[:64] if payload.get("character_id") else None
    character_name = str(payload["character_name"]).strip()[:64] if payload.get("character_name") else None

    try:
        notif = await create_notification_record(
            user_id=user_id,
            notif_type=notif_type,
            title=title,
            content=content,
            character_id=character_id,
            character_name=character_name,
        )
    except RuntimeError as exc:
        raise HTTPException(503, "Redis not available") from exc
    return {"data": notif}


@router.get("/preferences", response_model=SharePreferencesOut)
async def get_share_preferences(user: CurrentUser) -> dict[str, Any]:
    """获取当前用户的主动分享免打扰与静音偏好。"""
    prefs = await get_user_share_preferences(get_redis(), user["user_id"])
    return prefs.model_dump()


@router.put("/preferences", response_model=SharePreferencesOut)
async def update_share_preferences(
    body: Annotated[UserSharePreferences, Body(...)],
    user: CurrentUser,
) -> dict[str, Any]:
    """更新当前用户的主动分享免打扰时段、按角色静音名单与自适应退避开关。"""
    redis = get_redis()
    if redis is None:
        raise HTTPException(503, "Redis not available")
    saved = await save_user_share_preferences(redis, user["user_id"], body)
    return saved.model_dump()


@router.put("/{notif_id}/read", response_model=NotificationMarkedOut)
async def mark_notification_read(
    notif_id: str,
    user: CurrentUser,
) -> dict[str, Any]:
    """按通知 ID 幂等标记已读。"""
    user_id = user["user_id"]
    redis = get_redis()
    if redis is None:
        raise HTTPException(503, "Redis not available")

    items_key = notification_items_key(user_id)
    raw = await redis.hget(items_key, notif_id)
    if raw is None:
        raise HTTPException(404, f"Notification {notif_id} not found")
    try:
        notif = json.loads(raw)
    except (json.JSONDecodeError, TypeError) as exc:
        raise HTTPException(404, f"Notification {notif_id} corrupted") from exc
    if not isinstance(notif, dict):
        raise HTTPException(404, f"Notification {notif_id} corrupted")
    notif["read"] = True
    await redis.hset(items_key, notif_id, json.dumps(notif, ensure_ascii=False))
    if hasattr(redis, "srem"):
        await redis.srem(notification_unread_key(user_id), notif_id)
    return {"success": True, "id": notif_id}


@router.put("/read-all", response_model=NotificationsMarkedAllOut)
async def mark_all_notifications_read(
    user: CurrentUser,
) -> dict[str, Any]:
    """批量标记当前用户所有通知为已读。"""
    user_id = user["user_id"]
    redis = get_redis()
    if redis is None:
        raise HTTPException(503, "Redis not available")

    items_key = notification_items_key(user_id)
    raw_map = await redis.hgetall(items_key)
    updated = 0
    updates: dict[str, str] = {}
    for notif_id, raw in raw_map.items():
        key_str = notif_id.decode("utf-8") if isinstance(notif_id, bytes | bytearray) else str(notif_id)
        try:
            notif = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(notif, dict):
            continue
        if not notif.get("read"):
            notif["read"] = True
            updates[key_str] = json.dumps(notif, ensure_ascii=False)
            updated += 1

    if updates:
        await redis.hset(items_key, mapping=updates)  # type: ignore[arg-type]
    await redis.delete(notification_unread_key(user_id))
    if hasattr(redis, "set"):
        await redis.set(notification_unread_ready_key(user_id), "1")
    return {"success": True, "updated": updated}


@router.delete("/{notif_id}", response_model=NotificationDeletedOut)
async def delete_notification(
    notif_id: str,
    user: CurrentUser,
) -> dict[str, Any]:
    """按通知 ID 删除单条通知。"""
    user_id = user["user_id"]
    redis = get_redis()
    if redis is None:
        raise HTTPException(503, "Redis not available")

    items_key = notification_items_key(user_id)
    index_key = notification_index_key(user_id)
    removed = await redis.hdel(items_key, notif_id)
    await redis.zrem(index_key, notif_id)
    if hasattr(redis, "srem"):
        await redis.srem(notification_unread_key(user_id), notif_id)
    if not removed:
        raise HTTPException(404, f"Notification {notif_id} not found")
    return {"success": True, "id": notif_id}


@router.delete("", response_model=NotificationsClearedOut)
async def clear_all_notifications(
    user: CurrentUser,
) -> dict[str, Any]:
    """清除当前用户所有通知。"""
    user_id = user["user_id"]
    redis = get_redis()
    if redis is None:
        raise HTTPException(503, "Redis not available")
    await redis.delete(
        notification_items_key(user_id),
        notification_index_key(user_id),
        notification_unread_key(user_id),
        notification_key(user_id),
    )
    if hasattr(redis, "set"):
        await redis.set(notification_unread_ready_key(user_id), "1")
    return {"success": True}
