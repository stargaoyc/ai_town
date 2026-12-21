"""管理接口 API 路由

提供强制 Tick、世界时间重置、系统状态查询、角色卡导入、
向量检索调试、日志/指标查询、运行时配置管理等管理功能。

所有接口前缀：/api/v1/admin
"""

import asyncio
import json
import types
from collections import defaultdict, deque
from datetime import datetime
from typing import Annotated, Any, Literal, get_args, get_origin
from uuid import UUID

import yaml
from fastapi import APIRouter, Body, Depends, HTTPException, Response
from fastapi.responses import PlainTextResponse
from prometheus_client import REGISTRY
from prometheus_client.exposition import generate_latest
from prometheus_client.parser import text_string_to_metric_families
from pydantic import BaseModel
from sqlalchemy import desc, select, text
from structlog import get_logger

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
from src.core.world.evolutions.time_evolution import (
    TIME_KEY,
    compute_day_phase,
    compute_season,
)
from src.cost_control import BudgetExceeded, CircuitOpen
from src.db.models import Conversation, Message, WorldSnapshot
from src.db.repositories import CharacterRepository, MemoryRepository
from src.db.session import db
from src.modules import CharacterImporter
from src.observability.logging import _ensure_log_dir
from src.runtime import (
    get_character_engine,
    get_duration_calculator,
    get_embedding_worker,
    get_llm,
    get_movement_system,
    get_partition_scheduler,
    get_redis,
    get_registry,
    get_scene_loader,
    get_schedule_system,
    get_world_engine,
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
from src.security.rate_limit_dep import rate_limit

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])
logger = get_logger(__name__)

# 依赖类型别名（避免 B008：不在函数默认参数中调用 Depends/Body）
_env_defaults: Settings | None = None


def _get_env_defaults() -> Settings:
    """环境默认值单例（避免每次请求重新解析 .env）。"""
    global _env_defaults
    if _env_defaults is None:
        _env_defaults = Settings()  # type: ignore[call-arg]
    return _env_defaults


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
            from src.messaging.event_subscriber import CHANNEL_ADMIN_COMMAND
            from src.runtime import RUNTIME_INSTANCE_ID

            payload = json.dumps(
                {
                    "command": "character.tick",
                    "character_id": character_id,
                    "origin": RUNTIME_INSTANCE_ID,
                }
            )
            await redis.publish(CHANNEL_ADMIN_COMMAND, payload)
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
        return {"message": f"Tick executed for character {character_id}", "count": 1}

    async with db.session() as session:
        characters = await CharacterRepository(session).get_active_characters()

    if not characters:
        return {"message": "No active characters found", "count": 0}

    # 并发推进（受引擎内部 Semaphore 限流），避免串行遍历触发网关超时
    outcomes = await character_engine.tick_all_active(characters)
    success_count = 0
    for char, exc in outcomes:
        if exc is None:
            success_count += 1
        else:
            logger.error("force_tick_failed", character_id=str(char.id), error=str(exc), exc_info=exc)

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
            from src.messaging.event_subscriber import CHANNEL_ADMIN_COMMAND
            from src.runtime import RUNTIME_INSTANCE_ID

            payload = json.dumps({"command": "world.tick", "origin": RUNTIME_INSTANCE_ID})
            await redis.publish(CHANNEL_ADMIN_COMMAND, payload)
            return {"message": "World tick command dispatched to worker leader", "dispatched": True}
        raise HTTPException(status_code=503, detail="World engine not initialized")

    # 仅 Leader 可推进世界状态，防止多副本分叉
    if not world_engine.is_leader:
        raise HTTPException(
            status_code=409,
            detail="This instance is not the World Tick leader; the leader executes ticks on its own schedule",
        )

    if not await world_engine._is_still_leader():
        raise HTTPException(status_code=409, detail="leader 已易主")

    try:
        await world_engine.execute_tick()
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

    # 提前校验 ISO 时间格式，避免派发无效指令
    if new_time:
        try:
            datetime.fromisoformat(new_time)
        except (ValueError, TypeError):
            raise HTTPException(status_code=400, detail=f"Invalid time format: {new_time}") from None

    world_engine = get_world_engine()
    if world_engine is None:
        if not settings.run_background_workers:
            from src.messaging.event_subscriber import CHANNEL_ADMIN_COMMAND
            from src.runtime import RUNTIME_INSTANCE_ID

            payload = json.dumps(
                {"command": "world.reset_time", "new_time": new_time, "origin": RUNTIME_INSTANCE_ID},
                ensure_ascii=False,
            )
            await redis.publish(CHANNEL_ADMIN_COMMAND, payload)
            return {"message": "World time reset command dispatched to worker leader", "dispatched": True}
        raise HTTPException(status_code=503, detail="World engine not initialized")
    if not await world_engine._is_still_leader():
        raise HTTPException(status_code=409, detail="leader 已易主")

    # 读取旧时间用于日志
    old_state = await redis.hgetall("world:state:time")
    old_time = old_state.get("world_time", "unknown") if old_state else "none"

    # 清除时间状态
    await redis.delete("world:state:time")
    # 同时清除主哈希中的 world_time 字段
    await redis.hdel("world:state", "world_time")

    # 如果指定了新时间，直接写入
    if new_time:
        try:
            parsed = datetime.fromisoformat(new_time)
            await redis.hset(
                TIME_KEY,
                mapping={
                    "world_time": parsed.isoformat(),
                    "tick_id": "0",
                    "day_phase": compute_day_phase(parsed.hour),
                    "season": compute_season(parsed.month),
                },
            )
            # 同步到主哈希
            await redis.hset(
                "world:state",
                mapping={
                    "world_time": parsed.isoformat(),
                    "tick_id": "0",
                },
            )
            logger.info("world_time_reset", old_time=old_time, new_time=parsed.isoformat(), source="api_specified")
            return {
                "message": "World time reset successfully",
                "old_time": old_time,
                "new_time": parsed.isoformat(),
            }
        except (ValueError, TypeError):
            raise HTTPException(status_code=400, detail=f"Invalid time format: {new_time}") from None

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
    if redis:
        try:
            time_state = await redis.hgetall("world:state:time")
            if time_state:
                wt_raw = time_state.get("world_time", "")
                try:
                    parsed = json.loads(wt_raw)
                    current_world_time = parsed if isinstance(parsed, str) else wt_raw
                except (json.JSONDecodeError, TypeError):
                    current_world_time = wt_raw
            if not cluster_world_running:
                ws = await redis.hgetall("world:state")
                if ws and ws.get("tick_id"):
                    cluster_tick_id = int(ws["tick_id"])
                    cluster_world_running = True
        except Exception:
            pass
    return {
        "redis": "connected" if redis else "disconnected",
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


# === Phase 2 API：角色卡导入 ===


@router.post("/characters/import", dependencies=[Depends(rate_limit("char_import", 10, 60))])
async def import_character_card(
    payload: BodyDict,
    user: Admin,
) -> dict[str, Any]:
    """导入角色卡 YAML 文件

    通过 JSON body 提供 yaml 字段（值为 YAML 字符串）。
    同名角色将更新档案与初始状态，保留历史数据（记忆/行为/关系）。

    Args:
        payload: JSON body，包含 yaml 字段

    Returns:
        创建或更新的角色信息
    """
    redis = get_redis()
    if not redis:
        raise HTTPException(status_code=503, detail="Redis not connected")

    yaml_text = payload.get("yaml")
    if not yaml_text:
        raise HTTPException(
            status_code=422,
            detail="请在 JSON body 中提供 yaml 字段",
        )

    try:
        data = yaml.safe_load(yaml_text)
    except yaml.YAMLError as e:
        raise HTTPException(status_code=400, detail=f"YAML 解析失败: {e}") from e

    async with db.session() as session:
        repo = CharacterRepository(session)
        importer = CharacterImporter(session, redis)

        # 同名角色：更新而非拒绝（保留历史数据，仅刷新档案和初始状态）
        name = data.get("name") if isinstance(data, dict) else None
        existing = await repo.get_by_name(name) if name else None
        updated = False
        character: Any = None

        try:
            if existing:
                character = await importer.update_from_dict(existing, data)
                updated = True
            else:
                character = await importer.import_from_dict(data)
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"角色卡校验失败: {e}") from e

    return {
        "message": "角色更新成功" if updated else "角色导入成功",
        "updated": updated,
        "character": {
            "id": str(character.id),
            "name": character.name,
            "age": character.age,
            "occupation": character.occupation,
        },
    }


@router.post("/characters/import-batch", response_model=FlexibleOut)
async def import_characters_batch(
    payload: BodyDict,
    user: Admin,
) -> dict[str, Any]:
    """批量导入角色卡（多角色 YAML，用 --- 分隔）

    Args:
        payload: JSON body，包含 yaml 字段（多角色 YAML 文本）

    Returns:
        导入结果统计
    """
    redis = get_redis()
    if not redis:
        raise HTTPException(status_code=503, detail="Redis not connected")

    yaml_text = payload.get("yaml")
    if not yaml_text:
        raise HTTPException(
            status_code=422,
            detail="请在 JSON body 中提供 yaml 字段",
        )

    # 解析多文档 YAML（--- 分隔）
    try:
        docs = list(yaml.safe_load_all(yaml_text))
    except yaml.YAMLError as e:
        raise HTTPException(status_code=400, detail=f"YAML 解析失败: {e}") from e

    docs = [d for d in docs if d]  # 过滤空文档

    async with db.session() as session:
        repo = CharacterRepository(session)
        importer = CharacterImporter(session, redis)
        characters = []
        updated_count = 0
        for i, data in enumerate(docs):
            try:
                # 单条包裹 SAVEPOINT，避免某条失败毒化整个批量事务
                async with session.begin_nested():
                    name = data.get("name") if isinstance(data, dict) else None
                    existing = await repo.get_by_name(name) if name else None
                    if existing:
                        character = await importer.update_from_dict(existing, data)
                        updated_count += 1
                    else:
                        character = await importer.import_from_dict(data)
                characters.append(character)
            except Exception as e:
                logger.warning("batch_import_item_failed", index=i, error=str(e))

    return {
        "message": f"批量完成: 新增 {len(characters) - updated_count} 个，更新 {updated_count} 个",
        "characters": [{"id": str(c.id), "name": c.name} for c in characters],
        "total": len(characters),
        "updated": updated_count,
        "created": len(characters) - updated_count,
    }


@router.delete("/characters/{character_id}", response_model=FlexibleOut)
async def delete_character(
    character_id: UUID,
    user: Admin,
) -> dict[str, Any]:
    """删除角色及其所有相关数据（管理接口，仅 admin）

    删除范围（依赖 PG ON DELETE CASCADE 自动级联）：
    - characters / character_states / character_state_history
    - action_records / memory_episodes / reflections / reflection_sources
    - plans / person_memories / conversations→messages / relations / character_diaries
    - Redis 状态键 char:{id}:state

    Args:
        character_id: 角色 ID

    Returns:
        删除结果

    Raises:
        404: 角色不存在
    """
    redis = get_redis()

    async with db.session() as session:
        repo = CharacterRepository(session)
        deleted = await repo.delete_character(character_id, redis)

    if not deleted:
        raise HTTPException(status_code=404, detail=f"角色不存在: {character_id}")

    logger.info(
        "admin_character_deleted",
        character_id=str(character_id),
        operator=user.get("user_id"),
    )

    return {
        "success": True,
        "message": f"角色 {character_id} 已删除",
        "character_id": str(character_id),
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
    """获取最近的系统日志（从 data/logs/backend.log 读取）

    Args:
        lines: 返回的日志行数（最大 500）
        level: 日志级别过滤（debug/info/warning/error），不传则返回所有

    Returns:
        日志条目列表（按时间倒序，每条为 JSON 解析后的 dict）
    """
    lines = min(max(lines, 1), 500)

    try:
        log_dir = _ensure_log_dir()
        log_file = log_dir / "backend.log"
        if not log_file.exists():
            return {"data": [], "total": 0, "source": str(log_file)}

        def _read_tail_lines(path: str, max_lines: int) -> list[str]:
            with open(path, encoding="utf-8", errors="replace") as f:
                return list(deque(f, maxlen=max_lines))

        # 指定级别过滤时扩大尾部扫描窗口，避免最新行全为 info 导致过滤后空集
        scan_window = min(lines * 10, 5000) if level else lines
        recent_lines = await asyncio.to_thread(_read_tail_lines, str(log_file), scan_window)

        logs = []
        for line in reversed(recent_lines):
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
                if level:
                    entry_level = str(entry.get("level", "")).lower()
                    if entry_level != level.lower():
                        continue
                logs.append(entry)
            except json.JSONDecodeError:
                if level and level.lower() != "info":
                    continue
                logs.append({"event": line, "level": "info", "timestamp": ""})
            if len(logs) >= lines:
                break

        return {
            "data": logs,
            "total": len(logs),
            "source": str(log_file),
        }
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
    """解析 Prometheus 指标为结构化 JSON（按 sample.name 精确匹配并跳过 _created 序列）。"""
    try:
        raw_text = generate_latest(REGISTRY).decode("utf-8")
        families = list(text_string_to_metric_families(raw_text))

        result: dict[str, Any] = {
            "world": {},
            "characters": {},
            "actions": {},
            "llm": {},
            "messages": {},
            "database": {},
            "system": {},
            "http": {},
        }

        for family in families:
            for sample in family.samples:
                sname = sample.name
                # Counter 的 _created 样本是起始时间戳，跳过避免覆盖计数/费用值
                if sname.endswith("_created"):
                    continue
                labels = sample.labels or {}
                value = sample.value

                # 世界引擎
                if sname == "ai_town_world_tick_total":
                    result["world"]["tick_total"] = int(value)
                elif sname == "ai_town_world_tick_errors_total":
                    result["world"]["errors_total"] = int(value)
                elif sname == "ai_town_world_tick_id":
                    result["world"]["current_tick_id"] = int(value)
                elif sname == "ai_town_world_tick_duration_seconds_sum":
                    result["world"]["duration_sum"] = value
                elif sname == "ai_town_world_tick_duration_seconds_count":
                    result["world"]["duration_count"] = int(value)

                # 角色引擎与双系统决策
                elif sname == "ai_town_character_tick_total":
                    char_id = labels.get("character_id", "unknown")
                    result["characters"].setdefault("by_character", defaultdict(int))
                    result["characters"]["by_character"][char_id] += int(value)
                elif sname == "ai_town_character_tick_errors_total":
                    char_id = labels.get("character_id", "unknown")
                    result["characters"].setdefault("errors_by_character", defaultdict(int))
                    result["characters"]["errors_by_character"][char_id] += int(value)
                elif sname == "ai_town_decision_path_total":
                    path = labels.get("path", "unknown")
                    result["characters"].setdefault("decision_paths", {})
                    result["characters"]["decision_paths"][path] = result["characters"]["decision_paths"].get(
                        path, 0
                    ) + int(value)

                # Action
                elif sname == "ai_town_action_execution_total":
                    action_id = labels.get("action_id", "unknown")
                    status = labels.get("status", "unknown")
                    result["actions"].setdefault("by_action", {})
                    result["actions"]["by_action"].setdefault(action_id, {"success": 0, "failed": 0})
                    result["actions"]["by_action"][action_id][status] = result["actions"]["by_action"][action_id].get(
                        status, 0
                    ) + int(value)

                # LLM、Prompt Cache 与分能力熔断
                elif sname == "ai_town_llm_call_total":
                    model = labels.get("model", "unknown")
                    status = labels.get("status", "unknown")
                    result["llm"].setdefault("calls", {})
                    result["llm"]["calls"].setdefault(model, {"success": 0, "failed": 0})
                    result["llm"]["calls"][model][status] = result["llm"]["calls"][model].get(status, 0) + int(value)
                elif sname == "ai_town_llm_tokens_total":
                    model = labels.get("model", "unknown")
                    token_type = labels.get("type", "unknown")
                    result["llm"].setdefault("tokens", {})
                    result["llm"]["tokens"].setdefault(model, {"prompt": 0, "completion": 0})
                    result["llm"]["tokens"][model][token_type] = result["llm"]["tokens"][model].get(
                        token_type, 0
                    ) + int(value)
                elif sname in ("ai_town_llm_cost_total_usd_total", "ai_town_llm_cost_total_usd"):
                    result["llm"]["cost_total_usd"] = float(value)
                elif sname == "ai_town_llm_prompt_cache_tokens_total":
                    kind = labels.get("kind", "unknown")
                    result["llm"].setdefault("prompt_cache", {"cached": 0, "uncached": 0})
                    result["llm"]["prompt_cache"][kind] = result["llm"]["prompt_cache"].get(kind, 0) + int(value)
                elif sname == "ai_town_circuit_breaker_state":
                    cap = labels.get("capability", "chat")
                    result["llm"].setdefault("circuit_breakers", {})
                    result["llm"]["circuit_breakers"][cap] = int(value)

                # 消息
                elif sname == "ai_town_message_processed_total":
                    platform = labels.get("platform", "unknown")
                    status = labels.get("status", "unknown")
                    result["messages"].setdefault("by_platform", {})
                    result["messages"]["by_platform"].setdefault(platform, {"success": 0, "failed": 0})
                    result["messages"]["by_platform"][platform][status] = result["messages"]["by_platform"][
                        platform
                    ].get(status, 0) + int(value)

                # 系统
                elif sname == "ai_town_active_characters":
                    result["system"]["active_characters"] = int(value)
                elif sname == "ai_town_redis_connected":
                    result["system"]["redis_connected"] = int(value)

                # HTTP
                elif sname == "ai_town_http_request_total":
                    path = labels.get("path", "/")
                    status = labels.get("status", "unknown")
                    result["http"].setdefault("requests", {})
                    result["http"]["requests"].setdefault(path, {"total": 0, "by_status": {}})
                    result["http"]["requests"][path]["total"] += int(value)
                    result["http"]["requests"][path]["by_status"][status] = result["http"]["requests"][path][
                        "by_status"
                    ].get(status, 0) + int(value)

        # 转换 defaultdict 为普通 dict
        if "by_character" in result["characters"]:
            result["characters"]["by_character"] = dict(result["characters"]["by_character"])
        if "errors_by_character" in result["characters"]:
            result["characters"]["errors_by_character"] = dict(result["characters"]["errors_by_character"])

        # 计算汇总
        result["characters"]["tick_total"] = sum(result["characters"].get("by_character", {}).values())
        result["llm"]["tokens_total"] = sum(sum(t.values()) for t in result["llm"].get("tokens", {}).values())
        result["llm"]["calls_total"] = sum(sum(c.values()) for c in result["llm"].get("calls", {}).values())

        # Redis 兜底：Prometheus Counter 重启后归零，从 Redis 读取真实 tick_id
        # 避免 monitoring 页面重启后显示 #0
        redis = get_redis()
        if redis:
            try:
                redis_tick_id = await redis.hget("world:state", "tick_id")
                if redis_tick_id:
                    redis_tick_int = int(redis_tick_id)
                    # 如果 Prometheus gauge 为 0 但 Redis 有值，用 Redis 值
                    if not result["world"].get("current_tick_id") or result["world"]["current_tick_id"] == 0:
                        result["world"]["current_tick_id"] = redis_tick_int
                    # tick_total 也用 Redis tick_id 作为下限（至少跑了这么多 Tick）
                    if not result["world"].get("tick_total") or result["world"]["tick_total"] == 0:
                        result["world"]["tick_total"] = redis_tick_int
            except Exception:
                pass

        # 社会仿真健康度指标（Emergence Telemetry：动作香农熵 / 关系分化度 / 场景人群基尼系数 / 承诺履约率）
        try:
            from src.db.models import Plan, Relation
            from src.modules.town.loader import SceneLoader
            from src.observability.emergence import (
                compute_action_entropy,
                compute_commitment_fulfillment_rate,
                compute_relation_dispersion,
                compute_scene_gini,
            )

            action_totals = {
                aid: int(counts.get("success", 0)) + int(counts.get("failed", 0))
                for aid, counts in result["actions"].get("by_action", {}).items()
            }
            act_entropy = compute_action_entropy(action_totals)

            scene_counts: dict[str, int] = {}
            if redis:
                raw_vis = await redis.hgetall(SceneLoader.VISITORS_KEY)
                scene_counts = {
                    (k.decode("utf-8") if isinstance(k, bytes) else str(k)): int(v)
                    for k, v in (raw_vis or {}).items()
                    if str(v).lstrip("-").isdigit()
                }
            scene_gini = compute_scene_gini(scene_counts)

            async with db.session() as em_session:
                rel_rows = (await em_session.execute(select(Relation.strength, Relation.relationship_type))).all()
                strengths = [int(r[0]) for r in rel_rows]
                tiers = [str(r[1]) for r in rel_rows]
                rel_disp = compute_relation_dispersion(strengths, tiers)

                commitment_rows = (
                    await em_session.execute(select(Plan.status).where(Plan.reason.like("与远方朋友%聊天时的约定")))
                ).all()
                total_commitments = len(commitment_rows)
                completed_commitments = sum(1 for (st,) in commitment_rows if st == "completed")
                fulfillment_rate = compute_commitment_fulfillment_rate(total_commitments, completed_commitments)

            result["emergence"] = {
                "action_shannon_entropy": act_entropy.shannon_entropy,
                "action_normalized_entropy": act_entropy.normalized_entropy,
                "dominant_action": act_entropy.dominant_action,
                "dominant_action_share": act_entropy.dominant_share,
                "scene_crowd_gini": scene_gini,
                "relation_mean_strength": rel_disp.mean_strength,
                "relation_std_strength": rel_disp.std_strength,
                "relation_tier_entropy": rel_disp.tier_entropy,
                "relation_best_friend_ratio": rel_disp.best_friend_ratio,
                "relation_total_edges": rel_disp.total_edges,
                "commitments_total": total_commitments,
                "commitments_completed": completed_commitments,
                "commitment_fulfillment_rate": fulfillment_rate,
            }
        except Exception as em_exc:
            logger.debug("emergence_metrics_compute_failed", error=str(em_exc))

        return {"data": result}
    except Exception as e:
        logger.error("detailed_metrics_failed", error=str(e), exc_info=True)
        raise HTTPException(500, "Internal server error") from e


# === 运行时配置管理 ===
#
# 通过 src.config_runtime 模块统一管理：
# - Pydantic 校验类型与取值范围
# - Redis 覆盖值的加载与持久化
# - 与 settings 对象的同步（向后兼容业务代码）
#
# 详见 src/config_runtime.py


def _unwrap_optional(annotation: Any) -> Any:
    """解包 Optional[X] 注解为 X（RuntimeConfig 字段均为 X | None 形式）"""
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
    """获取运行时配置（环境变量默认值 + Redis 覆盖值）

    Returns:
        各配置项的当前值、默认值、类型和说明
    """
    config = _get_runtime_config_singleton()
    defaults = _get_env_defaults()

    result = []
    for key, field in RuntimeConfig.model_fields.items():
        default_val = getattr(defaults, key)
        override_val = getattr(config, key)
        # 实际生效值读 settings（load/update 时已把覆盖值同步过去）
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
    """更新运行时配置（写入 Redis 覆盖值，无需重启）

    通过 Pydantic 校验后写入 Redis，立即生效。
    无效值或越界值会被拒绝并返回 400。

    Args:
        updates: {key: value} 配置更新字典

    Returns:
        更新结果
    """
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
    """重置单个配置项为默认值（删除 Redis 覆盖）

    Args:
        key: 配置项键名

    Raises:
        400: 未知配置项
    """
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
