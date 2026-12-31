"""管理接口 API 路由

提供强制 Tick、世界时间重置、系统状态查询、角色卡导入、
向量检索调试、日志/指标查询、运行时配置管理等管理功能。

所有接口前缀：/api/v1/admin
"""

import json
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException, Response
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel
from sqlalchemy import desc, select, text
from structlog import get_logger

from src.api.admin_characters import (
    delete_character as delete_character,
)
from src.api.admin_characters import (
    import_character_card as import_character_card,
)
from src.api.admin_characters import (
    import_characters_batch as import_characters_batch,
)
from src.api.admin_characters import (
    router as _admin_characters_router,
)
from src.api.admin_config import (
    _CONFIG_LABELS as _CONFIG_LABELS,
)
from src.api.admin_config import (
    get_runtime_config as get_runtime_config,
)
from src.api.admin_config import (
    reset_config_item as reset_config_item,
)
from src.api.admin_config import (
    router as _admin_config_router,
)
from src.api.admin_config import (
    update_runtime_config as update_runtime_config,
)
from src.api.admin_metrics import (
    collect_emergence_snapshot,
    parse_prometheus_snapshot,
    read_recent_log_entries,
)
from src.auth.rbac import require_role
from src.config import settings
from src.core.clock import parse_world_time
from src.core.world.engine import _parse_tick_id
from src.core.world.evolutions.time_evolution import (
    TIME_KEY,
    compute_day_phase,
    compute_season,
)
from src.cost_control import BudgetExceeded, CircuitOpen
from src.db.models import Conversation, Message, WorldSnapshot
from src.db.repositories import CharacterRepository as CharacterRepository
from src.db.repositories import MemoryRepository
from src.db.session import db as db
from src.modules import CharacterImporter as CharacterImporter
from src.runtime import (
    get_character_engine,
    get_duration_calculator,
    get_embedding_worker,
    get_llm,
    get_movement_system,
    get_partition_scheduler,
    get_registry,
    get_scene_loader,
    get_schedule_system,
    get_world_engine,
)
from src.runtime import (
    get_redis as get_redis,
)
from src.schemas.api_out import (
    AdminStatusOut,
    FlexibleOut,
    LogsListOut,
    MetricsDetailOut,
    OnebotMessagesListOut,
    SharesListOut,
    SnapshotsListOut,
)

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])
router.include_router(_admin_config_router)
router.include_router(_admin_characters_router)
logger = get_logger(__name__)

# 依赖类型别名（避免 B008：不在函数默认参数中调用 Depends/Body）
AdminOrOperator = Annotated[dict[str, Any], Depends(require_role("admin", "operator"))]
Admin = Annotated[dict[str, Any], Depends(require_role("admin"))]
BodyDict = Annotated[dict[str, Any], Body(...)]


@router.post("/tick", response_model=FlexibleOut)
async def force_tick(
    user: AdminOrOperator,
    character_id: str | None = None,
) -> dict[str, Any]:
    """强制触发 Tick（管理接口）

    Args:
        character_id: 可选，指定角色 ID。如果为空则对所有活跃角色执行 Tick

    Returns:
        执行结果
    """
    character_engine = get_character_engine()
    if not character_engine:
        # API-only 拆分部署：先校验 UUID，再经 Redis Pub/Sub 派发至对应分片 Worker 执行
        if not settings.run_background_workers:
            if character_id:
                try:
                    UUID(character_id)
                except ValueError:
                    raise HTTPException(status_code=400, detail="Invalid UUID format") from None
            redis = get_redis()
            if redis is None:
                raise HTTPException(status_code=503, detail="Redis not connected")
            from src.messaging.event_subscriber import publish_admin_command
            from src.runtime import RUNTIME_INSTANCE_ID

            await publish_admin_command(
                redis,
                {
                    "command": "character.tick",
                    "character_id": character_id,
                    "origin": RUNTIME_INSTANCE_ID,
                },
            )
            return {
                "message": "Character tick command dispatched to worker shards",
                "dispatched": True,
                "character_id": character_id,
            }
        raise HTTPException(
            status_code=503,
            detail="Character engine not initialized or unavailable",
        )

    if character_id:
        try:
            cid = UUID(character_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid UUID format") from None

        await character_engine.tick_character(cid, has_interrupt=True)
        from src.api.town_helpers import invalidate_town_view_cache

        invalidate_town_view_cache()
        return {"message": f"Tick executed for character {character_id}", "count": 1}

    async with db.session() as session:
        characters = await CharacterRepository(session).get_active_characters()

    if not characters:
        return {"message": "No active characters found", "count": 0}

    # 并发推进（受引擎内部 Semaphore 限流），传入 has_interrupt=True 确保强制 Tick 真正唤醒忙碌角色
    outcomes = await character_engine.tick_all_active(characters, has_interrupt=True)
    success_count = 0
    for char, exc in outcomes:
        if exc is None:
            success_count += 1
        else:
            logger.error("force_tick_failed", character_id=str(char.id), error=str(exc), exc_info=exc)

    from src.api.town_helpers import invalidate_town_view_cache

    invalidate_town_view_cache()
    return {
        "message": f"Tick executed for {success_count}/{len(characters)} characters",
        "total": len(characters),
        "success": success_count,
        "failed": len(characters) - success_count,
    }


@router.post("/world/tick", response_model=FlexibleOut)
async def force_world_tick(user: AdminOrOperator) -> dict[str, Any]:
    """强制触发 World Tick（支持单进程直接执行与拆分部署跨进程派发至 Worker Leader）。"""
    world_engine = get_world_engine()
    if not world_engine:
        # API-only 拆分部署：通过 Redis Pub/Sub 派发至主分片 Worker 执行
        if not settings.run_background_workers:
            redis = get_redis()
            if redis is None:
                raise HTTPException(status_code=503, detail="Redis not connected")
            from src.messaging.event_subscriber import publish_admin_command
            from src.runtime import RUNTIME_INSTANCE_ID

            await publish_admin_command(redis, {"command": "world.tick", "origin": RUNTIME_INSTANCE_ID})
            return {"message": "World tick command dispatched to worker leader", "dispatched": True}
        raise HTTPException(status_code=503, detail="World engine not initialized")

    # 仅 Leader 可推进世界状态，防止多副本分叉
    if not world_engine.is_leader:
        raise HTTPException(
            status_code=409,
            detail="This instance is not the World Tick leader; the leader executes ticks on its own schedule",
        )

    if not await world_engine._is_still_leader():
        world_engine.is_leader = False
        raise HTTPException(status_code=409, detail="leader 已易主")

    try:
        await world_engine.execute_tick()
        from src.api.town_helpers import invalidate_town_view_cache

        invalidate_town_view_cache()
        return {
            "message": "World tick executed",
            "tick_id": world_engine.tick_id,
        }
    except Exception as e:
        logger.error("force_world_tick_failed", error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/world/reset-time", response_model=FlexibleOut)
async def reset_world_time(
    user: Admin,
    new_time: str | None = None,
) -> dict[str, Any]:
    """重置世界虚拟时间（支持单进程直接执行与拆分部署跨进程派发至 Worker Leader）。"""
    redis = get_redis()
    if redis is None:
        raise HTTPException(status_code=503, detail="Redis not connected")

    # 提前校验 ISO 时间格式并规范时区（无时区串自动附着 WORLD_TIMEZONE，防止 naive/aware 混用报错）
    parsed_new_time = None
    if new_time:
        parsed_new_time = parse_world_time(new_time)
        if parsed_new_time is None:
            raise HTTPException(status_code=400, detail=f"Invalid time format: {new_time}")

    world_engine = get_world_engine()
    if world_engine is None:
        if not settings.run_background_workers:
            from src.messaging.event_subscriber import publish_admin_command
            from src.runtime import RUNTIME_INSTANCE_ID

            await publish_admin_command(
                redis,
                {"command": "world.reset_time", "new_time": new_time, "origin": RUNTIME_INSTANCE_ID},
            )
            return {"message": "World time reset command dispatched to worker leader", "dispatched": True}
        raise HTTPException(status_code=503, detail="World engine not initialized")
    if not await world_engine._is_still_leader():
        world_engine.is_leader = False
        raise HTTPException(status_code=409, detail="leader 已易主")

    # 读取旧时间用于日志（兼容 bytes 键值，避免 JSON 响应序列化报错）
    old_state = await redis.hgetall("world:state:time")
    old_time = "none"
    if old_state:
        raw_old = old_state.get("world_time")
        if raw_old is None:
            raw_old = old_state.get(b"world_time")
        if raw_old is not None:
            old_time = (
                raw_old.decode("utf-8") if isinstance(raw_old, bytes | bytearray) else str(raw_old)
            ).strip().strip('"') or "unknown"
        else:
            old_time = "unknown"

    # 清除时间状态与事件驱动唤醒队列（时钟跳跃后让所有在途角色立即按新时钟重新计算唤醒）
    from src.core.wakeup import clear_wakeup_schedule

    await redis.delete("world:state:time")
    # 同时清除主哈希中的时间派生字段，避免重置后残留旧 day_phase / season
    await redis.hdel("world:state", "world_time", "day_phase", "season")
    await clear_wakeup_schedule(redis)

    # 如果指定了新时间，直接写入（保留单调递增的 world_engine.tick_id 与当前时钟节奏，防重置后唤醒倍率丢失）
    if parsed_new_time is not None:
        from src.core.world.evolutions.time_evolution import current_clock_pace

        parsed = parsed_new_time
        preserved_tick_id = str(world_engine.tick_id)
        new_day_phase = compute_day_phase(parsed.hour)
        new_season = compute_season(parsed.month)
        clock_mult, clock_mode = current_clock_pace()
        reset_mapping: dict[Any, Any] = {
            "world_time": parsed.isoformat(),
            "tick_id": preserved_tick_id,
            "day_phase": new_day_phase,
            "season": new_season,
            "clock_multiplier": str(clock_mult),
            "clock_mode": clock_mode,
        }
        await redis.hset(TIME_KEY, mapping=reset_mapping)
        # 同步到主哈希（含 day_phase / season / clock_multiplier，确保地图、仪表盘与唤醒队列立即一致）
        await redis.hset("world:state", mapping=reset_mapping)
        from src.api.town_helpers import invalidate_town_view_cache

        invalidate_town_view_cache()
        logger.info("world_time_reset", old_time=old_time, new_time=parsed.isoformat(), source="api_specified")
        return {
            "message": "World time reset successfully",
            "old_time": old_time,
            "new_time": parsed.isoformat(),
        }

    from src.api.town_helpers import invalidate_town_view_cache

    invalidate_town_view_cache()
    logger.info(
        "world_time_reset", old_time=old_time, new_time="(will reinitialize on next tick)", source="api_default"
    )
    return {
        "message": "World time cleared. Will reinitialize on next tick using WORLD_INITIAL_TIME env or current date.",
        "old_time": old_time,
    }


@router.get("/status", response_model=AdminStatusOut)
async def get_admin_status(user: AdminOrOperator) -> dict[str, Any]:
    """获取系统状态（管理接口）

    Returns:
        各组件运行状态
    """
    redis = get_redis()
    world_engine = get_world_engine()
    character_engine = get_character_engine()
    registry = get_registry()
    llm = get_llm()
    embedding_worker = get_embedding_worker()
    partition_scheduler = get_partition_scheduler()
    scene_loader = get_scene_loader()
    schedule_system = get_schedule_system()
    duration_calculator = get_duration_calculator()
    movement_system = get_movement_system()

    # 读取当前世界时间与集群全局 Tick（拆分部署下 API 进程无本地 WorldEngine，从 Redis 获取）
    current_world_time = None
    cluster_tick_id = world_engine.tick_id if world_engine else 0
    cluster_world_running = world_engine is not None
    redis_alive = False
    if redis:
        try:
            if hasattr(redis, "ping"):
                await redis.ping()
            redis_alive = True
            time_state = await redis.hgetall("world:state:time")
            if time_state:
                decoded_ts = {
                    (k.decode("utf-8") if isinstance(k, bytes | bytearray) else str(k)): (
                        v.decode("utf-8") if isinstance(v, bytes | bytearray) else v
                    )
                    for k, v in time_state.items()
                }
                wt_raw = str(decoded_ts.get("world_time", ""))
                try:
                    parsed = json.loads(wt_raw)
                    current_world_time = parsed if isinstance(parsed, str) else wt_raw
                except (json.JSONDecodeError, TypeError):
                    current_world_time = wt_raw
            if not cluster_world_running:
                ws = await redis.hgetall("world:state")
                if ws:
                    decoded_ws = {
                        (k.decode("utf-8") if isinstance(k, bytes | bytearray) else str(k)): v for k, v in ws.items()
                    }
                    parsed_ws_tick = _parse_tick_id(decoded_ws.get("tick_id"))
                    if parsed_ws_tick is not None:
                        cluster_tick_id = parsed_ws_tick
                        cluster_world_running = True
        except Exception as exc:
            logger.warning("admin_status_redis_probe_failed", error=str(exc))
            redis_alive = False
    return {
        "redis": "connected" if redis_alive else "disconnected",
        "world_engine": {
            "running": cluster_world_running,
            "tick_id": cluster_tick_id,
            "is_leader": world_engine.is_leader if world_engine else False,
            "current_world_time": current_world_time,
        },
        "character_engine": {
            "available": character_engine is not None
            or (not settings.run_background_workers and cluster_world_running),
            "tick_interval": settings.character_tick_seconds,
        },
        "action_registry": {
            "initialized": registry is not None,
            "action_count": len(registry.list_all()) if registry else 0,
        },
        "llm": {
            "initialized": llm is not None,
            "model": settings.model_chat,
        },
        "embedding_worker": {
            "running": embedding_worker is not None and embedding_worker._running,
        },
        "partition_scheduler": {
            "running": partition_scheduler is not None and partition_scheduler.running,
        },
        "phase2": {
            "scene_loader": scene_loader is not None,
            "schedule_system": schedule_system is not None,
            "duration_calculator": duration_calculator is not None,
            "movement_system": movement_system is not None,
            "scenes_loaded": len(scene_loader.get_all_scenes()) if scene_loader else 0,
        },
    }


@router.get("/onebot/messages", response_model=OnebotMessagesListOut)
async def get_onebot_messages(user: AdminOrOperator, limit: int = 50) -> dict[str, Any]:
    """获取 QQ 消息记录（用于 QQ 消息监控）

    查询 platform=qq 的会话中的最近消息，包含发送者和内容。

    Returns:
        消息列表（按时间倒序）
    """
    limit = min(max(limit, 1), 200)
    async with db.session() as session:
        # 联合查询 Conversation + Message
        stmt = (
            select(Message, Conversation)
            .join(Conversation, Message.conversation_id == Conversation.id)
            .where(Conversation.platform == "qq")
            .order_by(desc(Message.created_at))
            .limit(limit)
        )
        result = await session.execute(stmt)
        rows = result.all()

    return {
        "data": [
            {
                "message_id": str(msg.id),
                "conversation_id": str(conv.id),
                "character_id": str(conv.character_id),
                "user_id": conv.user_id,
                "sender": msg.sender,
                "content": msg.content,
                "tokens": msg.tokens,
                "cost": msg.cost,
                "created_at": msg.created_at.isoformat() if msg.created_at else None,
            }
            for msg, conv in rows
        ],
        "total": len(rows),
    }


@router.get("/proactive-shares", response_model=SharesListOut)
async def get_proactive_shares(user: AdminOrOperator, limit: int = 50) -> dict[str, Any]:
    """获取主动分享历史记录

    仅查询 extra_data.share_type='proactive' 的消息，
    按 share_id 去重（同一次分享投递给多个用户只显示一条）。

    Returns:
        分享记录列表
    """
    limit = min(max(limit, 1), 200)
    async with db.session() as session:
        # 子查询先按 share_id 去重，外层再按 created_at 倒序分页，确保返回最新 N 条分享
        dedup_subq = (
            select(
                Message.id.label("message_id"),
                Message.conversation_id.label("conversation_id"),
                Conversation.character_id.label("character_id"),
                Message.sender.label("sender"),
                Message.content.label("content"),
                Message.tokens.label("tokens"),
                Message.cost.label("cost"),
                Message.extra_data.label("extra_data"),
                Message.created_at.label("created_at"),
            )
            .join(Conversation, Conversation.id == Message.conversation_id)
            .where(
                Message.sender == "character",
                text("extra_data->>'share_type' = 'proactive'"),
            )
            .order_by(
                text("extra_data->>'share_id'"),
                desc(Message.created_at),
            )
            .distinct(text("extra_data->>'share_id'"))
            .subquery()
        )
        stmt = select(dedup_subq).order_by(desc(dedup_subq.c.created_at)).limit(limit)
        result = await session.execute(stmt)
        rows = list(result.mappings().all())

    return {
        "data": [
            {
                "message_id": str(r["message_id"]),
                "conversation_id": str(r["conversation_id"]),
                "character_id": str(r["character_id"]) if r["character_id"] else None,
                "character_name": (r["extra_data"] or {}).get("character_name", ""),
                "share_id": (r["extra_data"] or {}).get("share_id", ""),
                "sender": r["sender"],
                "content": r["content"],
                "tokens": r["tokens"],
                "cost": r["cost"],
                "created_at": r["created_at"].isoformat() if r["created_at"] else None,
            }
            for r in rows
        ],
        "total": len(rows),
    }


class _VectorSearchItemOut(BaseModel):
    """向量检索单条结果：原字段超集 + 角色归属（单角色模式下为请求范围值/None）"""

    id: str
    content: str
    importance: int
    timestamp: str | None = None
    similarity: float
    is_reflected: bool
    source_type: str
    character_id: str | None = None
    character_name: str | None = None


class _VectorSearchOut(BaseModel):
    data: list[_VectorSearchItemOut]
    total: int
    query: str


@router.post("/vector-search", response_model=_VectorSearchOut)
async def vector_search(
    user: AdminOrOperator,
    query: str,
    character_id: UUID | None = None,
    top_k: int = 10,
) -> dict[str, Any]:
    """向量检索测试 - 调试 pgvector 检索

    Args:
        query: 查询文本
        character_id: 可选角色 ID；缺省时执行跨角色全局检索（探测全部分区）
        top_k: 返回结果数

    Returns:
        检索结果列表（含相似度分数；character_id/character_name 标注归属）
    """
    llm = get_llm()
    if not llm:
        raise HTTPException(503, "LLM client not initialized")

    if not query.strip():
        raise HTTPException(400, "Query text is required")

    top_k = min(max(top_k, 1), 50)
    try:
        # 生成查询向量；上游限流/熔断时给出可操作的中文提示而非裸熔断信息
        try:
            query_embedding = await llm.embed(query)
        except CircuitOpen as exc:
            raise HTTPException(
                503,
                detail="向量化服务暂时不可用（embedding 上游限流触发熔断），请约 1 分钟后重试",
            ) from exc
        except BudgetExceeded as exc:
            raise HTTPException(503, detail="LLM 日预算已耗尽，向量化暂不可用") from exc

        # 使用 MemoryRepository 进行向量检索（无角色 ID 时跨角色全局检索）
        async with db.session() as session:
            repo = MemoryRepository(session)
            if character_id is None:
                # allow_cross_character=True：本端点由 AdminOrOperator RBAC 依赖守护，
                # 跨角色范围扩张在此显式声明
                results = await repo.search_hybrid_global(
                    query_vec=query_embedding,
                    top_k=top_k,
                    allow_cross_character=True,
                    query_text=query,
                )
                scope_cid: str | None = None
            else:
                results = await repo.search_hybrid(
                    character_id=character_id,
                    query_vec=query_embedding,
                    top_k=top_k,
                    query_text=query,
                )
                scope_cid = str(character_id)

        return {
            "query": query,
            "character_id": scope_cid,
            "data": [
                {
                    "id": str(ep["id"]),
                    "content": ep["content"],
                    "importance": ep["importance"],
                    "timestamp": ep["timestamp"].isoformat() if ep.get("timestamp") else None,
                    "similarity": float(ep.get("sim_score", 0.0)),
                    "is_reflected": bool(ep.get("is_reflected", False)),
                    "source_type": ep.get("source_type", "action"),
                    "character_id": str(ep["character_id"]) if ep.get("character_id") is not None else scope_cid,
                    "character_name": ep.get("character_name"),
                }
                for ep in results
            ],
            "total": len(results),
        }
    except HTTPException:
        # 结构化错误（向量化限流/预算提示）已带可读 detail，直接透传
        raise
    except Exception as e:
        # 500 不暴露内部异常详情（与 exceptions.py 策略一致），完整堆栈入日志
        logger.error("vector_search_failed", error=str(e), exc_info=True)
        raise HTTPException(500, "Internal server error") from e


@router.get("/world/snapshots", response_model=SnapshotsListOut)
async def get_world_snapshots(user: AdminOrOperator, limit: int = 20) -> dict[str, Any]:
    """获取世界快照列表（用于冷启动恢复管理）

    Returns:
        快照列表（按 tick_id 倒序）
    """
    limit = min(max(limit, 1), 200)
    async with db.session() as session:
        stmt = select(WorldSnapshot).order_by(desc(WorldSnapshot.tick_id)).limit(limit)
        result = await session.execute(stmt)
        snapshots = list(result.scalars())

    return {
        "data": [
            {
                "id": str(s.id),
                "tick_id": s.tick_id,
                "world_time": s.world_time.isoformat() if s.world_time else None,
                "weather": s.weather,
                "locations": s.locations if isinstance(s.locations, dict) else {},
                "resources": s.resources if isinstance(s.resources, dict) else {},
                "active_events": s.active_events if isinstance(s.active_events, dict) else {},
                "state": {
                    "weather": s.weather,
                    "locations": s.locations,
                    "resources": s.resources,
                    "active_events": s.active_events,
                },
                "created_at": s.created_at.isoformat() if s.created_at else None,
            }
            for s in snapshots
        ],
        "total": len(snapshots),
    }


@router.get("/logs", response_model=LogsListOut)
async def get_recent_logs(
    user: AdminOrOperator,
    lines: int = 100,
    level: Literal["debug", "info", "warning", "error"] | None = None,
) -> dict[str, Any]:
    """获取最近的系统日志（从 data/logs/backend.log 尾部读取）。"""
    lines = min(max(lines, 1), 500)
    try:
        return await read_recent_log_entries(lines, level)
    except Exception as e:
        logger.error("recent_logs_failed", error=str(e), exc_info=True)
        raise HTTPException(500, "Internal server error") from e


@router.get("/metrics-prometheus", response_class=PlainTextResponse)
async def metrics_prometheus(user: AdminOrOperator) -> Response:
    """Prometheus 文本格式指标（受 Admin RBAC 保护，公网 /metrics 已由 Nginx 屏蔽）。"""
    from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


@router.get("/metrics-detail", response_model=MetricsDetailOut)
async def get_detailed_metrics(user: AdminOrOperator) -> dict[str, Any]:
    """解析 Prometheus 指标与社会仿真健康度为结构化 JSON。"""
    try:
        result = parse_prometheus_snapshot()

        # Redis 兜底：Prometheus Counter 重启后归零，从 Redis 读取真实 tick_id
        redis = get_redis()
        if redis:
            try:
                redis_tick_id = await redis.hget("world:state", "tick_id")
                redis_tick_int = _parse_tick_id(redis_tick_id)
                if redis_tick_int is not None:
                    if not result["world"].get("current_tick_id") or result["world"]["current_tick_id"] == 0:
                        result["world"]["current_tick_id"] = redis_tick_int
                    if not result["world"].get("tick_total") or result["world"]["tick_total"] == 0:
                        result["world"]["tick_total"] = redis_tick_int
            except Exception as exc:
                logger.debug("detailed_metrics_redis_tick_fallback_failed", error=str(exc))

        try:
            result["emergence"] = await collect_emergence_snapshot(
                result["actions"].get("by_action", {}),
                redis,
            )
        except Exception as em_exc:
            logger.debug("emergence_metrics_compute_failed", error=str(em_exc))

        return {"data": result}
    except Exception as e:
        logger.error("detailed_metrics_failed", error=str(e), exc_info=True)
        raise HTTPException(500, "Internal server error") from e
