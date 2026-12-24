"""管理端运行时配置路由模块（从 api/admin.py 抽离）。"""

from __future__ import annotations

import types
from typing import Annotated, Any, get_args, get_origin

from fastapi import APIRouter, Body, Depends, HTTPException

from src.auth.rbac import require_role
from src.config import Settings, settings
from src.config_runtime import (
    RuntimeConfig,
)
from src.config_runtime import (
    get_runtime_config as _get_runtime_config_singleton,
)
from src.config_runtime import (
    reset_runtime_config as _reset_runtime_config_item,
)
from src.config_runtime import (
    update_runtime_config as _update_runtime_config_items,
)
from src.runtime import get_redis
from src.schemas.api_out import FlexibleOut

router = APIRouter()

Admin = Annotated[dict[str, Any], Depends(require_role("admin"))]
AdminOrOperator = Annotated[dict[str, Any], Depends(require_role("admin", "operator"))]
BodyDict = Annotated[dict[str, Any], Body(...)]

_env_defaults: Settings | None = None


def _get_env_defaults() -> Settings:
    """获取环境变量默认值（延迟实例化、单例缓存，避免与测试环境冲突）。"""
    global _env_defaults
    if _env_defaults is None:
        _env_defaults = Settings()  # type: ignore[call-arg]
    return _env_defaults


def _unwrap_optional(annotation: Any) -> Any:
    """解包 Optional[X] 注解为 X（RuntimeConfig 字段均为 X | None 形式）。"""
    if get_origin(annotation) is types.UnionType:
        args = [a for a in get_args(annotation) if a is not type(None)]
        if len(args) == 1:
            return args[0]
    return annotation


# 配置项中文说明（供前端展示）
_CONFIG_LABELS = {
    "share_cooldown_seconds": "分享冷却时间（秒）",
    "share_daily_limit": "每日分享上限",
    "share_probability_action": "Action 分享概率",
    "share_probability_mood": "情绪分享概率",
    "share_probability_location": "位置变化分享概率",
    "share_probability_routine": "日常行为分享概率",
    "memory_llm_scoring_enabled": "LLM 记忆评分",
    "world_tick_seconds": "世界 Tick 间隔（秒）",
    "world_tick_minutes": "每 World Tick 推进虚拟分钟数",
    "character_tick_seconds": "角色 Tick 间隔（秒）",
    "character_max_concurrent": "角色并发上限",
    "llm_daily_budget_usd": "LLM 日预算（美元）",
    "idle_autopause_minutes": "空闲自动降频阈值（分钟，0=禁用）",
    "world_clock_mode": "世界时钟模式（accelerated / realtime）",
    "story_director_enabled": "启用轻量小镇故事导演",
    "log_level": "日志级别",
}


@router.get("/config", response_model=FlexibleOut)
async def get_runtime_config(user: AdminOrOperator) -> dict[str, Any]:
    """获取运行时配置（环境变量默认值 + Redis 覆盖值）。"""
    config = _get_runtime_config_singleton()
    defaults = _get_env_defaults()

    result = []
    for key, field in RuntimeConfig.model_fields.items():
        default_val = getattr(defaults, key)
        override_val = getattr(config, key)
        current_val = getattr(settings, key)
        base = _unwrap_optional(field.annotation)
        result.append(
            {
                "key": key,
                "label": _CONFIG_LABELS.get(key, key),
                "type": ("bool" if base is bool else "int" if base is int else "float" if base is float else "str"),
                "default": default_val,
                "current": current_val,
                "overridden": override_val is not None,
            }
        )

    return {"data": result, "total": len(result)}


@router.put("/config", response_model=FlexibleOut)
async def update_runtime_config(
    updates: BodyDict,
    user: Admin,
) -> dict[str, Any]:
    """更新运行时配置（写入 Redis 覆盖值，无需重启）。"""
    redis = get_redis()
    if not redis:
        raise HTTPException(500, "Redis not available for config override")

    try:
        updated = await _update_runtime_config_items(redis, updates)
    except ValueError as e:
        raise HTTPException(400, f"配置校验失败: {e}") from e

    data = [{"key": k, "value": v, "label": _CONFIG_LABELS.get(k, k)} for k, v in updated.items()]
    return {
        "success": True,
        "updated": len(data),
        "data": data,
    }


@router.delete("/config/{key}", response_model=FlexibleOut)
async def reset_config_item(key: str, user: Admin) -> dict[str, Any]:
    """重置单个配置项为默认值（删除 Redis 覆盖）。"""
    redis = get_redis()
    if not redis:
        raise HTTPException(500, "Redis not available")

    if key not in RuntimeConfig.model_fields:
        raise HTTPException(400, f"Unknown config key: {key}")

    try:
        default_val = await _reset_runtime_config_item(redis, key)
    except KeyError as e:
        raise HTTPException(400, str(e)) from e

    return {"success": True, "key": key, "reset_to": default_val}
