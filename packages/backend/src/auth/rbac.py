"""RBAC 角色权限与资源归属校验。

JWT 与 API Key 解析出统一角色后共用同一套权限比对与归属断言逻辑。
"""

from collections.abc import Callable, Coroutine
from typing import Annotated, Any

from fastapi import Depends, HTTPException, Request

from src.auth.middleware import get_current_user
from src.auth.roles import ROLE_ADMIN, ROLE_OPERATOR, ROLE_VIEWER

# 聚合类端点（跨用户读）所需角色：去重前该常量在 characters.py 与 memory.py
# 各存一份，改一处漏一处就会造成权限判定不一致
PRIVILEGED_ROLES = frozenset({ROLE_ADMIN, ROLE_OPERATOR})


async def principal_with_role(request: Request) -> dict[str, Any]:
    """鉴权并返回带角色的主体

    Returns:
        {"user_id", "auth_method", "role"}；未携带角色信息时按最小权限 viewer
    """
    user = await get_current_user(request)
    return {"user_id": user["user_id"], "auth_method": user["auth_method"], "role": user.get("role", ROLE_VIEWER)}


# 依赖类型别名（规避 B008：不在函数默认参数中调用 Depends）
PrincipalWithRole = Annotated[dict[str, Any], Depends(principal_with_role)]


def require_role(*roles: str) -> Callable[[Request], Coroutine[Any, Any, dict[str, Any]]]:
    """要求调用方具有指定角色之一

    JWT 与 API Key 均可满足：JWT 取 role claim，API Key 取签发/配置时
    绑定的角色。此前只认 JWT，等于把机器客户端挡在所有受保护端点之外。

    用法：
        @router.delete("/api/v1/characters/{id}")
        async def delete_character(id: UUID, user=Depends(require_role("admin"))):
            ...
    """

    async def dependency(request: Request) -> dict[str, Any]:
        principal = await principal_with_role(request)
        role = principal["role"]
        if role not in roles:
            raise HTTPException(
                status_code=403,
                detail=f"Insufficient permissions. Required: {roles}, have: {role}",
            )
        return principal

    return dependency


def is_privileged(principal: dict[str, Any]) -> bool:
    """主体是否具特权角色——用于「按归属过滤」而非「直接拒绝」的聚合端点"""
    return principal["role"] in PRIVILEGED_ROLES


def assert_owner_or_privileged(principal: dict[str, Any], resource_user_id: str) -> None:
    """断言主体为资源归属人或特权角色，否则抛出 403。"""
    if resource_user_id == principal["user_id"]:
        return
    if principal["role"] in PRIVILEGED_ROLES:
        return
    raise HTTPException(status_code=403, detail="无权访问其他用户的资源")
