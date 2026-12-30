"""小镇场景与实时 2D 地图 API 路由。"""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, HTTPException
from sqlalchemy import select
from structlog import get_logger

from src.api.town_helpers import (
    build_replay_frames as build_replay_frames,
)
from src.api.town_helpers import (
    get_or_build_town_view,
)
from src.api.town_social import (
    GiftDropRequest as GiftDropRequest,
)
from src.api.town_social import (
    TownBulletinRequest as TownBulletinRequest,
)
from src.api.town_social import (
    drop_gift_to_character as drop_gift_to_character,
)
from src.api.town_social import (
    get_recommended_characters as get_recommended_characters,
)
from src.api.town_social import (
    get_town_digest as get_town_digest,
)
from src.api.town_social import (
    list_town_bulletin as list_town_bulletin,
)
from src.api.town_social import (
    post_town_bulletin as post_town_bulletin,
)
from src.api.town_social import (
    router as _town_social_router,
)
from src.core.clock import parse_world_time, world_hour
from src.core.idle_monitor import record_human_activity as record_human_activity
from src.core.locks import (
    fenced_state_write as fenced_state_write,
)
from src.core.locks import (
    release_lock as release_lock,
)
from src.core.locks import (
    try_acquire_lock as try_acquire_lock,
)
from src.core.reconcile import request_character_repair as request_character_repair
from src.core.state_codec import decode_state_value
from src.core.world.evolutions.time_evolution import compute_day_phase
from src.db.models import (
    ActionRecord,
    Character,
    CharacterState,
    CharacterStateHistory,
    WorldEvent,
)
from src.db.repositories import CharacterRepository as CharacterRepository
from src.db.session import db as db
from src.db.session import savepoint
from src.memory.episode_service import EpisodeService as EpisodeService
from src.runtime import (
    get_llm as get_llm,
)
from src.runtime import (
    get_prompts as get_prompts,
)
from src.runtime import (
    get_redis as get_redis,
)
from src.runtime import (
    get_scene_loader as get_scene_loader,
)
from src.schemas.api_out import (
    SceneOut,
    ScenesListOut,
    TownMapOut,
    TownReplayOut,
)

router = APIRouter(prefix="/api/v1/town", tags=["town"])
router.include_router(_town_social_router)
logger = get_logger(__name__)


@router.get("/scenes", response_model=ScenesListOut)
async def list_scenes() -> dict[str, Any]:
    """获取所有场景及其当前拥挤度与在场角色列表。"""
    scene_loader = get_scene_loader()
    if not scene_loader:
        raise HTTPException(status_code=503, detail="Scene loader not initialized")

    scenes = list(scene_loader.get_all_scenes().values())
    if hasattr(scene_loader, "get_all_scenes_runtime"):
        runtime_map = await scene_loader.get_all_scenes_runtime()
        crowded_list = [runtime_map.get(s.id, (0.0, []))[0] for s in scenes]
        present_list = [runtime_map.get(s.id, (0.0, []))[1] for s in scenes]
    else:
        crowded_list, present_list = await asyncio.gather(
            asyncio.gather(*(scene_loader.get_crowdedness(s.id) for s in scenes)),
            asyncio.gather(*(scene_loader.get_present_characters(s.id) for s in scenes)),
        )

    return {
        "data": [
            {
                "id": s.id,
                "name": s.name,
                "description": s.description,
                "type": s.type.value,
                "open_hours": list(s.open_hours),
                "capacity": s.capacity,
                "activities": list(s.activities),
                "workday_only": s.workday_only,
                "crowdedness": crowdedness,
                "characters_present": present,
            }
            for s, crowdedness, present in zip(scenes, crowded_list, present_list, strict=True)
        ],
        "total": len(scenes),
    }


@router.get("/map", response_model=TownMapOut)
async def get_town_map() -> dict[str, Any]:
    """获取可交互 2D 小镇地图实时快照（12 场景状态 + 连通道路 + 全部活跃角色位置与动作）。"""
    scene_loader = get_scene_loader()
    if not scene_loader:
        raise HTTPException(status_code=503, detail="Scene loader not initialized")

    redis = get_redis()
    await record_human_activity(redis)
    cache_key = ("town_map", id(redis), id(db.session), id(scene_loader))
    return await get_or_build_town_view(
        cache_key,
        lambda: _build_town_map_snapshot(scene_loader, redis),
    )


async def _build_town_map_snapshot(scene_loader: Any, redis: Any) -> dict[str, Any]:
    """组装 2D 小镇实时地图快照（供 Singleflight 微缓存调用）。"""
    world_raw = await redis.hgetall("world:state") if redis is not None else {}
    world_map: dict[str, Any] = {
        (k.decode("utf-8") if isinstance(k, bytes | bytearray) else str(k)): (
            v.decode("utf-8") if isinstance(v, bytes | bytearray) else v
        )
        for k, v in (world_raw or {}).items()
    }

    raw_wt = str(world_map.get("world_time") or "")
    if raw_wt.startswith('"'):
        try:
            decoded_wt = json.loads(raw_wt)
            if isinstance(decoded_wt, str):
                raw_wt = decoded_wt
        except (json.JSONDecodeError, TypeError):
            pass

    world_dt = parse_world_time(raw_wt)
    cur_hour = world_hour(world_map, fallback=10)
    is_workday = world_dt.weekday() < 5 if world_dt is not None else True
    day_phase = str(world_map.get("day_phase") or "").strip('"') or compute_day_phase(cur_hour)

    temp_raw = world_map.get("temperature")
    temperature: int | None = None
    if temp_raw is not None:
        temp_clean = str(temp_raw).strip().strip('"')
        if temp_clean:
            try:
                temperature = int(float(temp_clean))
            except (TypeError, ValueError):
                temperature = None

    # 单次 JOIN 加载全部活跃角色与状态 + 近 2 小时场景热闻气泡，避免按场景 N+1 查询
    scene_stories: dict[str, str] = {}
    async with db.session() as session:
        rows = list(
            (
                await session.execute(
                    select(Character, CharacterState)
                    .join(CharacterState, Character.id == CharacterState.character_id)
                    .where(Character.is_active.is_(True))
                )
            ).all()
        )
        name_map = {c.id: c.name for c, _s in rows}
        try:
            async with savepoint(session):
                recent_since = datetime.now(UTC) - timedelta(hours=2)
                recent_social = list(
                    (
                        await session.execute(
                            select(ActionRecord)
                            .where(
                                ActionRecord.timestamp >= recent_since,
                                ActionRecord.action_id.in_(("chat_with", "group_activity")),
                                ActionRecord.location.is_not(None),
                            )
                            .order_by(ActionRecord.timestamp.desc())
                            .limit(24)
                        )
                    ).scalars()
                )
            for act in recent_social:
                loc_key = str(act.location or "")
                if not loc_key or loc_key in scene_stories:
                    continue
                actor_name = name_map.get(act.character_id, "居民")
                verb = "小聚" if act.action_id == "group_activity" else "闲聊"
                detail = str(act.reason or act.result or "").strip().replace("\n", " ")[:18]
                scene_stories[loc_key] = f"{actor_name}{verb}：{detail}" if detail else f"{actor_name}刚在这里{verb}"
        except Exception as exc:
            logger.debug("town_map_recent_social_load_skipped", error=str(exc))

    # 批量从 Redis 叠加最新热缓存状态（单次 pipeline）
    redis_states: list[dict[Any, Any]] = []
    if redis is not None and rows:
        try:
            pipe = redis.pipeline(transaction=False)
            for char, _st in rows:
                pipe.hgetall(f"char:{char.id}:state")
            redis_states = list(await pipe.execute())
        except Exception:
            redis_states = [{} for _ in rows]
    else:
        redis_states = [{} for _ in rows]

    chars_by_scene: dict[str, list[dict[str, Any]]] = {}
    for (char, st), cached in zip(rows, redis_states, strict=True):
        loc = st.location or "home"
        stamina = st.stamina
        satiety = st.satiety
        mood = st.mood
        mood_valence = float(st.mood_valence) if getattr(st, "mood_valence", None) is not None else None
        mood_arousal = float(st.mood_arousal) if getattr(st, "mood_arousal", None) is not None else None
        cur_action = st.current_action

        if isinstance(cached, dict) and cached:
            cached_map = {
                (k.decode("utf-8") if isinstance(k, bytes | bytearray) else str(k)): v for k, v in cached.items()
            }
            if cached_map.get("location"):
                loc = str(decode_state_value("location", cached_map["location"])).strip().strip('"') or loc
            raw_stam = cached_map.get("stamina")
            if raw_stam is not None and raw_stam != "" and raw_stam != b"":
                try:
                    stamina = int(decode_state_value("stamina", raw_stam))
                except (TypeError, ValueError):
                    pass
            raw_sat = cached_map.get("satiety")
            if raw_sat is not None and raw_sat != "" and raw_sat != b"":
                try:
                    satiety = int(decode_state_value("satiety", raw_sat))
                except (TypeError, ValueError):
                    pass
            if cached_map.get("mood"):
                mood = str(decode_state_value("mood", cached_map["mood"])).strip().strip('"') or mood
            if cached_map.get("mood_valence") is not None:
                try:
                    mood_valence = float(decode_state_value("mood_valence", cached_map["mood_valence"]))
                except (TypeError, ValueError):
                    pass
            if cached_map.get("mood_arousal") is not None:
                try:
                    mood_arousal = float(decode_state_value("mood_arousal", cached_map["mood_arousal"]))
                except (TypeError, ValueError):
                    pass
            if cached_map.get("current_action"):
                decoded_act = decode_state_value("current_action", cached_map["current_action"])
                if isinstance(decoded_act, dict):
                    cur_action = decoded_act

        action_id = (
            str(cur_action.get("action_id")) if isinstance(cur_action, dict) and cur_action.get("action_id") else None
        )
        action_name = (
            str(cur_action.get("action_name") or cur_action.get("action_id"))
            if isinstance(cur_action, dict) and (cur_action.get("action_name") or cur_action.get("action_id"))
            else None
        )
        chars_by_scene.setdefault(loc, []).append(
            {
                "id": str(char.id),
                "name": char.name,
                "occupation": char.occupation,
                "location": loc,
                "mood": mood,
                "mood_valence": mood_valence,
                "mood_arousal": mood_arousal,
                "stamina": stamina,
                "satiety": satiety,
                "current_action_id": action_id,
                "current_action_name": action_name,
            }
        )

    scenes_out: list[dict[str, Any]] = []
    seen_edges: set[tuple[str, str]] = set()
    edges_out: list[dict[str, Any]] = []

    for scene in scene_loader.get_all_scenes().values():
        present = chars_by_scene.get(scene.id, [])
        crowdedness = min(len(present) / max(scene.capacity, 1), 1.0)
        scenes_out.append(
            {
                "id": scene.id,
                "name": scene.name,
                "description": scene.description,
                "type": scene.type.value,
                "open_hours": list(scene.open_hours),
                "capacity": scene.capacity,
                "activities": list(scene.activities),
                "workday_only": scene.workday_only,
                "is_open": scene_loader.is_scene_open(scene.id, cur_hour, is_workday),
                "crowdedness": round(crowdedness, 3),
                "characters": present,
                "recent_story": scene_stories.get(scene.id),
            }
        )
        for neighbor, minutes in scene_loader.get_neighbors(scene.id).items():
            lo, hi = (scene.id, neighbor) if scene.id <= neighbor else (neighbor, scene.id)
            if (lo, hi) not in seen_edges:
                seen_edges.add((lo, hi))
                edges_out.append({"source": lo, "target": hi, "minutes": int(minutes)})

    raw_tick_val = world_map.get("tick_id")
    parsed_tick_id = 0
    if raw_tick_val is not None:
        try:
            parsed_tick_id = int(str(raw_tick_val).strip().strip('"'))
        except (TypeError, ValueError):
            parsed_tick_id = 0
    clean_weather = str(world_map.get("weather") or "sunny").strip().strip('"') or "sunny"

    return {
        "scenes": scenes_out,
        "edges": edges_out,
        "world": {
            "tick_id": parsed_tick_id,
            "world_time": raw_wt,
            "weather": clean_weather,
            "temperature": temperature,
            "day_phase": day_phase,
        },
        "total_characters": len(rows),
    }


@router.get("/scenes/{scene_id}", response_model=SceneOut)
async def get_scene_detail(scene_id: str) -> dict[str, Any]:
    """获取单个场景详情（含实时拥挤度与在场角色）。"""
    scene_loader = get_scene_loader()
    if not scene_loader:
        raise HTTPException(status_code=503, detail="Scene loader not initialized")

    scene = scene_loader.get_scene(scene_id)
    if not scene:
        raise HTTPException(status_code=404, detail="Scene not found")

    crowdedness, present_chars = await asyncio.gather(
        scene_loader.get_crowdedness(scene_id),
        scene_loader.get_present_characters(scene_id),
    )

    return {
        "id": scene.id,
        "name": scene.name,
        "description": scene.description,
        "type": scene.type.value,
        "open_hours": list(scene.open_hours),
        "capacity": scene.capacity,
        "activities": list(scene.activities),
        "workday_only": scene.workday_only,
        "crowdedness": crowdedness,
        "characters_present": present_chars,
    }


@router.get("/replay", response_model=TownReplayOut)
async def get_town_replay(
    hours: int = 24,
    bucket_minutes: int = 15,
    max_frames: int = 96,
) -> dict[str, Any]:
    """2D 小镇时间轴回放接口：按时间桶降采样返回过去 N 小时的角色轨迹与天气事件帧。"""
    hours = min(max(hours, 1), 168)
    bucket_minutes = min(max(bucket_minutes, 5), 120)
    max_frames = min(max(max_frames, 1), 200)
    since = datetime.now(UTC) - timedelta(hours=hours)

    redis = get_redis()
    fallback_weather = "sunny"
    if redis is not None:
        try:
            raw_weather = await redis.hget("world:state", "weather")
            if raw_weather:
                decoded_w = (
                    raw_weather.decode("utf-8") if isinstance(raw_weather, bytes | bytearray) else str(raw_weather)
                )
                fallback_weather = decoded_w.strip().strip('"') or "sunny"
        except Exception as exc:
            logger.debug("town_replay_fallback_weather_failed", error=str(exc))

    async with db.session() as session:
        characters = list((await session.execute(select(Character).where(Character.is_active.is_(True)))).scalars())
        # 按时间倒序截断上限再反转回时间正序，确保长窗口（72h/168h）优先保留最新轨迹而不截断近期数据
        history_rows = list(
            (
                await session.execute(
                    select(CharacterStateHistory)
                    .where(CharacterStateHistory.recorded_at >= since)
                    .order_by(CharacterStateHistory.recorded_at.desc())
                    .limit(10_000)
                )
            ).scalars()
        )
        history_rows.reverse()
        world_events = list(
            (
                await session.execute(
                    select(WorldEvent)
                    .where(
                        WorldEvent.created_at >= since,
                        WorldEvent.event_type.in_(("weather", "event")),
                    )
                    .order_by(WorldEvent.created_at.desc())
                    .limit(1000)
                )
            ).scalars()
        )
        world_events.reverse()

    frames = build_replay_frames(
        characters=characters,
        history_rows=history_rows,
        world_events=world_events,
        bucket_minutes=bucket_minutes,
        max_frames=max_frames,
        fallback_weather=fallback_weather,
    )
    return {
        "frames": frames,
        "total_frames": len(frames),
        "hours": hours,
        "bucket_minutes": bucket_minutes,
    }
