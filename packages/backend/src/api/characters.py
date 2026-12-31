"""角色相关 API 路由

包含：
- 角色列表与详情查询
- 角色反思 / 计划 / 行为历史
- 角色移动、作息、关系、互动
- 角色状态历史与消息历史
"""

from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import desc, select
from structlog import get_logger

from src.auth.rbac import PrincipalWithRole, is_privileged, require_role
from src.core.clock import world_hour as _clock_world_hour
from src.core.clock import world_time_from_state as _world_time_from_state
from src.db.models import Character, CharacterState, CharacterStateHistory
from src.db.repositories import (
    ActionRepository,
    CharacterRepository,
    ConversationRepository,
    MessageRepository,
    PlanRepository,
    ReflectionRepository,
    RelationRepository,
)
from src.db.session import db
from src.modules import RelationGraph
from src.runtime import get_movement_system, get_redis, get_schedule_system
from src.schemas.characters import (
    ActionsOut,
    CharacterDetailOut,
    CharacterListOut,
    NearbyOut,
    PlansOut,
    ReflectionsOut,
    RelationsOut,
    ScheduleOut,
    StateHistoryOut,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/api/v1", tags=["characters"])


_DEFAULT_WORLD_HOUR = 8
AdminOrOperator = Annotated[dict[str, Any], Depends(require_role("admin", "operator"))]


def _world_hour_from_state(world_state: dict[bytes | str, bytes | str]) -> int:
    """从 world:state 哈希解析当前世界小时（兼容 ISO datetime 与 HH:MM）。"""
    return _clock_world_hour(world_state, fallback=_DEFAULT_WORLD_HOUR)


@router.get("/characters", response_model=CharacterListOut)
async def list_characters(limit: int = 100, active_only: bool = False) -> dict[str, Any]:
    """获取角色列表

    Args:
        limit: 返回数量限制（默认 100，最大 200，避免 24+ 居民被默认 20 静默截断）
        active_only: 是否只返回活跃角色（默认 False）

    Returns:
        角色列表
    """
    limit = min(max(limit, 1), 200)
    rows: list[tuple[Character, CharacterState | None]] = []
    async with db.session() as session:
        repo = CharacterRepository(session)
        if hasattr(repo, "list_with_states"):
            rows = await repo.list_with_states(limit=limit, active_only=active_only)
        elif active_only:
            rows = [(c, None) for c in (await repo.get_active_characters())[:limit]]
        else:
            rows = [(c, None) for c in await repo.list_all(limit)]

    return {
        "data": [
            {
                "id": str(c.id),
                "name": c.name,
                "age": c.age,
                "occupation": c.occupation,
                "is_active": c.is_active,
                "avatar_url": c.avatar_url,
                "traits": c.traits,
                "backstory": c.backstory,
                "location": st.location if st is not None else None,
                "mood": st.mood if st is not None else None,
            }
            for c, st in rows
        ],
        "total": len(rows),
    }


@router.get("/characters/{character_id}", response_model=CharacterDetailOut)
async def get_character(character_id: str) -> dict[str, Any]:
    """获取角色详情

    Args:
        character_id: 角色 UUID

    Returns:
        角色档案 + 实时状态
    """
    try:
        cid = UUID(character_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid UUID format") from None

    # 编排逻辑下沉 Service 层，路由只做校验与 404 语义
    from src.services import CharacterService

    async with db.session() as session:
        detail = await CharacterService(session).get_character_detail(cid)

    if detail is None:
        raise HTTPException(status_code=404, detail="Character not found")

    return detail


@router.get("/characters/{character_id}/reflections", response_model=ReflectionsOut)
async def get_reflections(character_id: str, limit: int = 10) -> dict[str, Any]:
    """获取角色反思记录

    Args:
        character_id: 角色 UUID
        limit: 返回数量限制（默认 10）

    Returns:
        角色最近的反思记录（按创建时间倒序）
    """
    try:
        cid = UUID(character_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid UUID format") from None

    limit = min(max(limit, 1), 100)
    async with db.session() as session:
        repo = ReflectionRepository(session)
        reflections = await repo.get_by_character(cid, limit)

    return {
        "data": [
            {
                "id": str(r.id),
                "content": r.content,
                "created_at": r.created_at.isoformat(),
            }
            for r in reflections
        ],
        "total": len(reflections),
    }


@router.get("/characters/{character_id}/plans", response_model=PlansOut)
async def get_plans(character_id: str) -> dict[str, Any]:
    """获取角色进行中的计划

    Args:
        character_id: 角色 UUID

    Returns:
        角色所有 active 状态的计划（按优先级降序）
    """
    try:
        cid = UUID(character_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid UUID format") from None

    world_now: datetime | None = None
    redis = get_redis()
    if redis is not None:
        try:
            world_state = await redis.hgetall("world:state")
            world_now = _world_time_from_state(world_state)
        except Exception:
            world_now = None

    async with db.session() as session:
        repo = PlanRepository(session)
        plans = await repo.get_active_plans(cid, world_time=world_now)

    return {
        "data": [
            {
                "id": str(p.id),
                "type": p.type,
                "title": p.title,
                "description": p.description,
                "status": p.status,
                "priority": p.priority,
                "progress": p.progress,
                "deadline": p.deadline.isoformat() if p.deadline else None,
                "created_at": p.created_at.isoformat(),
                "updated_at": p.updated_at.isoformat() if p.updated_at else None,
            }
            for p in plans
        ],
        "total": len(plans),
    }


@router.get("/characters/{character_id}/actions", response_model=ActionsOut)
async def get_action_history(character_id: str, limit: int = 50) -> dict[str, Any]:
    """获取角色行为历史

    Args:
        character_id: 角色 UUID
        limit: 返回数量限制（默认 50）

    Returns:
        角色行为时间线（按时间倒序）
    """
    try:
        cid = UUID(character_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid UUID format") from None

    limit = min(max(limit, 1), 200)
    async with db.session() as session:
        repo = ActionRepository(session)
        actions = await repo.get_by_character(cid, limit)

    return {
        "data": [
            {
                "id": str(a.id),
                "action_id": a.action_id,
                "action_name": a.action_name,
                "params": a.params,
                "reason": a.reason,
                "result": a.result,
                "duration_minutes": a.duration_minutes,
                "location": a.location,
                "related_characters": a.related_characters,
                "timestamp": a.timestamp.isoformat(),
            }
            for a in actions
        ],
        "total": len(actions),
    }


@router.post("/characters/{character_id}/move")
async def move_character(
    character_id: str,
    to_scene: str,
    _user: AdminOrOperator,
    hour: int | None = None,
) -> dict[str, Any]:
    """管理员/运维手动移动角色：先持锁并提交 PG 事务，再更新 Redis 位置与场景占用。"""
    movement_system = get_movement_system()
    redis = get_redis()
    if not movement_system or not redis:
        raise HTTPException(status_code=503, detail="Movement system not initialized")

    try:
        cid = UUID(character_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid UUID format") from None

    world_state = await redis.hgetall("world:state")
    if hour is None:
        hour = _world_hour_from_state(world_state)
    world_dt = _world_time_from_state(world_state)
    is_workday = world_dt.weekday() < 5 if world_dt is not None else True

    from src.core.locks import (
        SHORT_CRITICAL_SECTION_TTL,
        TICK_LOCK_PREFIX,
        fenced_state_write,
        release_lock,
        try_acquire_lock,
    )
    from src.db.models import ActionRecord

    # 先获取角色 Tick 锁再读取 from_scene，消除「读旧位置 -> 锁被释放 -> 写新位置」TOCTOU 导致的幽灵场景占用
    tick_lock_key = f"{TICK_LOCK_PREFIX}{cid}"
    move_token = await try_acquire_lock(redis, tick_lock_key, SHORT_CRITICAL_SECTION_TTL)
    if move_token is None:
        raise HTTPException(status_code=409, detail="角色 Tick 正在运行，请稍后重试")
    try:
        current_state = await redis.hgetall(f"char:{cid}:state")
        raw_from = current_state.get("location") if current_state else None
        if raw_from is None and current_state:
            raw_from = current_state.get(b"location")
        from_scene = (
            (raw_from.decode("utf-8") if isinstance(raw_from, bytes | bytearray) else str(raw_from or ""))
            .strip()
            .strip('"')
        )
        if not from_scene:
            async with db.session() as read_session:
                pair = await CharacterRepository(read_session).get_character_with_state(cid)
            if pair is None:
                raise HTTPException(status_code=404, detail="Character not found")
            from_scene = pair[1].location or "home"

        # 在锁内做纯校验（同步遵守 workday_only 周末闭馆规则，避免失败时污染计数）
        try:
            result = await movement_system.calculate_move(from_scene, to_scene, hour=hour, is_workday=is_workday)
        except TypeError:
            result = await movement_system.calculate_move(from_scene, to_scene, hour=hour)
        if not result.success:
            raise HTTPException(status_code=400, detail=result.reason)

        async with db.session() as session:
            await ActionRepository(session).add(
                ActionRecord(
                    character_id=cid,
                    action_id="move",
                    action_name="移动",
                    params={"target_scene": to_scene, "source": "api"},
                    reason=None,
                    result=str(result.path),
                    duration_minutes=result.total_minutes,
                    location=to_scene,
                    related_characters=[],
                )
            )
            cas_ok = await CharacterRepository(session).update_state_cas(cid, location=to_scene)
            if not cas_ok:
                raise HTTPException(status_code=409, detail="角色状态已变化，请刷新后重试")
        written = await fenced_state_write(
            redis, tick_lock_key, move_token, f"char:{cid}:state", {"location": to_scene}
        )
        if not written:
            from src.core.reconcile import request_character_repair

            await request_character_repair(redis, cid)
            raise HTTPException(status_code=409, detail="角色状态已被并发更新，请刷新后重试")
        if from_scene != to_scene:
            await movement_system.scene_loader.record_movement(str(cid), from_scene, to_scene)
    finally:
        try:
            await release_lock(redis, tick_lock_key, move_token)
        except Exception:
            logger.warning("api_move_lock_release_failed", character_id=character_id)

    from src.api.town_helpers import invalidate_town_view_cache

    invalidate_town_view_cache()
    return {
        "success": True,
        "from": from_scene,
        "to": to_scene,
        "duration_minutes": result.total_minutes,
        "path": result.path,
    }


@router.get("/characters/{character_id}/schedule", response_model=ScheduleOut)
async def get_character_schedule(character_id: str, hour: int | None = None) -> dict[str, Any]:
    """获取角色作息状态

    Args:
        character_id: 角色 ID
        hour: 查询的小时（默认当前小时）
    """
    schedule_system = get_schedule_system()
    if not schedule_system:
        raise HTTPException(status_code=503, detail="Schedule system not initialized")

    try:
        cid = UUID(character_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid UUID format") from None

    # 获取角色 traits
    async with db.session() as session:
        repo = CharacterRepository(session)
        char_data = await repo.get_by_id(cid)

    if not char_data:
        raise HTTPException(status_code=404, detail="Character not found")

    schedule_type = schedule_system.get_schedule_from_traits(char_data.traits or {})

    if hour is None:
        redis = get_redis()
        world_state = await redis.hgetall("world:state") if redis else {}
        hour = _world_hour_from_state(world_state)
    elif not (0 <= hour <= 23):
        raise HTTPException(status_code=400, detail="hour must be between 0 and 23")

    level = schedule_system.get_activity_level(schedule_type, hour)
    is_sleeping = schedule_system.is_sleeping(schedule_type, hour)
    regen_rate = schedule_system.get_stamina_regen_rate(schedule_type, hour)

    return {
        "character_id": character_id,
        "schedule_type": schedule_type,
        "hour": hour,
        "activity_level": level.value,
        "is_sleeping": is_sleeping,
        "stamina_regen_rate": regen_rate,
    }


@router.get("/characters/{character_id}/relations", response_model=RelationsOut)
async def get_character_relations(character_id: str) -> dict[str, Any]:
    """获取角色的所有关系"""
    redis = get_redis()
    if not redis:
        raise HTTPException(status_code=503, detail="Redis not connected")

    try:
        cid = UUID(character_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid UUID format") from None

    async with db.session() as session:
        graph = RelationGraph(session, redis)
        relations = await graph.get_all_relations(cid)
        # 批量解析目标角色名：前端关系图谱展示名称而非 UUID
        target_ids = [r.target_id for r in relations]
        names: dict[UUID, str] = {}
        if target_ids:
            rows = await session.execute(select(Character.id, Character.name).where(Character.id.in_(target_ids)))
            names = {row[0]: row[1] for row in rows.all()}

    return {
        "data": [
            {
                "target_id": str(r.target_id),
                "target_name": names.get(r.target_id),
                "relationship_type": r.relationship_type,
                "strength": r.strength,
                "last_interaction_at": r.last_interaction_at.isoformat() if r.last_interaction_at else None,
                "notes": r.notes,
            }
            for r in relations
        ],
        "total": len(relations),
    }


@router.get("/characters/{character_id}/nearby", response_model=NearbyOut)
async def get_character_nearby(character_id: str) -> dict[str, Any]:
    """获取与该角色同场景的其他角色（多智能体交互可见性）

    用于前端展示「当前场景中还有谁」，让用户感知到角色间的社交可能性。
    返回数据含角色档案、当前动作、与查询角色的关系强度。

    Args:
        character_id: 角色 UUID

    Returns:
        {
            "data": [
                {
                    "id": "...",
                    "name": "...",
                    "personality": "...",
                    "mood": "...",
                    "current_action_name": "...",
                    "relationship_type": "...",
                    "strength": 50,
                    "location": "cafe"
                }
            ],
            "total": N,
            "location": "cafe"
        }
    """
    redis = get_redis()
    if not redis:
        raise HTTPException(status_code=503, detail="Redis not connected")

    try:
        cid = UUID(character_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid UUID format") from None

    # 读取当前位置（Redis 优先；兼容 bytes 键与带引号的 JSON 字符串编码）
    redis_state = await redis.hgetall(f"char:{cid}:state")
    raw_location = redis_state.get("location") if redis_state else None
    if raw_location is None and redis_state:
        raw_location = redis_state.get(b"location")
    location: str | None = None
    if raw_location is not None:
        from src.core.state_codec import decode_state_value

        decoded_loc = decode_state_value("location", raw_location)
        if isinstance(decoded_loc, str) and decoded_loc.strip().strip('"'):
            location = decoded_loc.strip().strip('"')
    if not location:
        # 降级到 PG
        async with db.session() as session:
            repo = CharacterRepository(session)
            char_data = await repo.get_character_with_state(cid)
        if char_data is None:
            raise HTTPException(status_code=404, detail="Character not found")
        _, state = char_data
        location = state.location

    if not location:
        return {"data": [], "total": 0, "location": None}

    # 查询同场景其他角色并单次批量加载关系（只读路径不触发关系行创建，消除 N+1）
    async with db.session() as session:
        repo = CharacterRepository(session)
        others = await repo.get_characters_by_location(location=location, exclude_id=cid)
        rels = await RelationRepository(session).get_relations(cid)
        rel_by_target = {r.target_id: r for r in rels}

        result_data = []
        for other_char, other_state in others:
            rel = rel_by_target.get(other_char.id)
            rel_type = rel.relationship_type if rel else "stranger"
            strength = rel.strength if rel else 0

            personality = (other_char.traits or {}).get("personality", [])
            personality_text = "、".join(personality) if isinstance(personality, list) else str(personality)

            current_action_name = None
            if other_state.current_action:
                current_action_name = other_state.current_action.get("action_name")

            result_data.append(
                {
                    "id": str(other_char.id),
                    "name": other_char.name,
                    "personality": personality_text,
                    "mood": other_state.mood,
                    "current_action_name": current_action_name,
                    "relationship_type": rel_type,
                    "strength": strength,
                    "location": location,
                }
            )

    return {
        "data": result_data,
        "total": len(result_data),
        "location": location,
    }


@router.post("/characters/{character_id}/relations/{target_id}/interact")
async def record_interaction(
    character_id: str,
    target_id: str,
    _user: AdminOrOperator,
    strength_delta: int = 0,
    notes: str | None = None,
) -> dict[str, Any]:
    """记录角色间互动并更新关系（需 admin/operator 权限）。"""
    redis = get_redis()
    if not redis:
        raise HTTPException(status_code=503, detail="Redis not connected")

    try:
        cid = UUID(character_id)
        tid = UUID(target_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid UUID format") from None

    if cid == tid:
        raise HTTPException(status_code=400, detail="character_id and target_id must differ")

    deferred_graph: Any = None
    async with db.session() as session:
        try:
            graph = RelationGraph(session, redis, defer_cache=True)
        except TypeError:
            graph = RelationGraph(session, redis)
        try:
            snap_a, snap_b = await graph.update_on_interaction(cid, tid, strength_delta, notes)
            if hasattr(graph, "flush_cache") and getattr(graph, "defer_cache", False):
                deferred_graph = graph
        except Exception as e:
            logger.error(
                "record_interaction_failed",
                character_id=character_id,
                target_id=target_id,
                error=str(e),
                exc_info=True,
            )
            raise HTTPException(status_code=500, detail="Internal server error") from e

    if deferred_graph is not None:
        try:
            await deferred_graph.flush_cache()
        except Exception as exc:
            logger.warning("record_interaction_cache_flush_failed", error=str(exc))

    return {
        "a_to_b": {
            "relationship_type": snap_a.relationship_type,
            "strength": snap_a.strength,
        },
        "b_to_a": {
            "relationship_type": snap_b.relationship_type,
            "strength": snap_b.strength,
        },
    }


@router.get("/characters/{character_id}/state-history", response_model=StateHistoryOut)
async def get_character_state_history(character_id: UUID, limit: int = 50) -> dict[str, Any]:
    """获取角色状态历史记录（用于状态图表）

    Args:
        character_id: 角色 ID
        limit: 返回记录数（默认 50，最大 500）

    Returns:
        状态历史列表（按时间正序，便于前端绘制曲线）
    """
    limit = min(max(limit, 1), 500)
    async with db.session() as session:
        # 优先从 character_state_history 表查询（每次状态更新都会写入快照）
        stmt = (
            select(CharacterStateHistory)
            .where(CharacterStateHistory.character_id == character_id)
            .order_by(desc(CharacterStateHistory.recorded_at))
            .limit(limit)
        )
        result = await session.execute(stmt)
        history_records = list(result.scalars())

        if history_records:
            return {
                "data": [
                    {
                        "stamina": h.stamina,
                        "satiety": h.satiety,
                        "mood": h.mood,
                        "money": h.money,
                        "phone_battery": h.phone_battery,
                        "social_energy": h.social_energy,
                        "location": h.location,
                        "action_id": h.action_id,
                        "updated_at": h.recorded_at.isoformat() if h.recorded_at else None,
                    }
                    for h in reversed(history_records)
                ],
                "total": len(history_records),
                "source": "history",
            }

        # 回退：历史表暂无数据时返回当前状态（至少一个点）
        cur_stmt = select(CharacterState).where(CharacterState.character_id == character_id)
        cur_result = await session.execute(cur_stmt)
        state = cur_result.scalar_one_or_none()

    if state is None:
        return {"data": [], "total": 0, "source": "empty"}

    return {
        "data": [
            {
                "stamina": state.stamina,
                "satiety": state.satiety,
                "mood": state.mood,
                "money": state.money,
                "phone_battery": state.phone_battery,
                "social_energy": state.social_energy,
                "location": state.location,
                "action_id": None,
                "updated_at": state.updated_at.isoformat() if state.updated_at else None,
            }
        ],
        "total": 1,
        "source": "current",
    }


@router.get("/characters/{character_id}/messages")
async def get_character_messages(
    character_id: UUID,
    user: PrincipalWithRole,
    limit: int = 50,
) -> dict[str, Any]:
    """获取角色的消息历史（跨会话）

    归属校验：普通用户仅返回本人与该角色的会话消息，
    admin/operator 可跨用户聚合。

    Args:
        character_id: 角色 ID
        user: 鉴权主体（含 RBAC 角色）
        limit: 返回数量上限

    Returns:
        消息列表（按时间正序）
    """
    privileged = is_privileged(user)
    auth_user_id = user["user_id"]
    limit = min(max(limit, 1), 500)

    def _msg_sort_key(msg: Any) -> datetime:
        ts = getattr(msg, "created_at", None)
        if not isinstance(ts, datetime):
            return datetime.min.replace(tzinfo=UTC)
        return ts if ts.tzinfo is not None else ts.replace(tzinfo=UTC)

    async with db.session() as session:
        conv_repo = ConversationRepository(session)
        msg_repo = MessageRepository(session)
        if not privileged and hasattr(conv_repo, "list_by_user_and_character"):
            # 精确按 (user_id, character_id) 查询本人会话，避免热门角色超 100 位访客时挤出本人聊天历史
            conversations = await conv_repo.list_by_user_and_character(auth_user_id, character_id, limit=20)
        else:
            conversations = await conv_repo.list_by_character(character_id, limit=100)
            if not privileged:
                # 兼容仅实现 list_by_character 的轻量单测替身：仅保留本人会话，防止泄露他人私信
                conversations = [c for c in conversations if c.user_id == auth_user_id]
        if not conversations:
            return {"data": [], "total": 0}
        if len(conversations) > 1 and hasattr(msg_repo, "list_by_conversations"):
            # 多会话场景走单条 IN 查询，避免 admin/operator 跨百个会话 N+1 拉取数万行再内存截断
            all_messages = await msg_repo.list_by_conversations(
                [conv.id for conv in conversations],
                limit=limit,
                order_desc=True,
            )
            all_messages.reverse()
        else:
            all_messages = []
            for conv in conversations:
                msgs = await msg_repo.list_by_conversation(
                    conversation_id=conv.id,
                    limit=limit,
                    order_desc=True,
                )
                all_messages.extend(msgs)
            # 按时间倒序截断后转为时间正序（旧到新）
            all_messages.sort(key=_msg_sort_key, reverse=True)
            all_messages = all_messages[:limit]
            all_messages.reverse()
    return {
        "data": [
            {
                "id": str(m.id),
                "conversation_id": str(m.conversation_id),
                "sender": m.sender,
                "content": m.content,
                "created_at": m.created_at.isoformat() if m.created_at else None,
                "timestamp": m.created_at.isoformat() if m.created_at else None,
                "share_type": (
                    extra["share_type"]
                    if isinstance((extra := getattr(m, "extra_data", None)), dict) and "share_type" in extra
                    else None
                ),
                "memory_cues": (
                    extra["memory_cues"]
                    if isinstance(extra, dict) and isinstance(extra.get("memory_cues"), list)
                    else None
                ),
                "incognito": bool(isinstance(extra, dict) and extra.get("incognito")),
            }
            for m in all_messages
        ],
        "total": len(all_messages),
    }
