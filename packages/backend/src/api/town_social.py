"""小镇社交介入、今日速报与初见推荐路由模块。

运行时依赖经 `src.api.town` 统一解析。
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from structlog import get_logger

from src.api.town_helpers import (
    get_or_build_town_view,
    invalidate_town_view_cache,
    select_recommended_characters,
)
from src.auth import get_current_user
from src.core.character.emotion import mood_to_vector, vector_to_mood
from src.core.clock import world_hour
from src.core.locks import SHORT_CRITICAL_SECTION_TTL, TICK_LOCK_PREFIX
from src.core.state_codec import encode_state_mapping
from src.core.world.evolutions.event_evolution import EVENTS_KEY
from src.core.world.evolutions.time_evolution import compute_day_phase
from src.db.models import (
    ActionRecord,
    Character,
    CharacterDiary,
    CharacterState,
    MemoryEpisode,
    WorldEvent,
)
from src.db.repositories import MemoryRepository, WorldEventRepository
from src.db.session import savepoint
from src.memory.admission import TrustLevel, admit_memory_text
from src.schemas.api_out import (
    GiftDropOut,
    RecommendedCharactersOut,
    TownBulletinCreatedOut,
    TownBulletinListOut,
    TownDigestOut,
)
from src.security.prompt_guard import PromptGuard
from src.security.rate_limit_dep import rate_limit
from src.tools.shop import DEFAULT_CATALOG

router = APIRouter()
logger = get_logger(__name__)

CurrentUser = Annotated[dict[str, Any], Depends(get_current_user)]
_BULLETIN_KEY = "town:bulletin"
_BULLETIN_MAX_ITEMS = 10
_BULLETIN_TTL_SECONDS = 7 * 86400
_CATALOG_BY_ID = {item.item_id: item for item in DEFAULT_CATALOG}
_prompt_guard = PromptGuard()


class TownBulletinRequest(BaseModel):
    """人类远方笔友向小镇广场公告板张贴的话题/消息。"""

    title: str = Field(..., min_length=1, max_length=60)
    content: str = Field(..., min_length=1, max_length=240)


class GiftDropRequest(BaseModel):
    """人类远方笔友向小镇指定角色邮寄的礼物与祝福卡片。"""

    character_id: str
    item_id: str = Field(..., min_length=1, max_length=50)
    note: str = Field(default="", max_length=160)


@router.get("/bulletin", response_model=TownBulletinListOut)
async def list_town_bulletin(limit: int = 10) -> dict[str, Any]:
    """获取小镇广场公告板近期条目。"""
    import src.api.town as town_mod

    limit = min(max(limit, 1), 20)
    redis = town_mod.get_redis()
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
    import src.api.town as town_mod

    combined = f"{body.title} {body.content}"
    is_safe, _pattern = _prompt_guard.check_injection(combined)
    if not is_safe:
        raise HTTPException(status_code=400, detail="公告包含不安全内容，已拦截")

    ok_t, clean_title, _ = admit_memory_text(body.title, trust_level=TrustLevel.USER_CLAIMED.value)
    ok_c, clean_content, _ = admit_memory_text(body.content, trust_level=TrustLevel.USER_CLAIMED.value)
    if not ok_t or not ok_c:
        raise HTTPException(status_code=400, detail="公告内容未通过安全准入校验")

    redis = town_mod.get_redis()
    if redis is None:
        raise HTTPException(status_code=503, detail="Redis not available")

    await town_mod.record_human_activity(redis)
    now_iso = datetime.now(UTC).isoformat()
    entry = {
        "id": uuid4().hex[:12],
        "author": str(user["user_id"]),
        "title": clean_title[:60],
        "content": clean_content[:240],
        "created_at": now_iso,
    }
    serialized_entry = json.dumps(entry, ensure_ascii=False)
    if hasattr(redis, "pipeline"):
        pipe = redis.pipeline(transaction=False)
        pipe.lpush(_BULLETIN_KEY, serialized_entry)
        pipe.ltrim(_BULLETIN_KEY, 0, _BULLETIN_MAX_ITEMS - 1)
        pipe.expire(_BULLETIN_KEY, _BULLETIN_TTL_SECONDS)
        await pipe.execute()
    else:
        await redis.lpush(_BULLETIN_KEY, serialized_entry)
        await redis.ltrim(_BULLETIN_KEY, 0, _BULLETIN_MAX_ITEMS - 1)
        await redis.expire(_BULLETIN_KEY, _BULLETIN_TTL_SECONDS)

    try:
        raw_tick = await redis.hget("world:state", "tick_id")
        tick_id = 0
        if raw_tick is not None:
            raw_tick_str = raw_tick.decode("utf-8") if isinstance(raw_tick, bytes | bytearray) else str(raw_tick)
            try:
                tick_id = int(raw_tick_str.strip().strip('"'))
            except (TypeError, ValueError):
                tick_id = 0
        async with town_mod.db.session() as session:
            await WorldEventRepository(session).add(
                WorldEvent(
                    tick_id=tick_id,
                    event_type="bulletin",
                    event_key=entry["id"],
                    payload=entry,
                )
            )
            active_chars = await town_mod.CharacterRepository(session).get_active_characters()
        if active_chars:
            from src.core.wakeup import trigger_broadcast_wakeup

            await trigger_broadcast_wakeup(redis, [c.id for c in active_chars])
    except Exception as exc:
        logger.warning("town_bulletin_side_effects_failed", error=str(exc))

    invalidate_town_view_cache()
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
    import src.api.town as town_mod

    try:
        cid = UUID(body.character_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid character_id UUID") from None

    item = _CATALOG_BY_ID.get(body.item_id)
    if item is None:
        raise HTTPException(status_code=400, detail=f"未知礼物商品 ID: {body.item_id}")

    note_clean = ""
    if body.note.strip():
        if not _prompt_guard.check_injection(body.note)[0]:
            raise HTTPException(status_code=400, detail="祝福卡片包含不安全内容，已拦截")
        ok_n, note_clean, _ = admit_memory_text(body.note, trust_level=TrustLevel.USER_CLAIMED.value)
        if not ok_n:
            raise HTTPException(status_code=400, detail="祝福卡片未通过安全准入校验")

    redis = town_mod.get_redis()
    await town_mod.record_human_activity(redis)

    lock_key = f"{TICK_LOCK_PREFIX}{cid}"
    lock_token: str | None = None
    if redis is not None:
        for _ in range(3):
            try:
                lock_token = await town_mod.try_acquire_lock(redis, lock_key, SHORT_CRITICAL_SECTION_TTL)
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
        async with town_mod.db.session() as session:
            char_repo = town_mod.CharacterRepository(session)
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

            state_version = getattr(state, "version", None)
            if state_version is not None:
                try:
                    updated = await char_repo.update_state(
                        cid,
                        expected_version=int(state_version),
                        inventory=new_inv,
                        mood=new_mood,
                        mood_valence=new_v,
                        mood_arousal=new_a,
                    )
                except TypeError:
                    updated = await char_repo.update_state(
                        cid,
                        inventory=new_inv,
                        mood=new_mood,
                        mood_valence=new_v,
                        mood_arousal=new_a,
                    )
                if updated is False:
                    raise HTTPException(status_code=409, detail="角色当前正忙，请稍后再试寄送礼物")
            else:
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
            llm = town_mod.get_llm()
            ep_svc = town_mod.EpisodeService(llm, MemoryRepository(session), prompts=town_mod.get_prompts())  # type: ignore[arg-type]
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

                async with savepoint(session):
                    await CharacterFactService(session).upsert_fact(
                        cid,
                        subject=sender_label,
                        predicate="近期礼物",
                        content=f"远方朋友 {sender_label} 寄来了{item.name}{note_suffix}",
                    )
            except Exception as fact_exc:
                logger.debug("gift_drop_fact_upsert_skipped", error=str(fact_exc))
            cache_payload = encode_state_mapping(
                {
                    "inventory": new_inv,
                    "mood": new_mood,
                    "mood_valence": new_v,
                    "mood_arousal": new_a,
                }
            )

        if redis is not None and cache_payload:
            try:
                if lock_token is not None:
                    written = await town_mod.fenced_state_write(
                        redis, lock_key, lock_token, f"char:{cid}:state", cache_payload
                    )
                    if not written:
                        await town_mod.request_character_repair(redis, cid)
                else:
                    await town_mod.request_character_repair(redis, cid)
            except Exception:
                await town_mod.request_character_repair(redis, cid)
            from src.core.wakeup import trigger_immediate_wakeup

            await trigger_immediate_wakeup(redis, cid)
    finally:
        if redis is not None and lock_token is not None:
            try:
                await town_mod.release_lock(redis, lock_key, lock_token)
            except Exception as exc:
                logger.debug("town_gift_lock_release_failed", character_id=str(cid), error=str(exc))

    invalidate_town_view_cache()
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
    import src.api.town as town_mod

    hours = min(max(hours, 1), 72)
    redis = town_mod.get_redis()
    scene_loader = town_mod.get_scene_loader()
    cache_key = ("town_digest", hours, id(redis), id(town_mod.db.session), id(scene_loader))
    return await get_or_build_town_view(
        cache_key,
        lambda: _build_town_digest_snapshot(town_mod, hours, redis, scene_loader),
    )


async def _build_town_digest_snapshot(
    town_mod: Any,
    hours: int,
    redis: Any,
    scene_loader: Any,
) -> dict[str, Any]:
    """组装今日小镇速报快照（供 Singleflight 微缓存调用）。"""
    since = datetime.now(UTC) - timedelta(hours=hours)

    world_time = ""
    weather = "sunny"
    day_phase: str | None = None
    active_events: list[dict[str, Any]] = []
    bulletins: list[dict[str, Any]] = []

    if redis is not None:
        world_raw: Any = None
        raw_events: Any = None
        raw_b: Any = None
        if hasattr(redis, "pipeline"):
            try:
                pipe = redis.pipeline(transaction=False)
                pipe.hgetall("world:state")
                pipe.hgetall(EVENTS_KEY)
                pipe.lrange(_BULLETIN_KEY, 0, 2)
                world_raw, raw_events, raw_b = await pipe.execute()
            except Exception:
                world_raw = raw_events = raw_b = None
        else:
            try:
                world_raw = await redis.hgetall("world:state")
            except Exception:
                world_raw = None
            try:
                raw_events = await redis.hgetall(EVENTS_KEY)
            except Exception:
                raw_events = None
            try:
                raw_b = await redis.lrange(_BULLETIN_KEY, 0, 2)
            except Exception:
                raw_b = None

        if world_raw:
            try:
                world_map: dict[str, Any] = {
                    (k.decode("utf-8") if isinstance(k, bytes | bytearray) else str(k)): (
                        v.decode("utf-8") if isinstance(v, bytes | bytearray) else v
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
                weather = str(world_map.get("weather") or "sunny").strip().strip('"') or "sunny"
                day_phase = str(world_map.get("day_phase") or "").strip().strip('"') or compute_day_phase(
                    world_hour(world_map, fallback=10)
                )
            except Exception as exc:
                logger.debug("town_digest_world_parse_failed", error=str(exc))

        if raw_events:
            try:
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
            except Exception as exc:
                logger.debug("town_digest_events_parse_failed", error=str(exc))

        if raw_b:
            try:
                for item in raw_b or []:
                    text_b = item.decode("utf-8") if isinstance(item, bytes | bytearray) else str(item)
                    parsed_b = json.loads(text_b)
                    if isinstance(parsed_b, dict) and parsed_b.get("title"):
                        bulletins.append(parsed_b)
            except Exception as exc:
                logger.debug("town_digest_bulletins_parse_failed", error=str(exc))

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

    async with town_mod.db.session() as session:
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
            gift_scene_obj = scene_loader.get_scene(ep.location) if (ep.location and scene_loader is not None) else None
            gift_scene_label = gift_scene_obj.name if gift_scene_obj is not None else ep.location
            highlights.append(
                {
                    "kind": "gift",
                    "title": f"{cname} 收到了远方礼物",
                    "summary": str(ep.content or "")[:90],
                    "character_id": str(ep.character_id),
                    "character_name": cname,
                    "scene": gift_scene_label,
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
    import src.api.town as town_mod
    from src.db.models import Conversation, Relation

    limit = min(max(limit, 1), 8)
    user_id = str(user["user_id"])
    scene_loader = town_mod.get_scene_loader()

    referred_by_map: dict[UUID, str] = {}
    async with town_mod.db.session() as session:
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
            except Exception as exc:
                logger.debug("town_recommended_referrals_load_failed", error=str(exc))

    picked = select_recommended_characters(
        rows,
        chatted_ids=chatted_ids,
        referred_by_map=referred_by_map,
        limit=limit,
    )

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
