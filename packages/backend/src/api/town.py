"""小镇场景与实时 2D 地图 API 路由。"""

import asyncio
import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from src.auth import get_current_user
from src.core.character.emotion import mood_to_vector, vector_to_mood
from src.core.clock import WORLD_TIMEZONE, parse_world_time, world_hour
from src.core.idle_monitor import record_human_activity
from src.core.locks import (
    SHORT_CRITICAL_SECTION_TTL,
    TICK_LOCK_PREFIX,
    fenced_state_write,
    release_lock,
    try_acquire_lock,
)
from src.core.reconcile import request_character_repair
from src.core.state_codec import decode_state_value, encode_state_mapping
from src.core.world.evolutions.event_evolution import EVENTS_KEY
from src.core.world.evolutions.time_evolution import compute_day_phase
from src.db.models import (
    ActionRecord,
    Character,
    CharacterDiary,
    CharacterState,
    CharacterStateHistory,
    MemoryEpisode,
    WorldEvent,
)
from src.db.repositories import CharacterRepository, MemoryRepository, WorldEventRepository
from src.db.session import db as db
from src.memory.admission import TrustLevel, admit_memory_text
from src.memory.episode_service import EpisodeService
from src.runtime import get_llm, get_prompts, get_redis, get_scene_loader
from src.schemas.api_out import (
    GiftDropOut,
    RecommendedCharactersOut,
    SceneOut,
    ScenesListOut,
    TownBulletinCreatedOut,
    TownBulletinListOut,
    TownDigestOut,
    TownMapOut,
    TownReplayOut,
)
from src.security.prompt_guard import PromptGuard
from src.security.rate_limit_dep import rate_limit
from src.tools.shop import DEFAULT_CATALOG

router = APIRouter(prefix="/api/v1/town", tags=["town"])

CurrentUser = Annotated[dict[str, Any], Depends(get_current_user)]
_BULLETIN_KEY = "town:bulletin"
_BULLETIN_MAX_ITEMS = 10
_BULLETIN_TTL_SECONDS = 7 * 86400
_CATALOG_BY_ID = {item.item_id: item for item in DEFAULT_CATALOG}


class TownBulletinRequest(BaseModel):
    """人类远方笔友向小镇广场公告板张贴的话题/消息。"""

    title: str = Field(..., min_length=1, max_length=60)
    content: str = Field(..., min_length=1, max_length=240)


class GiftDropRequest(BaseModel):
    """人类远方笔友向小镇指定角色邮寄的礼物与祝福卡片。"""

    character_id: str
    item_id: str = Field(..., min_length=1, max_length=50)
    note: str = Field(default="", max_length=160)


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
    await record_human_activity(redis)
    world_raw = await redis.hgetall("world:state") if redis is not None else {}
    world_map: dict[str, Any] = {
        (k.decode("utf-8") if isinstance(k, bytes) else str(k)): (v.decode("utf-8") if isinstance(v, bytes) else v)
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
        except Exception:
            pass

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
            if cached.get("mood_valence") is not None:
                try:
                    mood_valence = float(decode_state_value("mood_valence", cached["mood_valence"]))
                except (TypeError, ValueError):
                    pass
            if cached.get("mood_arousal") is not None:
                try:
                    mood_arousal = float(decode_state_value("mood_arousal", cached["mood_arousal"]))
                except (TypeError, ValueError):
                    pass
            if cached.get("current_action"):
                decoded_act = decode_state_value("current_action", cached["current_action"])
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


def build_replay_frames(
    *,
    characters: Sequence[Any],
    history_rows: Sequence[Any],
    world_events: Sequence[Any],
    bucket_minutes: int = 15,
    max_frames: int = 96,
    fallback_weather: str = "sunny",
) -> list[dict[str, Any]]:
    """将角色状态历史按时间桶聚合为连续回放帧（前向填充缺失桶位，确保角色轨迹连贯）。"""
    char_meta: dict[str, tuple[str, str | None]] = {
        str(c.id): (str(c.name), getattr(c, "occupation", None)) for c in characters
    }
    bucket_seconds = max(60, bucket_minutes * 60)

    def _bucket_dt(dt: datetime) -> datetime:
        aware = dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
        ts = int(aware.timestamp())
        floored = ts - (ts % bucket_seconds)
        return datetime.fromtimestamp(floored, tz=WORLD_TIMEZONE)

    # 按时间桶归档每个角色在桶内的最新快照
    by_bucket: dict[datetime, dict[str, dict[str, Any]]] = {}
    for row in history_rows:
        cid = str(row.character_id)
        if cid not in char_meta:
            continue
        ts = getattr(row, "recorded_at", None)
        if ts is None:
            continue
        bdt = _bucket_dt(ts)
        name, occupation = char_meta[cid]
        by_bucket.setdefault(bdt, {})[cid] = {
            "id": cid,
            "name": name,
            "occupation": occupation,
            "location": str(row.location or "home"),
            "mood": row.mood,
            "stamina": int(row.stamina),
            "satiety": int(row.satiety),
            "action_id": row.action_id,
        }

    # 按时间桶聚合天气变化与节日/场景显著事件
    weather_by_bucket: dict[datetime, str] = {}
    events_by_bucket: dict[datetime, list[str]] = {}
    for ev in world_events:
        ev_ts = getattr(ev, "created_at", None)
        if ev_ts is None:
            continue
        bdt = _bucket_dt(ev_ts)
        ev_type = str(getattr(ev, "event_type", "") or "")
        payload = getattr(ev, "payload", None)
        if ev_type == "weather" and isinstance(payload, dict) and payload.get("weather"):
            weather_by_bucket[bdt] = str(payload["weather"])
        elif ev_type == "event" and isinstance(payload, list):
            for item in payload:
                if isinstance(item, dict) and item.get("name"):
                    events_by_bucket.setdefault(bdt, []).append(f"节日：{item['name']}")

    all_buckets = sorted(set(by_bucket) | set(weather_by_bucket) | set(events_by_bucket))
    if not all_buckets:
        return []

    # 先沿全量时间桶前向填充角色位置与天气，最后再截断 max_frames，
    # 避免早先入睡/静置的角色因未在末尾桶位产出新快照而从回放画布消失
    carried_chars: dict[str, dict[str, Any]] = {}
    current_weather = fallback_weather
    frames: list[dict[str, Any]] = []
    for bdt in all_buckets:
        if bdt in weather_by_bucket:
            current_weather = weather_by_bucket[bdt]
        if bdt in by_bucket:
            carried_chars.update(by_bucket[bdt])
        if not carried_chars:
            continue
        frames.append(
            {
                "timestamp": bdt.isoformat(),
                "label": bdt.strftime("%m-%d %H:%M"),
                "weather": current_weather,
                "events": list(dict.fromkeys(events_by_bucket.get(bdt, [])))[:4],
                "characters": sorted(carried_chars.values(), key=lambda c: c["name"]),
            }
        )
    return frames[-max_frames:] if len(frames) > max_frames else frames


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
                fallback_weather = raw_weather.decode("utf-8") if isinstance(raw_weather, bytes) else str(raw_weather)
        except Exception:
            pass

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


# ===== 人类“远方笔友”因果介入原语（广场公告板 + 远方邮寄礼物）=====


@router.get("/bulletin", response_model=TownBulletinListOut)
async def list_town_bulletin(limit: int = 10) -> dict[str, Any]:
    """获取小镇广场公告板近期条目。"""
    limit = min(max(limit, 1), 20)
    redis = get_redis()
    if redis is None:
        return {"data": [], "total": 0}
    raw_items = await redis.lrange(_BULLETIN_KEY, 0, limit - 1)
    entries: list[dict[str, Any]] = []
    for raw in raw_items or []:
        try:
            text = raw.decode("utf-8") if isinstance(raw, bytes | bytearray) else str(raw)
            parsed = json.loads(text)
            if isinstance(parsed, dict) and parsed.get("id") and parsed.get("title"):
                entries.append(parsed)
        except Exception:
            continue
    return {"data": entries, "total": len(entries)}


@router.post(
    "/bulletin",
    response_model=TownBulletinCreatedOut,
    dependencies=[Depends(rate_limit("town_bulletin", 10, 60))],
)
async def post_town_bulletin(
    body: Annotated[TownBulletinRequest, Body(...)],
    user: CurrentUser,
) -> dict[str, Any]:
    """向小镇中央广场公告板张贴一条话题/公告，居民在后续决策与对话中会自然看到并讨论。"""
    guard = PromptGuard()
    combined = f"{body.title} {body.content}"
    is_safe, _pattern = guard.check_injection(combined)
    if not is_safe:
        raise HTTPException(status_code=400, detail="公告包含不安全内容，已拦截")

    ok_t, clean_title, _ = admit_memory_text(body.title, trust_level=TrustLevel.USER_CLAIMED.value)
    ok_c, clean_content, _ = admit_memory_text(body.content, trust_level=TrustLevel.USER_CLAIMED.value)
    if not ok_t or not ok_c:
        raise HTTPException(status_code=400, detail="公告内容未通过安全准入校验")

    redis = get_redis()
    if redis is None:
        raise HTTPException(status_code=503, detail="Redis not available")

    await record_human_activity(redis)
    now_iso = datetime.now(UTC).isoformat()
    entry = {
        "id": uuid4().hex[:12],
        "author": str(user["user_id"]),
        "title": clean_title[:60],
        "content": clean_content[:240],
        "created_at": now_iso,
    }
    await redis.lpush(_BULLETIN_KEY, json.dumps(entry, ensure_ascii=False))
    await redis.ltrim(_BULLETIN_KEY, 0, _BULLETIN_MAX_ITEMS - 1)
    await redis.expire(_BULLETIN_KEY, _BULLETIN_TTL_SECONDS)

    # 同步沉淀一条 WorldEvent，供历史时间轴与世界事件面板回溯
    try:
        raw_tick = await redis.hget("world:state", "tick_id")
        tick_id = int(raw_tick) if raw_tick else 0
        async with db.session() as session:
            await WorldEventRepository(session).add(
                WorldEvent(
                    tick_id=tick_id,
                    event_type="bulletin",
                    event_key=entry["id"],
                    payload=entry,
                )
            )
            active_chars = await CharacterRepository(session).get_active_characters()
        if active_chars:
            from src.core.wakeup import trigger_broadcast_wakeup

            await trigger_broadcast_wakeup(redis, [c.id for c in active_chars])
    except Exception:
        pass

    return {"data": entry}


@router.post(
    "/gift-drop",
    response_model=GiftDropOut,
    dependencies=[Depends(rate_limit("town_gift_drop", 10, 60))],
)
async def drop_gift_to_character(
    body: Annotated[GiftDropRequest, Body(...)],
    user: CurrentUser,
) -> dict[str, Any]:
    """向小镇指定角色邮寄一份远方礼物与寄语卡片，真实写入其背包、情绪向量与情景记忆。"""
    try:
        cid = UUID(body.character_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid character_id UUID") from None

    item = _CATALOG_BY_ID.get(body.item_id)
    if item is None:
        raise HTTPException(status_code=400, detail=f"未知礼物商品 ID: {body.item_id}")

    note_clean = ""
    if body.note.strip():
        guard = PromptGuard()
        if not guard.check_injection(body.note)[0]:
            raise HTTPException(status_code=400, detail="祝福卡片包含不安全内容，已拦截")
        ok_n, note_clean, _ = admit_memory_text(body.note, trust_level=TrustLevel.USER_CLAIMED.value)
        if not ok_n:
            raise HTTPException(status_code=400, detail="祝福卡片未通过安全准入校验")

    redis = get_redis()
    await record_human_activity(redis)

    # 尝试获取短时角色 Tick 锁，防止与并发 CharacterTick 竞态；若当前正被 Tick 占用，仍先安全提交 PG 并入优先对账队列
    lock_key = f"{TICK_LOCK_PREFIX}{cid}"
    lock_token: str | None = None
    if redis is not None:
        for _ in range(3):
            try:
                lock_token = await try_acquire_lock(redis, lock_key, SHORT_CRITICAL_SECTION_TTL)
            except Exception:
                lock_token = None
                break
            if lock_token is not None:
                break
            await asyncio.sleep(0.1)

    memory_recorded = False
    char_name = ""
    new_mood = "calm"
    cache_payload: dict[str, str] = {}
    try:
        async with db.session() as session:
            char_repo = CharacterRepository(session)
            pair = await char_repo.get_character_with_state(cid)
            if pair is None:
                raise HTTPException(status_code=404, detail="Character not found")
            char, state = pair
            if not char.is_active:
                raise HTTPException(status_code=400, detail="Character is not active")
            char_name = char.name

            new_inv = dict(state.inventory or {})
            new_inv[item.item_id] = int(new_inv.get(item.item_id, 0) or 0) + 1

            base_v = (
                float(state.mood_valence)
                if getattr(state, "mood_valence", None) is not None
                else mood_to_vector(state.mood)[0]
            )
            base_a = (
                float(state.mood_arousal)
                if getattr(state, "mood_arousal", None) is not None
                else mood_to_vector(state.mood)[1]
            )
            new_v = round(min(1.0, base_v + 0.18), 3)
            new_a = round(min(1.0, base_a + 0.12), 3)
            new_mood = vector_to_mood(new_v, new_a)

            await char_repo.update_state(
                cid,
                inventory=new_inv,
                mood=new_mood,
                mood_valence=new_v,
                mood_arousal=new_a,
            )

            sender_label = str(user["user_id"])
            note_suffix = f"，卡片上写着「{note_clean}」" if note_clean else ""
            mem_content = f"收到了远方朋友 {sender_label} 寄来的{item.name}{note_suffix}，心里觉得很温暖。"
            llm = get_llm()
            ep_svc = EpisodeService(llm, MemoryRepository(session), prompts=get_prompts())  # type: ignore[arg-type]
            ep = await ep_svc.create_episode(
                cid,
                mem_content,
                action_id="receive_user_gift",
                location=state.location,
                importance=7,
                character_name=char.name,
                reason="收到远方朋友的礼物",
                mood=new_mood,
                source_type="action",
                trust_level=TrustLevel.AGENT_OBSERVED.value,
                skip_llm_scoring=True,
            )
            memory_recorded = ep is not None
            try:
                from src.memory.fact_ledger_service import CharacterFactService

                await CharacterFactService(session).upsert_fact(
                    cid,
                    subject=sender_label,
                    predicate="近期礼物",
                    content=f"远方朋友 {sender_label} 寄来了{item.name}{note_suffix}",
                )
            except Exception:
                pass
            cache_payload = encode_state_mapping(
                {
                    "inventory": new_inv,
                    "mood": new_mood,
                    "mood_valence": new_v,
                    "mood_arousal": new_a,
                }
            )

        # PG 事务提交成功后再刷新 Redis 热缓存，并立即唤醒角色响应远方礼物
        if redis is not None and cache_payload:
            try:
                if lock_token is not None:
                    written = await fenced_state_write(redis, lock_key, lock_token, f"char:{cid}:state", cache_payload)
                    if not written:
                        await request_character_repair(redis, cid)
                else:
                    await request_character_repair(redis, cid)
            except Exception:
                await request_character_repair(redis, cid)
            from src.core.wakeup import trigger_immediate_wakeup

            await trigger_immediate_wakeup(redis, cid)
    finally:
        if redis is not None and lock_token is not None:
            try:
                await release_lock(redis, lock_key, lock_token)
            except Exception:
                pass

    return {
        "success": True,
        "character_id": str(cid),
        "character_name": char_name,
        "item_id": item.item_id,
        "item_name": item.name,
        "new_mood": new_mood,
        "memory_recorded": memory_recorded,
    }


@router.get("/digest", response_model=TownDigestOut)
async def get_town_digest(hours: int = 24) -> dict[str, Any]:
    """今日小镇速报（「你离开期间」摘要：天气与活跃事件 + 居民互动 + 礼物 + 日记精选）。"""
    hours = min(max(hours, 1), 72)
    since = datetime.now(UTC) - timedelta(hours=hours)
    redis = get_redis()
    scene_loader = get_scene_loader()

    world_time = ""
    weather = "sunny"
    day_phase: str | None = None
    active_events: list[dict[str, Any]] = []
    bulletins: list[dict[str, Any]] = []

    if redis is not None:
        try:
            world_raw = await redis.hgetall("world:state")
            world_map: dict[str, Any] = {
                (k.decode("utf-8") if isinstance(k, bytes) else str(k)): (
                    v.decode("utf-8") if isinstance(v, bytes) else v
                )
                for k, v in (world_raw or {}).items()
            }
            raw_wt = str(world_map.get("world_time") or "")
            if raw_wt.startswith('"'):
                try:
                    decoded = json.loads(raw_wt)
                    if isinstance(decoded, str):
                        raw_wt = decoded
                except (json.JSONDecodeError, TypeError):
                    pass
            world_time = raw_wt
            weather = str(world_map.get("weather") or "sunny")
            day_phase = str(world_map.get("day_phase") or "").strip('"') or compute_day_phase(
                world_hour(world_map, fallback=10)
            )
        except Exception:
            pass

        try:
            raw_events = await redis.hgetall(EVENTS_KEY)
            for raw_ev in (raw_events or {}).values():
                text_ev = raw_ev.decode("utf-8") if isinstance(raw_ev, bytes | bytearray) else str(raw_ev)
                parsed_ev = json.loads(text_ev)
                if isinstance(parsed_ev, dict) and parsed_ev.get("name"):
                    active_events.append(
                        {
                            "id": str(parsed_ev.get("id") or parsed_ev["name"]),
                            "name": str(parsed_ev["name"]),
                            "description": str(parsed_ev.get("description") or "")[:140],
                            "scene": str(parsed_ev["scene"]) if parsed_ev.get("scene") else None,
                            "source": str(parsed_ev.get("source") or "festival"),
                        }
                    )
        except Exception:
            pass

        try:
            raw_b = await redis.lrange(_BULLETIN_KEY, 0, 2)
            for item in raw_b or []:
                text_b = item.decode("utf-8") if isinstance(item, bytes | bytearray) else str(item)
                parsed_b = json.loads(text_b)
                if isinstance(parsed_b, dict) and parsed_b.get("title"):
                    bulletins.append(parsed_b)
        except Exception:
            pass

    highlights: list[dict[str, Any]] = []
    recent_interactions_count = 0

    for ev in active_events[:2]:
        scene_id = ev.get("scene")
        scene_obj = scene_loader.get_scene(scene_id) if (scene_id and scene_loader is not None) else None
        scene_name = scene_obj.name if scene_obj is not None else scene_id
        highlights.append(
            {
                "kind": "event",
                "title": f"小镇进行中：{ev['name']}",
                "summary": ev["description"] or f"正在{scene_name or '小镇'}热闹展开。",
                "character_id": None,
                "character_name": None,
                "scene": scene_name,
                "timestamp": None,
            }
        )

    for b in bulletins[:1]:
        highlights.append(
            {
                "kind": "bulletin",
                "title": f"广场公告：{str(b.get('title') or '')[:40]}",
                "summary": str(b.get("content") or "")[:100],
                "character_id": None,
                "character_name": str(b.get("author") or "远方笔友"),
                "scene": "中央广场",
                "timestamp": str(b.get("created_at") or "") or None,
            }
        )

    async with db.session() as session:
        char_rows = (await session.execute(select(Character.id, Character.name))).all()
        name_by_id: dict[UUID, str] = {row[0]: str(row[1]) for row in char_rows}

        social_actions = list(
            (
                await session.execute(
                    select(ActionRecord)
                    .where(
                        ActionRecord.timestamp >= since,
                        ActionRecord.action_id.in_(("chat_with", "group_activity")),
                    )
                    .order_by(ActionRecord.timestamp.desc())
                    .limit(6)
                )
            ).scalars()
        )
        recent_interactions_count = len(social_actions)
        for act in social_actions[:2]:
            cname = name_by_id.get(act.character_id, "小镇居民")
            scene_obj = scene_loader.get_scene(act.location) if (act.location and scene_loader is not None) else None
            scene_label = scene_obj.name if scene_obj is not None else (act.location or "小镇")
            snippet = str(act.result or act.reason or f"在{scene_label}度过了愉快时光").strip().replace("\n", " ")[:90]
            action_verb = "参加群体活动" if act.action_id == "group_activity" else "与邻里闲聊"
            highlights.append(
                {
                    "kind": "interaction",
                    "title": f"{cname} 在{scene_label}{action_verb}",
                    "summary": snippet,
                    "character_id": str(act.character_id),
                    "character_name": cname,
                    "scene": scene_label,
                    "timestamp": act.timestamp.isoformat() if act.timestamp else None,
                }
            )

        gift_eps = list(
            (
                await session.execute(
                    select(MemoryEpisode)
                    .where(
                        MemoryEpisode.timestamp >= since,
                        MemoryEpisode.action_id == "receive_user_gift",
                    )
                    .order_by(MemoryEpisode.timestamp.desc())
                    .limit(2)
                )
            ).scalars()
        )
        for ep in gift_eps:
            cname = name_by_id.get(ep.character_id, "小镇居民")
            highlights.append(
                {
                    "kind": "gift",
                    "title": f"{cname} 收到了远方礼物",
                    "summary": str(ep.content or "")[:90],
                    "character_id": str(ep.character_id),
                    "character_name": cname,
                    "scene": ep.location,
                    "timestamp": ep.timestamp.isoformat() if ep.timestamp else None,
                }
            )

        recent_diaries = list(
            (
                await session.execute(
                    select(CharacterDiary)
                    .where(
                        CharacterDiary.period == "day",
                        CharacterDiary.generated_at >= since,
                    )
                    .order_by(CharacterDiary.generated_at.desc())
                    .limit(2)
                )
            ).scalars()
        )
        for d in recent_diaries:
            cname = name_by_id.get(d.character_id, "小镇居民")
            highlights.append(
                {
                    "kind": "diary",
                    "title": f"{cname} 的日记：{str(d.title or '小镇随笔')[:30]}",
                    "summary": str(d.content or "").strip().replace("\n", " ")[:90],
                    "character_id": str(d.character_id),
                    "character_name": cname,
                    "scene": None,
                    "timestamp": d.generated_at.isoformat() if d.generated_at else None,
                }
            )

    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "hours": hours,
        "world_time": world_time,
        "weather": weather,
        "day_phase": day_phase,
        "active_events": active_events,
        "highlights": highlights[:6],
        "bulletins_count": len(bulletins),
        "recent_interactions_count": recent_interactions_count,
    }


@router.get("/recommended-characters", response_model=RecommendedCharactersOut)
async def get_recommended_characters(
    user: CurrentUser,
    limit: int = 4,
) -> dict[str, Any]:
    """首页「今日初见推荐」：按熟人引荐 + 未结识优先 + 性格/职业互补，精选 3-4 位居民降低 24 人冷启动门槛。"""
    from src.db.models import Conversation, Relation

    limit = min(max(limit, 1), 8)
    user_id = str(user["user_id"])
    scene_loader = get_scene_loader()

    referred_by_map: dict[UUID, str] = {}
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
        chatted_rows = (
            await session.execute(select(Conversation.character_id).where(Conversation.user_id == user_id))
        ).all()
        chatted_ids = {row[0] for row in chatted_rows}
        # 熟人引荐：从用户已聊过的角色关系网中找出高好感（>=45）且尚未结识的好友
        if chatted_ids:
            try:
                name_by_id = {c.id: c.name for c, _s in rows}
                rel_rows = (
                    await session.execute(
                        select(Relation.character_id, Relation.target_id, Relation.strength)
                        .where(
                            Relation.character_id.in_(chatted_ids),
                            Relation.strength >= 45,
                        )
                        .order_by(Relation.strength.desc())
                        .limit(30)
                    )
                ).all()
                for src_id, tgt_id, _strength in rel_rows:
                    if tgt_id not in chatted_ids and tgt_id not in referred_by_map:
                        ref_name = name_by_id.get(src_id)
                        if ref_name:
                            referred_by_map[tgt_id] = ref_name
            except Exception:
                pass

    # 按「熟人引荐 + 尚未聊过优先 + 职业/外向内向均衡 + 当前活跃场景」打分挑选互补组合
    scored: list[tuple[int, str, Character, CharacterState]] = []
    for char, st in rows:
        traits = char.traits if isinstance(char.traits, dict) else {}
        mbti = str(traits.get("mbti") or "")
        score = 0
        if char.id not in chatted_ids:
            score += 40
        if char.id in referred_by_map:
            score += 25
        if st.location and st.location != "home":
            score += 15
        if st.mood in ("happy", "excited", "calm"):
            score += 10
        scored.append((score, mbti[:1] or "X", char, st))
    scored.sort(key=lambda t: (-t[0], t[2].name))

    picked: list[tuple[Character, CharacterState]] = []
    used_occupations: set[str] = set()
    used_mbti_e_i: dict[str, int] = {"E": 0, "I": 0}
    for _score, ei, char, st in scored:
        if len(picked) >= limit:
            break
        occ = str(char.occupation or "")
        if occ and occ in used_occupations and len(scored) > limit:
            continue
        if ei in ("E", "I") and used_mbti_e_i[ei] >= max(2, (limit + 1) // 2) and len(scored) > limit:
            continue
        picked.append((char, st))
        if occ:
            used_occupations.add(occ)
        if ei in ("E", "I"):
            used_mbti_e_i[ei] += 1

    # 数量不足时回填
    picked_ids = {c.id for c, _s in picked}
    for _score, _ei, char, st in scored:
        if len(picked) >= limit:
            break
        if char.id not in picked_ids:
            picked.append((char, st))
            picked_ids.add(char.id)

    items: list[dict[str, Any]] = []
    for char, st in picked:
        traits = char.traits if isinstance(char.traits, dict) else {}
        raw_p = traits.get("personality", [])
        personality = [str(p) for p in raw_p[:3]] if isinstance(raw_p, list) else []
        theme_color = str(traits.get("favorite_color") or "sakura_pink")
        loc_id = str(st.location or "plaza")
        scene_obj = scene_loader.get_scene(loc_id) if scene_loader is not None else None
        loc_name = scene_obj.name if scene_obj is not None else loc_id
        has_chatted = char.id in chatted_ids
        referrer = referred_by_map.get(char.id)
        if referrer and not has_chatted:
            reason = f"你的熟人「{referrer}」引荐 · 此刻正在{loc_name}"
        elif not has_chatted and loc_id != "home":
            reason = f"此刻正在{loc_name}，适合开启第一段对话"
        elif not has_chatted:
            reason = f"{' · '.join(personality[:2]) or '性格独特'}，还没和 TA 打过招呼"
        else:
            reason = f"老朋友了，此刻在{loc_name}等你来聊"
        items.append(
            {
                "id": str(char.id),
                "name": char.name,
                "age": char.age,
                "occupation": char.occupation,
                "location": loc_id,
                "location_name": loc_name,
                "mood": str(st.mood or "calm"),
                "personality": personality,
                "theme_color": theme_color,
                "avatar_url": char.avatar_url,
                "reason": reason,
                "referred_by": referrer,
                "has_chatted": has_chatted,
            }
        )
    return {"data": items, "total": len(items)}
