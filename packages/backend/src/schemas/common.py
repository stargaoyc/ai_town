"""API 响应公共模型（供 OpenAPI 导出与前端契约生成）。"""

from __future__ import annotations

from pydantic import BaseModel


class SuccessOut(BaseModel):
    """通用操作成功响应"""

    success: bool


class SuccessIdOut(BaseModel):
    """操作成功 + 目标 ID"""

    success: bool
    id: str


class SuccessUpdatedOut(BaseModel):
    """操作成功 + 影响条数"""

    success: bool
    updated: int
