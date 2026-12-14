"""小镇场景与实时 2D 地图 API 路由。"""

import asyncio
import json
from typing import Any

from fastapi import APIRouter, HTTPException
from sqlalchemy import select

from src.core.clock import parse_world_time, world_hour
from src.core.state_codec import decode_state_value
from src.core.world.evolutions.time_evolution import compute_day_phase
from src.db.models import Character, CharacterState
from src.db.session import db
from src.runtime import get_redis, get_scene_loader
from src.schemas.api_out import SceneOut, ScenesListOut, TownMapOut

router = APIRouter(prefix="/api/v1/town", tags=["town"])


@router.get("/scenes", response_model=ScenesListOut)
async def list_scenes() -> dict[str, Any]:
    """获取所有场景及其当前拥挤度与在场角色列表。"""
    scene_loader = get_scene_loader()
    if not scene_loader:
        raise HTTPException(status_code=503, detail="Scene loader not initialized")

    scenes = list(scene_loader.get_all_scenes().values())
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
    world_raw = await redis.hgetall("world:state") if redis is not None else {}
    world_map: dict[str, Any] = {
        (k.decode("utf-8") if isinstance(k, bytes) else str(k)): (
            v.decode("utf-8") if isinstance(v, bytes) else v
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
    if temp_raw is not None and str(temp_raw).strip() != "":
        try:
            temperature = int(float(str(temp_raw)))
        except (TypeError, ValueError):
            temperature = None

    # 单次 JOIN 加载全部活跃角色与状态，避免按场景 N+1 查询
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
        cur_action = st.current_action

        if isinstance(cached, dict) and cached:
            if cached.get("location"):
                loc = str(decode_state_value("location", cached["location"]))
            if cached.get("stamina"):
                try:
                    stamina = int(decode_state_value("stamina", cached["stamina"]))
                except (TypeError, ValueError):
                    pass
            if cached.get("satiety"):
                try:
                    satiety = int(decode_state_value("satiety", cached["satiety"]))
                except (TypeError, ValueError):
                    pass
            if cached.get("mood"):
                mood = str(decode_state_value("mood", cached["mood"]))
            if cached.get("current_action"):
                decoded_act = decode_state_value("current_action", cached["current_action"])
                if isinstance(decoded_act, dict):
                    cur_action = decoded_act

        action_id = str(cur_action.get("action_id")) if isinstance(cur_action, dict) and cur_action.get("action_id") else None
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
            }
        )
        for neighbor, minutes in scene_loader.get_neighbors(scene.id).items():
            lo, hi = (scene.id, neighbor) if scene.id <= neighbor else (neighbor, scene.id)
            if (lo, hi) not in seen_edges:
                seen_edges.add((lo, hi))
                edges_out.append({"source": lo, "target": hi, "minutes": int(minutes)})

    return {
        "scenes": scenes_out,
        "edges": edges_out,
        "world": {
            "tick_id": int(world_map.get("tick_id") or 0),
            "world_time": raw_wt,
            "weather": str(world_map.get("weather") or "sunny"),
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
