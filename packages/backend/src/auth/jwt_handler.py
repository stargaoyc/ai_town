"""JWT 令牌签发与验证（基于 PyJWT，显式算法白名单防 alg 混淆）。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import jwt
from fastapi import HTTPException
from structlog import get_logger

from src.auth.roles import ALL_ROLES, ROLE_VIEWER
from src.config import settings

logger = get_logger(__name__)


class JWTHandler:
    """JWT 处理器 - 生成与验证 JSON Web Token"""

    def __init__(self, secret: str, algorithm: str, expire_hours: int) -> None:
        self.secret = secret
        self.algorithm = algorithm
        self.expire_hours = expire_hours

    def create_token(self, user_id: str, claims: dict[str, Any] | None = None) -> str:
        """生成 JWT

        Args:
            user_id: 用户标识（写入 `sub` 声明）
            claims: 额外自定义声明（可选，会合并进 payload）

        Returns:
            编码后的 JWT 字符串
        """
        now = datetime.now(UTC)
        payload: dict[str, Any] = {
            "sub": user_id,
            "iat": now,
            "exp": now + timedelta(hours=self.expire_hours),
            "role": _resolve_role(user_id),
            "jti": uuid4().hex,
        }
        if claims:
            payload.update(claims)

        token = jwt.encode(payload, self.secret, algorithm=self.algorithm)
        logger.debug("jwt_created", user_id=user_id)
        return str(token)

    def decode_token(self, token: str) -> dict[str, Any]:
        """解码并验证 JWT

        Args:
            token: JWT 字符串

        Returns:
            解码后的 payload dict

        Raises:
            HTTPException: 401 当 token 过期、签名无效或格式错误
        """
        try:
            payload: dict[str, Any] = jwt.decode(
                token,
                self.secret,
                algorithms=[self.algorithm],
            )
        except jwt.PyJWTError as e:
            logger.warning("jwt_decode_failed", error=str(e))
            raise HTTPException(
                status_code=401,
                detail="Not authenticated",
            ) from e
        return payload


# 模块级单例 - 从 settings 读取配置
_handler = JWTHandler(
    secret=settings.jwt_secret,
    algorithm=settings.jwt_algorithm,
    expire_hours=settings.jwt_expire_hours,
)


def _resolve_role(user_id: str) -> str:
    """根据用户名解析 RBAC 角色（大小写无关归一化并校验合法角色白名单，非法项回退 viewer）。"""
    raw = settings.rbac_roles
    if not raw:
        return ROLE_VIEWER
    mapping: dict[str, str] = {}
    for item in raw.split(","):
        item = item.strip()
        if not item or ":" not in item:
            continue
        name, role = item.split(":", 1)
        cleaned_role = role.strip().lower()
        mapping[name.strip()] = cleaned_role if cleaned_role in ALL_ROLES else ROLE_VIEWER
    return mapping.get(user_id, ROLE_VIEWER)


def create_token(user_id: str, claims: dict[str, Any] | None = None) -> str:
    """模块级便捷函数 - 生成 JWT（委托给单例 _handler）"""
    return _handler.create_token(user_id, claims)


def decode_token(token: str) -> dict[str, Any]:
    """模块级便捷函数 - 解码验证 JWT（委托给单例 _handler）"""
    return _handler.decode_token(token)
