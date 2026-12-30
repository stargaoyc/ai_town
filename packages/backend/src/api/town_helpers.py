"""小镇公共视图纯函数与微缓存助手：时间轴回放聚合、初见推荐打分与 Singleflight 快照缓存。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from src.core.clock import WORLD_TIMEZONE

TOWN_VIEW_CACHE_TTL_SECONDS = 1.5
_TOWN_VIEW_CACHE_MAX_ENTRIES = 32
_town_view_cache: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}
_town_view_inflight: dict[tuple[Any, ...], asyncio.Future[dict[str, Any]]] = {}


def invalidate_town_view_cache() -> None:
    """写路径（发布公告、寄送礼物、手动移动角色）提交后主动清空小镇公共视图微缓存。"""
    _town_view_cache.clear()


async def get_or_build_town_view(
    cache_key: tuple[Any, ...],
    builder: Callable[[], Awaitable[dict[str, Any]]],
    *,
    ttl_seconds: float = TOWN_VIEW_CACHE_TTL_SECONDS,
) -> dict[str, Any]:
    """公共小镇视图 1.5s Singleflight 微缓存，合并并发打开地图/速报时的重复 DB/Redis 扇出。"""
    if ttl_seconds <= 0:
        return await builder()

    now = time.monotonic()
    cached = _town_view_cache.get(cache_key)
    if cached is not None and cached[0] > now:
        return cached[1]

    inflight = _town_view_inflight.get(cache_key)
    if inflight is not None:
        return await asyncio.shield(inflight)

    loop = asyncio.get_running_loop()
    future: asyncio.Future[dict[str, Any]] = loop.create_future()
    _town_view_inflight[cache_key] = future
    try:
        result = await builder()
        if len(_town_view_cache) >= _TOWN_VIEW_CACHE_MAX_ENTRIES:
            expired = [k for k, (exp, _val) in _town_view_cache.items() if exp <= time.monotonic()]
            for k in expired:
                _town_view_cache.pop(k, None)
            if len(_town_view_cache) >= _TOWN_VIEW_CACHE_MAX_ENTRIES:
                _town_view_cache.clear()
        _town_view_cache[cache_key] = (time.monotonic() + ttl_seconds, result)
        if not future.done():
            future.set_result(result)
        return result
    except BaseException as exc:
        if not future.done():
            future.set_exception(exc)
            # 消费未等待者的 Future 异常，防止无并发等待协程时产生 "Future exception was never retrieved" 告警
            future.exception()
        raise
    finally:
        if _town_view_inflight.get(cache_key) is future:
            _town_view_inflight.pop(cache_key, None)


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
            weather_by_bucket[bdt] = str(payload["weather"]).strip().strip('"') or fallback_weather
        elif ev_type == "event" and isinstance(payload, list):
            for item in payload:
                if isinstance(item, dict) and item.get("name"):
                    events_by_bucket.setdefault(bdt, []).append(f"节日：{item['name']}")

    all_buckets = sorted(set(by_bucket) | set(weather_by_bucket) | set(events_by_bucket))
    if not all_buckets:
        return []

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


def select_recommended_characters(
    rows: Sequence[Any],
    *,
    chatted_ids: set[UUID],
    referred_by_map: dict[UUID, str],
    limit: int,
) -> list[tuple[Any, Any]]:
    """按「熟人引荐 + 尚未聊过优先 + 职业/性格互补 + 当前活跃场景」打分挑选推荐组合。"""
    scored: list[tuple[int, str, Any, Any]] = []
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

    picked: list[tuple[Any, Any]] = []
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

    picked_ids = {c.id for c, _s in picked}
    for _score, _ei, char, st in scored:
        if len(picked) >= limit:
            break
        if char.id not in picked_ids:
            picked.append((char, st))
            picked_ids.add(char.id)
    return picked
