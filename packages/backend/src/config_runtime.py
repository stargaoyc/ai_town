"""运行时可热更新配置（Redis 持久化 + Pydantic 校验 + 跨副本事件广播）。"""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, Field, model_validator
from redis.asyncio import Redis
from structlog import get_logger

from src.config import Settings, settings

logger = get_logger(__name__)

# Redis 中存储运行时覆盖的 Key
_CONFIG_OVERRIDES_KEY = "config:overrides"
# 涉及世界时钟推进节奏的配置键：热更新或重置时需清空 char:wakeup:schedule 立即重算唤醒
_CLOCK_PACE_CONFIG_KEYS = frozenset({"world_tick_seconds", "world_tick_minutes", "world_clock_mode"})


class RuntimeConfig(BaseModel):
    """运行时可热更新的配置项（从 Redis 加载，Pydantic 校验类型）

    这些配置项可通过 PUT /api/v1/admin/config 热更新，无需重启。
    其他配置项（如 jwt_secret、openai_api_key）必须重启才能变更。

    字段默认值统一为 None（未覆盖）：Settings 是唯一默认值真相源，
    本模型只记录「管理员显式设置的覆盖值」，避免两套默认值漂移。
    """

    share_cooldown_seconds: int | None = Field(default=None, description="分享冷却时间（秒）")
    share_daily_limit: int | None = Field(default=None, description="每日分享上限")
    share_probability_action: float | None = Field(default=None, description="Action 分享概率")
    share_probability_mood: float | None = Field(default=None, description="情绪分享概率")
    share_probability_location: float | None = Field(default=None, description="位置变化分享概率")
    share_probability_routine: float | None = Field(default=None, description="日常行为分享概率")
    memory_llm_scoring_enabled: bool | None = Field(default=None, description="LLM 记忆评分")
    world_tick_seconds: int | None = Field(default=None, description="世界 Tick 间隔（秒）")
    world_tick_minutes: float | None = Field(default=None, description="每 World Tick 推进虚拟分钟数")
    character_tick_seconds: int | None = Field(default=None, description="角色 Tick 间隔（秒）")
    character_max_concurrent: int | None = Field(default=None, description="角色并发上限")
    llm_daily_budget_usd: float | None = Field(default=None, description="LLM 日预算（美元）")
    idle_autopause_minutes: int | None = Field(default=None, description="空闲自动降频阈值（分钟，0=禁用）")
    world_clock_mode: str | None = Field(default=None, description="世界时钟模式（accelerated / realtime）")
    story_director_enabled: bool | None = Field(default=None, description="启用轻量小镇故事导演")
    log_level: str | None = Field(default=None, description="日志级别")

    @model_validator(mode="after")
    def validate_ranges(self) -> RuntimeConfig:
        """校验配置项取值范围（None 表示未覆盖，跳过校验）"""
        if self.share_cooldown_seconds is not None and self.share_cooldown_seconds < 0:
            raise ValueError("share_cooldown_seconds 不能为负数")
        if self.share_daily_limit is not None and self.share_daily_limit < 0:
            raise ValueError("share_daily_limit 不能为负数")
        for prob_key in (
            "share_probability_action",
            "share_probability_mood",
            "share_probability_location",
            "share_probability_routine",
        ):
            val = getattr(self, prob_key)
            if val is not None and not 0 <= val <= 1:
                raise ValueError(f"{prob_key} 必须在 0-1 之间")
        if self.world_tick_seconds is not None and self.world_tick_seconds < 5:
            raise ValueError("world_tick_seconds 不能小于 5 秒")
        if self.world_tick_minutes is not None and not 0.5 <= self.world_tick_minutes <= 120:
            raise ValueError("world_tick_minutes 必须在 0.5-120 分钟之间")
        if self.character_tick_seconds is not None and self.character_tick_seconds < 5:
            raise ValueError("character_tick_seconds 不能小于 5 秒")
        if self.character_max_concurrent is not None and self.character_max_concurrent < 1:
            raise ValueError("character_max_concurrent 不能小于 1")
        if self.llm_daily_budget_usd is not None and self.llm_daily_budget_usd < 0:
            raise ValueError("llm_daily_budget_usd 不能为负数")
        if self.idle_autopause_minutes is not None and self.idle_autopause_minutes < 0:
            raise ValueError("idle_autopause_minutes 不能为负数")
        if self.world_clock_mode is not None and self.world_clock_mode not in ("accelerated", "realtime"):
            raise ValueError("world_clock_mode 必须是 accelerated 或 realtime")
        if self.log_level is not None and self.log_level not in ("debug", "info", "warning", "error"):
            raise ValueError("log_level 必须是 debug/info/warning/error")
        return self

    def to_overrides_dict(self) -> dict[str, Any]:
        """转换为 Redis 存储格式（仅包含被覆盖的值，None 表示未覆盖不落盘）"""
        return {k: v for k, v in self.model_dump().items() if v is not None}

    def apply_to_settings(self, settings_obj: Settings) -> None:
        """将覆盖值同步到 settings 并通知已构造的运行期组件。"""
        for key, value in self.model_dump().items():
            if value is not None:
                setattr(settings_obj, key, value)
                self._apply_component(key, value)

    @staticmethod
    def _apply_component(key: str, value: Any) -> None:
        """将热更新配置应用至已构造组件（兼容启动期单例尚未初始化场景）。"""
        from src.observability.logging import setup_logging

        if key == "log_level":
            setup_logging(log_level=value, log_format=settings.log_format)
        elif key == "llm_daily_budget_usd":
            from src.cost_control import get_budget_manager
            from src.observability.metrics import LLM_DAILY_BUDGET_USD

            LLM_DAILY_BUDGET_USD.set(float(value))
            try:
                budget = get_budget_manager()
            except RuntimeError:
                budget = None
            if budget is not None:
                budget.daily_budget_usd = float(value)
        # character_max_concurrent：CharacterTickEngine._ensure_semaphore 每次 Tick
        # 比对 SEMAPHORE_LIMIT 自动重建，无需此处处理


# 全局单例
_instance: RuntimeConfig | None = None


def get_runtime_config() -> RuntimeConfig:
    """获取全局 RuntimeConfig 单例"""
    global _instance
    if _instance is None:
        _instance = RuntimeConfig()
    return _instance


async def load_runtime_config(redis: Redis) -> RuntimeConfig:
    """从 Redis 加载运行时覆盖值并校验

    启动时调用。Redis 中只存管理员显式设置的覆盖值（None/缺失 = 未覆盖），
    未覆盖的字段保持 settings 自身默认值——Settings 是唯一默认值真相源。

    Args:
        redis: Redis 客户端

    Returns:
        加载后的 RuntimeConfig 实例
    """
    global _instance

    # 从 Redis 读取覆盖值（区分首次启动与配置损坏）
    overrides: dict[str, Any] = {}
    override_keys: list[str] = []
    has_stored_config = False
    config_corrupted = False
    try:
        raw = await redis.get(_CONFIG_OVERRIDES_KEY)
        if raw is not None:
            has_stored_config = True
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("stored runtime config overrides must be a JSON object")
            # 仅取已知字段
            for key in RuntimeConfig.model_fields:
                if key in data and data[key] is not None:
                    overrides[key] = data[key]
                    override_keys.append(key)
    except Exception as e:
        # 已有配置但解析失败：损坏而非首启，明确告警
        config_corrupted = True
        logger.error(
            "runtime_config_corrupted",
            error=str(e),
            action="ignoring stored overrides; fix or DELETE the Redis key to recover",
        )

    # 通过 Pydantic 校验；损坏的配置拒绝应用（保持 Settings 默认值运行），
    # 但不静默——error 级日志供告警规则抓取
    try:
        prev_overrides = _instance.to_overrides_dict() if _instance is not None else {}
        new_instance = RuntimeConfig.model_validate(overrides)
        # 若其他副本执行了 reset，将已移除的覆盖项恢复为 Settings 默认值并同步组件
        removed_keys = [k for k in prev_overrides if k not in overrides]
        if removed_keys:
            try:
                env_defaults = Settings()  # type: ignore[call-arg]
                for key in removed_keys:
                    default_val = getattr(env_defaults, key)
                    setattr(settings, key, default_val)
                    RuntimeConfig._apply_component(key, default_val)
            except Exception as exc:
                logger.warning("runtime_config_reset_sync_failed", keys=removed_keys, error=str(exc))

        _instance = new_instance
        _instance.apply_to_settings(settings)
        logger.info(
            "runtime_config_loaded",
            total_keys=len(RuntimeConfig.model_fields),
            override_keys=override_keys,
        )
    except Exception as e:
        logger.error(
            "runtime_config_validation_failed",
            error=str(e),
            had_stored_config=has_stored_config,
            corrupted=config_corrupted,
            action="running with Settings defaults; admin must re-set overrides",
        )
        _instance = RuntimeConfig()
        _instance.apply_to_settings(settings)

    return _instance


async def _read_base_overrides(redis: Redis) -> dict[str, Any]:
    """写前读取 Redis 最新覆盖快照，防止多副本并发更新运行时配置互相覆写丢失。"""
    base = get_runtime_config().model_dump()
    if not hasattr(redis, "get"):
        return base
    try:
        raw = await redis.get(_CONFIG_OVERRIDES_KEY)
        if raw is None:
            return base
        data = json.loads(raw)
        if isinstance(data, dict):
            fresh = {k: None for k in RuntimeConfig.model_fields}
            for k in RuntimeConfig.model_fields:
                if k in data and data[k] is not None:
                    fresh[k] = data[k]
            return fresh
    except Exception as exc:
        logger.debug("runtime_config_preread_fallback_local", error=str(exc))
    return base


async def update_runtime_config(
    redis: Redis,
    updates: dict[str, Any],
) -> dict[str, Any]:
    """更新运行时配置（先读 Redis 最新覆盖防多副本丢写，Pydantic 校验后落盘并广播）。"""
    # 合并 Redis 最新覆盖值 + 新值，整体校验
    merged = await _read_base_overrides(redis)
    for key, value in updates.items():
        if key not in RuntimeConfig.model_fields:
            continue
        merged[key] = value

    # Pydantic 校验（失败会抛出 ValidationError → ValueError）
    try:
        new_config = RuntimeConfig.model_validate(merged)
    except Exception as e:
        raise ValueError(str(e)) from e

    # 写入 Redis（仅存已知字段）
    overrides = new_config.to_overrides_dict()
    await redis.set(_CONFIG_OVERRIDES_KEY, json.dumps(overrides))

    # 更新全局单例 + 同步到 settings + 时钟节奏变更时清空唤醒队列 + 广播其余副本刷新
    global _instance
    _instance = new_config
    new_config.apply_to_settings(settings)
    if any(k in _CLOCK_PACE_CONFIG_KEYS for k in updates):
        from src.core.wakeup import clear_wakeup_schedule

        await clear_wakeup_schedule(redis)
    await _broadcast_config_updated(redis, list(updates.keys()))

    validated = new_config.model_dump()
    result = {k: validated[k] for k in validated if k in updates}
    logger.info("runtime_config_updated", keys=list(result.keys()))
    return result


async def reset_runtime_config(
    redis: Redis,
    key: str,
) -> Any:
    """重置单个配置项为默认值

    重置语义：移除 Redis 覆盖（字段回到 None），并把 settings 上被之前
    覆盖污染的属性恢复为 Settings 的原始默认值。

    Args:
        redis: Redis 客户端
        key: 配置项键名

    Returns:
        重置后的默认值（来自 Settings，唯一默认值真相源）

    Raises:
        KeyError: 未知配置项
    """
    if key not in RuntimeConfig.model_fields:
        raise KeyError(f"Unknown config key: {key}")

    merged = await _read_base_overrides(redis)

    # 从 Settings 新实例读取原始默认值（Settings 是 pydantic-settings，从 .env 读取必填字段）
    default_val = getattr(Settings(), key)  # type: ignore[call-arg]
    merged[key] = None

    # 校验（其余字段保持不变）
    new_config = RuntimeConfig.model_validate(merged)

    # 写入 Redis（None 字段不落盘）
    overrides = new_config.to_overrides_dict()
    await redis.set(_CONFIG_OVERRIDES_KEY, json.dumps(overrides))

    # 更新全局单例 + 恢复 settings 属性与运行期组件 + 时钟节奏重置时清空唤醒队列 + 广播其余副本刷新
    global _instance
    _instance = new_config
    setattr(settings, key, default_val)
    RuntimeConfig._apply_component(key, default_val)
    if key in _CLOCK_PACE_CONFIG_KEYS:
        from src.core.wakeup import clear_wakeup_schedule

        await clear_wakeup_schedule(redis)
    await _broadcast_config_updated(redis, [key])

    logger.info("runtime_config_reset", key=key, value=default_val)
    return default_val


async def _broadcast_config_updated(redis: Redis, keys: list[str]) -> None:
    """向其余 API/Worker 副本广播配置变更事件；发布失败仅记告警不阻断写入。"""
    from src.runtime import RUNTIME_INSTANCE_ID

    payload = json.dumps({"origin": RUNTIME_INSTANCE_ID, "keys": keys}, ensure_ascii=False)
    try:
        await redis.publish("aitown:events:config.updated", payload)
    except Exception as exc:
        logger.warning("runtime_config_broadcast_failed", error=str(exc))
