"""用户侧主动分享偏好、免打扰时段与自适应防打扰退避（Quiet Hours & Adaptive Backoff）。

Redis 存储结构：
- `user:share_prefs:{user_id}` (JSON String): 用户免打扰时段、按角色静音名单与自适应退避开关
- `user:share_ignored:{user_id}:{character_id}` (String Counter, TTL 14d): 连续未回复的主动分享次数
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field
from structlog import get_logger

from src.config import settings
from src.core.clock import WORLD_TIMEZONE

logger = get_logger(__name__)

_PREFS_KEY_PREFIX = "user:share_prefs:"
_IGNORED_KEY_PREFIX = "user:share_ignored:"
_IGNORED_TTL_SECONDS = 14 * 86400


class UserSharePreferences(BaseModel):
    """用户侧主动分享防打扰偏好。"""

    quiet_hours_enabled: bool = False
    quiet_start_hour: int = Field(default=23, ge=0, le=23)
    quiet_end_hour: int = Field(default=8, ge=0, le=23)
    muted_characters: list[str] = Field(default_factory=list)
    adaptive_backoff_enabled: bool = True


def is_in_quiet_hours(prefs: UserSharePreferences, now: datetime | None = None) -> bool:
    """判断当前本地时间是否处于用户设定的免打扰时段（支持跨午夜区间，如 23:00-08:00）。"""
    if not prefs.quiet_hours_enabled:
        return False
    local_now = now or datetime.now(WORLD_TIMEZONE)
    hour = local_now.hour
    start, end = prefs.quiet_start_hour, prefs.quiet_end_hour
    if start == end:
        return True
    if start < end:
        return start <= hour < end
    # 跨午夜区间（例如 23..8 -> 23, 0, 1, ..., 7）
    return hour >= start or hour < end


async def get_user_share_preferences(redis: Any | None, user_id: str) -> UserSharePreferences:
    """从 Redis 加载用户主动分享偏好；Redis 不可用或未配置时返回默认值。"""
    if redis is None or not user_id:
        return UserSharePreferences()
    try:
        raw = await redis.get(f"{_PREFS_KEY_PREFIX}{user_id}")
        if not raw:
            return UserSharePreferences()
        text = raw.decode("utf-8") if isinstance(raw, bytes | bytearray) else str(raw)
        data = json.loads(text)
        return UserSharePreferences.model_validate(data)
    except Exception as exc:
        logger.debug("share_preferences_load_failed", user_id=user_id, error=str(exc))
        return UserSharePreferences()


async def save_user_share_preferences(
    redis: Any,
    user_id: str,
    prefs: UserSharePreferences,
) -> UserSharePreferences:
    """持久化用户主动分享偏好至 Redis。"""
    deduped_muted = list(dict.fromkeys(cid.strip() for cid in prefs.muted_characters if cid and cid.strip()))
    normalized = prefs.model_copy(update={"muted_characters": deduped_muted[:100]})
    await redis.set(f"{_PREFS_KEY_PREFIX}{user_id}", normalized.model_dump_json())
    return normalized


async def should_suppress_share(
    redis: Any | None,
    user_id: str,
    character_id: str,
    *,
    now: datetime | None = None,
) -> tuple[bool, str | None]:
    """判定是否应对该用户压制本条主动分享。

    依次检查：角色静音 -> 用户免打扰时段 -> 连续忽略自适应退避。
    """
    if redis is None:
        return False, None
    prefs = await get_user_share_preferences(redis, user_id)
    if character_id in prefs.muted_characters:
        return True, "character_muted"
    if is_in_quiet_hours(prefs, now=now):
        return True, "quiet_hours"

    max_ignored = settings.share_adaptive_max_ignored
    if prefs.adaptive_backoff_enabled and max_ignored > 0:
        try:
            raw = await redis.get(f"{_IGNORED_KEY_PREFIX}{user_id}:{character_id}")
            if raw is not None:
                text = (raw.decode("utf-8") if isinstance(raw, bytes | bytearray) else str(raw)).strip().strip('"')
                if text and int(text) >= max_ignored:
                    return True, "adaptive_backoff"
        except Exception as exc:
            logger.debug("share_ignored_check_failed", user_id=user_id, error=str(exc))
    return False, None


async def record_share_sent_to_user(redis: Any | None, user_id: str, character_id: str) -> None:
    """向用户发出主动分享后递增连续未回复计数（用户回复时清零）。"""
    if redis is None or not user_id or not character_id:
        return
    key = f"{_IGNORED_KEY_PREFIX}{user_id}:{character_id}"
    try:
        if hasattr(redis, "pipeline") and hasattr(redis, "incr") and hasattr(redis, "expire"):
            pipe = redis.pipeline(transaction=False)
            pipe.incr(key)
            pipe.expire(key, _IGNORED_TTL_SECONDS)
            await pipe.execute()
            return
        if hasattr(redis, "incr"):
            await redis.incr(key)
        else:
            raw = await redis.get(key)
            if raw is not None:
                raw_text = (raw.decode("utf-8") if isinstance(raw, bytes | bytearray) else str(raw)).strip().strip('"')
                try:
                    cur = int(raw_text) if raw_text else 0
                except ValueError:
                    cur = 0
            else:
                cur = 0
            await redis.set(key, str(cur + 1))
        if hasattr(redis, "expire"):
            await redis.expire(key, _IGNORED_TTL_SECONDS)
    except Exception as exc:
        logger.debug("share_ignored_incr_failed", user_id=user_id, error=str(exc))


async def reset_share_ignored(redis: Any | None, user_id: str, character_id: str) -> None:
    """用户主动发消息给角色时清零连续忽略计数，恢复该角色的主动分享资格。"""
    if redis is None or not user_id or not character_id:
        return
    try:
        await redis.delete(f"{_IGNORED_KEY_PREFIX}{user_id}:{character_id}")
    except Exception as exc:
        logger.debug("share_ignored_reset_failed", user_id=user_id, error=str(exc))
