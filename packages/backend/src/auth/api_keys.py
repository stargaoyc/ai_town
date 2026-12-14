"""API Key 管理器（进程内内存存储，权限按 RBAC role 绑定）。"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from typing import Any

from structlog import get_logger

from src.auth.roles import ROLE_VIEWER

logger = get_logger(__name__)

# API Key 前缀
_API_KEY_PREFIX = "sk-"


class APIKeyManager:
    """API Key 管理器 - 内存单例"""

    def __init__(self) -> None:
        self._keys: dict[str, dict[str, Any]] = {}

    def generate_key(self, user_id: str, role: str = ROLE_VIEWER) -> str:
        """生成新的 API Key

        Args:
            user_id: 关联的用户标识
            role: 绑定的 RBAC 角色（默认 viewer，最小权限）

        Returns:
            `sk-` 前缀的 API Key 字符串
        """
        # 生成 32 字节随机串（urlsafe 编码约 43 字符）
        random_part = secrets.token_urlsafe(32)
        key = f"{_API_KEY_PREFIX}{random_part}"

        self._keys[key] = {
            "user_id": user_id,
            "role": role,
            "created_at": datetime.now(UTC),
        }
        logger.info("api_key_generated", user_id=user_id, role=role)
        return key

    def validate_key(self, key: str) -> dict[str, Any] | None:
        """验证 API Key

        Args:
            key: API Key 字符串

        Returns:
            key 关联的 info dict（含 user_id/role/created_at），无效返回 None
        """
        info = self._keys.get(key)
        if info is None:
            return None
        # 返回副本，避免外部修改内部状态
        return dict(info)

    def revoke_key(self, key: str) -> bool:
        """撤销 API Key

        Args:
            key: API Key 字符串

        Returns:
            是否成功撤销（key 不存在返回 False）
        """
        if key not in self._keys:
            return False
        del self._keys[key]
        logger.info("api_key_revoked", key_prefix=key[:8])
        return True


# 模块级单例
api_key_manager = APIKeyManager()
