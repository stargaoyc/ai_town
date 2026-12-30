"""运行时依赖容器

集中持有所有运行时实例，消除业务模块对 main.py 的反向依赖。
main.py 的 lifespan 初始化后通过 set_* 方法写入，其他模块通过 get_* 方法读取。

使用方式：
    from src.runtime import get_redis, get_llm, get_prompts
    redis = get_redis()  # 返回 Redis | None
    llm = get_llm()      # 返回 LLMClient | None
"""

from typing import TYPE_CHECKING, Any
from uuid import uuid4

from structlog import get_logger

logger = get_logger(__name__)

# 当前进程唯一实例标识，用于跨进程事件广播的本机自环去重
RUNTIME_INSTANCE_ID = uuid4().hex

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from uuid import UUID

    from redis.asyncio import Redis

    from src.actions import ActionRegistry
    from src.adapters import OneBotAdapter
    from src.core import WorldEngine
    from src.core.character.tick import CharacterTickEngine
    from src.llm import LLMClient, PromptTemplates
    from src.memory.embedding_worker import EmbeddingWorker
    from src.messaging import WebSocketManager
    from src.modules import (
        DurationCalculator,
        MovementSystem,
        SceneLoader,
        ScheduleSystem,
    )
    from src.scheduler import PartitionScheduler
    from src.security.rate_limiter import RateLimiter

# 运行时实例（初始化为 None，由 main.py lifespan 设置）
_redis: "Redis | None" = None
_world_engine: "WorldEngine | None" = None
_character_engine: "CharacterTickEngine | None" = None
_registry: "ActionRegistry | None" = None
_llm: "LLMClient | None" = None
_prompts: "PromptTemplates | None" = None
_embedding_worker: "EmbeddingWorker | None" = None
_partition_scheduler: "PartitionScheduler | None" = None
_rate_limiter: "RateLimiter | None" = None
_ws_manager: "WebSocketManager | None" = None
_onebot_adapter: "OneBotAdapter | None" = None
_scene_loader: "SceneLoader | None" = None
_schedule_system: "ScheduleSystem | None" = None
_duration_calculator: "DurationCalculator | None" = None
_movement_system: "MovementSystem | None" = None

# 后端端口（由 main.py 设置）
_backend_port: int = 8001

# 主动分享处理器（由 main.py 装配层注册，core 层经此解耦对 messaging 的直接依赖）
_proactive_share_handler: "Callable[[UUID], Awaitable[None]] | None" = None


# === Setter 方法（仅 main.py lifespan 调用）===


def set_redis(value: "Redis | None") -> None:
    global _redis
    _redis = value


def set_world_engine(value: "WorldEngine | None") -> None:
    global _world_engine
    _world_engine = value


def set_character_engine(value: "CharacterTickEngine | None") -> None:
    global _character_engine
    _character_engine = value


def set_registry(value: "ActionRegistry | None") -> None:
    global _registry
    _registry = value


def set_llm(value: "LLMClient | None") -> None:
    global _llm
    _llm = value


def set_prompts(value: "PromptTemplates | None") -> None:
    global _prompts
    _prompts = value


def set_embedding_worker(value: "EmbeddingWorker | None") -> None:
    global _embedding_worker
    _embedding_worker = value


def set_partition_scheduler(value: "PartitionScheduler | None") -> None:
    global _partition_scheduler
    _partition_scheduler = value


def set_rate_limiter(value: "RateLimiter | None") -> None:
    global _rate_limiter
    _rate_limiter = value


def set_ws_manager(value: "WebSocketManager | None") -> None:
    global _ws_manager
    _ws_manager = value


def set_onebot_adapter(value: "OneBotAdapter | None") -> None:
    global _onebot_adapter
    _onebot_adapter = value


def set_scene_loader(value: "SceneLoader | None") -> None:
    global _scene_loader
    _scene_loader = value


def set_schedule_system(value: "ScheduleSystem | None") -> None:
    global _schedule_system
    _schedule_system = value


def set_duration_calculator(value: "DurationCalculator | None") -> None:
    global _duration_calculator
    _duration_calculator = value


def set_movement_system(value: "MovementSystem | None") -> None:
    global _movement_system
    _movement_system = value


def set_proactive_share_handler(handler: "Callable[[UUID], Awaitable[None]] | None") -> None:
    global _proactive_share_handler
    _proactive_share_handler = handler


def set_backend_port(port: int) -> None:
    global _backend_port
    _backend_port = port


# === Getter 方法（业务模块调用）===


def get_redis() -> "Redis | None":
    """获取 Redis 客户端实例"""
    return _redis


def get_world_engine() -> "WorldEngine | None":
    """获取世界引擎实例"""
    return _world_engine


def get_character_engine() -> "CharacterTickEngine | None":
    """获取角色 Tick 引擎实例"""
    return _character_engine


def get_registry() -> "ActionRegistry | None":
    """获取 Action Registry 实例"""
    return _registry


def get_llm() -> "LLMClient | None":
    """获取 LLM 客户端实例"""
    return _llm


def get_prompts() -> "PromptTemplates | None":
    """获取 Prompt 模板实例"""
    return _prompts


def get_embedding_worker() -> "EmbeddingWorker | None":
    """获取 Embedding Worker 实例"""
    return _embedding_worker


def get_partition_scheduler() -> "PartitionScheduler | None":
    """获取分区调度器实例"""
    return _partition_scheduler


def get_rate_limiter() -> "RateLimiter | None":
    """获取速率限制器实例"""
    return _rate_limiter


def get_ws_manager() -> "WebSocketManager | None":
    """获取 WebSocket 管理器实例"""
    return _ws_manager


def get_onebot_adapter() -> "OneBotAdapter | None":
    """获取 OneBot 适配器实例"""
    return _onebot_adapter


def get_scene_loader() -> "SceneLoader | None":
    """获取场景加载器实例"""
    return _scene_loader


def get_schedule_system() -> "ScheduleSystem | None":
    """获取作息系统实例"""
    return _schedule_system


def get_duration_calculator() -> "DurationCalculator | None":
    """获取动态耗时计算器实例"""
    return _duration_calculator


def get_movement_system() -> "MovementSystem | None":
    """获取移动系统实例"""
    return _movement_system


def get_proactive_share_handler() -> "Callable[[UUID], Awaitable[None]] | None":
    """获取主动分享处理器（未注册时返回 None，调用方静默跳过）"""
    return _proactive_share_handler


def get_backend_port() -> int:
    """获取后端运行端口"""
    return _backend_port


# === Require 变体：核心路径依赖缺失时显式失败而非静默 None ===
#
# get_* 返回 X | None 是模块降级能力的代价；但状态真相源/LLM 等硬依赖
# 在业务执行期必然已初始化——继续让调用方散布 `assert x is not None`
# 或静默 continue 只会掩盖装配错误。require_* 供「缺了就该炸」的
# 调用方使用；可选依赖（scene_loader 等）仍走 get_*。


def _require(value: Any, name: str) -> Any:
    if value is None:
        raise RuntimeError(f"runtime dependency '{name}' is not initialized; lifespan 未完成或模块降级")
    return value


def require_redis() -> "Redis":
    result: Redis = _require(_redis, "redis")
    return result


def require_llm() -> "LLMClient":
    result: LLMClient = _require(_llm, "llm")
    return result


def require_prompts() -> "PromptTemplates":
    result: PromptTemplates = _require(_prompts, "prompts")
    return result


def require_registry() -> "ActionRegistry":
    result: ActionRegistry = _require(_registry, "registry")
    return result


# === 业务工具函数（依赖运行时单例）===


def notification_key(user_id: str) -> str:
    """兼容旧键名（用于清理或回退读取）。"""
    return f"notifications:{user_id}"


def notification_items_key(user_id: str) -> str:
    """通知内容哈希键（field=notif_id -> JSON）。"""
    return f"notifications:items:{user_id}"


def notification_index_key(user_id: str) -> str:
    """通知时间有序集合键（member=notif_id, score=unix_ts）。"""
    return f"notifications:index:{user_id}"


def notification_unread_key(user_id: str) -> str:
    """未读通知 ID 集合键（O(1) SCARD 查询未读数）。"""
    return f"notifications:unread:{user_id}"


def notification_unread_ready_key(user_id: str) -> str:
    """未读索引初始化标记键（区分「0 未读」与「历史冷数据未回填」）。"""
    return f"notifications:unread_ready:{user_id}"


_MAX_NOTIFICATIONS_PER_USER = 200


async def create_notification(
    user_id: str,
    notif_type: str,
    title: str,
    content: str,
    *,
    character_id: str | None = None,
    character_name: str | None = None,
) -> dict[str, Any]:
    """创建通知并写入 Hash + ZSet 索引，避免列表下标并发漂移。"""
    import json
    import time
    from datetime import UTC, datetime

    from uuid6 import uuid7

    redis = get_redis()
    if redis is None:
        raise RuntimeError("Redis not initialized")

    notif_id = str(uuid7())
    notif: dict[str, Any] = {
        "id": notif_id,
        "type": str(notif_type or "system")[:32],
        "title": str(title or "通知")[:120],
        "content": str(content or "")[:1000],
        "created_at": datetime.now(UTC).isoformat(),
        "read": False,
    }
    if character_id:
        notif["character_id"] = str(character_id)
    if character_name:
        notif["character_name"] = str(character_name)
    items_key = notification_items_key(user_id)
    index_key = notification_index_key(user_id)
    unread_key = notification_unread_key(user_id)
    ready_key = notification_unread_ready_key(user_id)
    now_ts = time.time()

    pipe = redis.pipeline(transaction=False)
    pipe.hset(items_key, notif_id, json.dumps(notif, ensure_ascii=False))
    pipe.zadd(index_key, {notif_id: now_ts})
    pipe.sadd(unread_key, notif_id)
    await pipe.execute()

    # 超出容量上限时按时间从最旧开始裁剪；仅在首个通知创建（无历史未索引数据）时置位 unread_ready，
    # 防止老用户未回填前新通知提前置位导致历史未读数静默丢失
    total = int(await redis.zcard(index_key))
    if total == 1:
        ready_pipe = redis.pipeline(transaction=False)
        ready_pipe.set(ready_key, "1")
        await ready_pipe.execute()
    if total > _MAX_NOTIFICATIONS_PER_USER:
        stale = await redis.zrange(index_key, 0, total - _MAX_NOTIFICATIONS_PER_USER - 1)
        if stale:
            stale_ids = [s.decode("utf-8") if isinstance(s, bytes | bytearray) else str(s) for s in stale]
            trim_pipe = redis.pipeline(transaction=False)
            trim_pipe.zrem(index_key, *stale_ids)
            trim_pipe.hdel(items_key, *stale_ids)
            trim_pipe.srem(unread_key, *stale_ids)
            await trim_pipe.execute()

    return notif


async def count_unread_notifications(redis: Any, user_id: str) -> int:
    """O(1) 读取用户未读通知数（SCARD），首次遇到历史未索引数据时自动单次回填。"""
    if redis is None:
        return 0
    unread_key = notification_unread_key(user_id)
    ready_key = notification_unread_ready_key(user_id)

    if hasattr(redis, "scard") and hasattr(redis, "exists"):
        try:
            if hasattr(redis, "pipeline"):
                pipe = redis.pipeline(transaction=False)
                pipe.exists(ready_key)
                pipe.scard(unread_key)
                is_ready, unread_cnt = await pipe.execute()
            else:
                is_ready = await redis.exists(ready_key)
                unread_cnt = await redis.scard(unread_key)
            if is_ready:
                return int(unread_cnt or 0)
        except Exception as exc:
            logger.debug("notification_unread_scard_fallback", user_id=user_id, error=str(exc))

    # 冷数据回填或轻量测试替身降级路径
    notifications = await fetch_notifications(redis, user_id, limit=_MAX_NOTIFICATIONS_PER_USER)
    unread_ids = [str(n["id"]) for n in notifications if not n.get("read") and n.get("id")]
    if hasattr(redis, "sadd") and hasattr(redis, "set"):
        try:
            if hasattr(redis, "pipeline"):
                pipe = redis.pipeline(transaction=False)
                pipe.delete(unread_key)
                if unread_ids:
                    pipe.sadd(unread_key, *unread_ids)
                pipe.set(ready_key, "1")
                await pipe.execute()
            else:
                if hasattr(redis, "delete"):
                    await redis.delete(unread_key)
                if unread_ids:
                    await redis.sadd(unread_key, *unread_ids)
                await redis.set(ready_key, "1")
        except Exception as exc:
            logger.debug("notification_unread_backfill_failed", user_id=user_id, error=str(exc))
    return len(unread_ids)


async def fetch_notifications(
    redis: Any,
    user_id: str,
    *,
    limit: int = 50,
    unread_only: bool = False,
) -> list[dict[str, Any]]:
    """按时间倒序读取用户通知列表（兼容旧 List 键只读兜底）。"""
    import json

    items_key = notification_items_key(user_id)
    index_key = notification_index_key(user_id)
    # 仅看未读时先放宽扫描窗口至用户通知上限，避免顶部已读通知把较早未读条目挤出 limit
    fetch_count = _MAX_NOTIFICATIONS_PER_USER if unread_only else max(limit, 1)
    ids = await redis.zrevrange(index_key, 0, fetch_count - 1)
    notifications: list[dict[str, Any]] = []

    if ids:
        id_strs = [i.decode("utf-8") if isinstance(i, bytes | bytearray) else str(i) for i in ids]
        raw_values = await redis.hmget(items_key, id_strs)
        for raw in raw_values:
            if not raw:
                continue
            try:
                notif = json.loads(raw)
                if not isinstance(notif, dict):
                    continue
                if unread_only and notif.get("read"):
                    continue
                notifications.append(notif)
                if len(notifications) >= limit:
                    break
            except (json.JSONDecodeError, TypeError):
                continue
        return notifications

    # 兼容历史 List 键
    legacy_raw = await redis.lrange(notification_key(user_id), 0, fetch_count - 1)
    for raw in legacy_raw:
        try:
            notif = json.loads(raw)
            if not isinstance(notif, dict):
                continue
            if unread_only and notif.get("read"):
                continue
            notifications.append(notif)
            if len(notifications) >= limit:
                break
        except (json.JSONDecodeError, TypeError):
            continue
    return notifications
