"""API Key 管理器：本地内存 + Redis 共享存储（SHA-256 哈希索引，支持多副本 API 鉴权）。"""

from __future__ import annotations

import hashlib
import json
import secrets
from datetime import UTC, datetime
from typing import Any

from structlog import get_logger

from src.auth.roles import ALL_ROLES, ROLE_VIEWER

logger = get_logger(__name__)

_API_KEY_PREFIX = "sk-"
_REDIS_KEYS_HASH = "auth:api_keys"


def _hash_key(raw_key: str) -> str:
    """对原始 API Key 取 SHA-256 摘要，避免明文落入 Redis。"""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


class APIKeyManager:
    """API Key 管理器：同步接口兼容本地单测，异步接口支持多副本 Redis 共享。"""

    def __init__(self) -> None:
        self._keys: dict[str, dict[str, Any]] = {}
        # 记录已持久化到 Redis 的 Key，校验时以 Redis 为撤销真相源，防止多副本撤销漂移
        self._redis_backed: set[str] = set()

    def generate_key(self, user_id: str, role: str = ROLE_VIEWER) -> str:
        """生成新 API Key 并写入本地映射（角色归一化并校验合法角色白名单）。"""
        cleaned_role = str(role or "").strip().lower()
        normalized_role = cleaned_role if cleaned_role in ALL_ROLES else ROLE_VIEWER
        random_part = secrets.token_urlsafe(32)
        key = f"{_API_KEY_PREFIX}{random_part}"

        self._keys[key] = {
            "user_id": user_id,
            "role": normalized_role,
            "created_at": datetime.now(UTC),
        }
        logger.info("api_key_generated", user_id=user_id, role=normalized_role)
        return key

    def validate_key(self, key: str) -> dict[str, Any] | None:
        """同步校验本地内存中的 API Key。"""
        info = self._keys.get(key)
        if info is None:
            return None
        return dict(info)

    def revoke_key(self, key: str) -> bool:
        """同步撤销本地内存中的 API Key。"""
        self._redis_backed.discard(key)
        if key not in self._keys:
            return False
        del self._keys[key]
        logger.info("api_key_revoked", key_prefix=key[:8])
        return True

    async def generate_key_async(self, user_id: str, role: str = ROLE_VIEWER, *, redis: Any | None = None) -> str:
        """生成 API Key 并持久化哈希元数据至 Redis，供多副本 API 共享校验。"""
        key = self.generate_key(user_id, role=role)
        store = redis
        if store is None:
            from src.runtime import get_redis

            store = get_redis()
        if store is not None:
            record = {
                "user_id": user_id,
                "role": self._keys[key]["role"],
                "created_at": self._keys[key]["created_at"].isoformat(),
            }
            try:
                await store.hset(_REDIS_KEYS_HASH, _hash_key(key), json.dumps(record, ensure_ascii=False))
            except Exception:
                # 持久化至 Redis 失败时回滚本地内存表，防止单副本残留未返回且未同步的幽灵 Key
                self._keys.pop(key, None)
                raise
            self._redis_backed.add(key)
        return key

    async def validate_key_async(self, key: str, *, redis: Any | None = None) -> dict[str, Any] | None:
        """校验 API Key：Redis 托管 Key 以共享存储为准（防多副本已撤销 Key 仍放行）。"""
        if not key:
            return None

        store = redis
        if store is None:
            from src.runtime import get_redis

            store = get_redis()

        # 非 Redis 托管的本地内存 Key（单测同步生成或无 Redis 降级）直接走本地表
        if key not in self._redis_backed:
            local = self.validate_key(key)
            if local is not None:
                return local

        if store is None:
            return self.validate_key(key)

        try:
            raw = await store.hget(_REDIS_KEYS_HASH, _hash_key(key))
        except Exception as exc:
            logger.warning("api_key_redis_lookup_failed", error=str(exc))
            return None
        if not raw:
            # 若此前由本实例签发且托管在 Redis，说明已被其他副本撤销，同步剔除本地缓存
            if key in self._redis_backed:
                self._redis_backed.discard(key)
                self._keys.pop(key, None)
            return None
        try:
            data = json.loads(raw.decode("utf-8") if isinstance(raw, bytes | bytearray) else str(raw))
        except (json.JSONDecodeError, TypeError):
            return None
        if not isinstance(data, dict) or "user_id" not in data:
            return None
        raw_role = str(data.get("role", ROLE_VIEWER) or "").strip().lower()
        return {
            "user_id": str(data["user_id"]),
            "role": raw_role if raw_role in ALL_ROLES else ROLE_VIEWER,
            "created_at": data.get("created_at"),
        }

    async def revoke_key_async(self, key: str, *, redis: Any | None = None) -> bool:
        """撤销 API Key（同时清理本地缓存与 Redis 哈希）。"""
        local_removed = self.revoke_key(key)
        store = redis
        if store is None:
            from src.runtime import get_redis

            store = get_redis()
        remote_removed = False
        if store is not None and key:
            try:
                remote_removed = bool(await store.hdel(_REDIS_KEYS_HASH, _hash_key(key)))
            except Exception as exc:
                logger.warning("api_key_redis_revoke_failed", error=str(exc))
        return local_removed or remote_removed


# 模块级单例
api_key_manager = APIKeyManager()
