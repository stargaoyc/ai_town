"""角色感知上下文格式化与场景引力计算助手。

承载活跃事件解析与限量库存预取、世界动态/广场公告行组装以及确定性场景引力提示生成，
供 `PerceptionMixin` 在重感知阶段调用。
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any
from uuid import UUID

from structlog import get_logger

from src.config import settings

logger = get_logger(__name__)


def format_limited_stock_hint(limited_item: dict[str, Any], remaining: int | None) -> str:
    """将 Story Director 限量活动商品的实时剩余库存格式化为决策提示语。"""
    item_name = str(limited_item.get("name") or limited_item.get("item_id") or "限定商品")
    item_id = str(limited_item.get("item_id") or "")
    price = max(1, int(limited_item.get("base_price", 50)))
    daily_stock = max(1, int(limited_item.get("daily_stock", 3)))
    left = max(0, remaining) if remaining is not None else daily_stock
    if left <= 0:
        return f"【限量商品「{item_name}」今日已售罄，可和朋友聊聊扑空的遗憾】"
    id_part = f"item_id={item_id}, " if item_id else ""
    if left == 1:
        return (
            f"【限量商品「{item_name}」({id_part}{price}金币) "
            "仅剩最后 1 份！若在场且感兴趣可尽快用 shop.buy_item 抢购】"
        )
    return f"【限量商品「{item_name}」({id_part}{price}金币) 今日限量剩余 {left} 份，先到先得】"


async def parse_active_events_and_stocks(
    redis: Any,
    raw_active_ev: dict[Any, Any],
) -> tuple[list[tuple[str, dict[str, Any]]], dict[str, int]]:
    """解析 Redis 活跃事件哈希并批量预取限量活动剩余库存。"""
    parsed_active_events: list[tuple[str, dict[str, Any]]] = []
    limited_stocks: dict[str, int] = {}
    if not raw_active_ev:
        return parsed_active_events, limited_stocks

    for raw_ek, raw_ev in raw_active_ev.items():
        try:
            ek = raw_ek.decode("utf-8") if isinstance(raw_ek, bytes | bytearray) else str(raw_ek)
            ev_text = raw_ev.decode("utf-8") if isinstance(raw_ev, bytes | bytearray) else str(raw_ev)
            ev_obj = json.loads(ev_text)
            if isinstance(ev_obj, dict) and ev_obj.get("name"):
                eid = str(ev_obj.get("id") or ek)
                parsed_active_events.append((eid, ev_obj))
        except Exception:
            continue

    limited_eids = [eid for eid, ev_obj in parsed_active_events if isinstance(ev_obj.get("limited_item"), dict)]
    if limited_eids and hasattr(redis, "get"):
        try:
            from src.core.world.story_director import get_story_event_stock, story_stock_key

            if hasattr(redis, "pipeline"):
                spipe = redis.pipeline(transaction=False)
                for eid in limited_eids:
                    spipe.get(story_stock_key(eid))
                stock_raws = await spipe.execute()
                for eid, raw_val in zip(limited_eids, stock_raws, strict=True):
                    if raw_val is not None:
                        text_val = raw_val.decode("utf-8") if isinstance(raw_val, bytes | bytearray) else str(raw_val)
                        limited_stocks[eid] = max(0, int(text_val))
            else:
                for eid in limited_eids:
                    val = await get_story_event_stock(redis, eid, fallback=None)
                    if val is not None:
                        limited_stocks[eid] = val
        except Exception as exc:
            logger.debug("perception_limited_stocks_prefetch_failed", error=str(exc))
            limited_stocks = {}

    return parsed_active_events, limited_stocks


def format_active_event_lines(
    parsed_active_events: list[tuple[str, dict[str, Any]]],
    limited_stocks: dict[str, int],
    current_location: Any,
) -> list[str]:
    """格式化进行中的微事件与节日提示行（附带场景强联动与实时限量库存提示）。"""
    lines: list[str] = []
    if not parsed_active_events:
        return lines
    try:
        from src.runtime import get_scene_loader

        scene_loader = get_scene_loader()
        for eid, ev_obj in parsed_active_events:
            ev_scene = str(ev_obj.get("scene") or "").strip()
            ev_desc = str(ev_obj.get("description") or "")[:90]
            lim_obj = ev_obj.get("limited_item")
            stock_tag = format_limited_stock_hint(lim_obj, limited_stocks.get(eid)) if isinstance(lim_obj, dict) else ""
            if ev_scene:
                scene_obj = scene_loader.get_scene(ev_scene) if scene_loader is not None else None
                scene_label = scene_obj.name if scene_obj is not None else ev_scene
                here_tag = "（就在你当前所在场景！）" if ev_scene == current_location else ""
                lines.append(
                    f"- [小镇进行中事件 @ {scene_label}({ev_scene})] {ev_obj['name']}：{ev_desc}{here_tag}{stock_tag}"
                )
            else:
                lines.append(f"- [小镇进行中节日] {ev_obj['name']}：{ev_desc}{stock_tag}")
    except Exception as exc:
        logger.debug("perception_active_events_format_failed", error=str(exc))
    return lines


def format_bulletin_lines(raw_bulletins: list[Any]) -> list[str]:
    """格式化广场公告板条目（以 `<user_fact>` 边界隔离防提示注入）。"""
    lines: list[str] = []
    if not raw_bulletins:
        return lines
    try:
        for item in raw_bulletins:
            text_item = item.decode("utf-8") if isinstance(item, bytes | bytearray) else str(item)
            parsed_b = json.loads(text_item)
            if isinstance(parsed_b, dict) and parsed_b.get("title"):
                content_b = str(parsed_b.get("content") or "")[:80]
                lines.append(f"- [广场公告] <user_fact>{parsed_b['title']}：{content_b}</user_fact>")
    except Exception as exc:
        logger.debug("perception_bulletin_format_failed", error=str(exc))
    return lines


def compute_scene_gravity_hints(
    *,
    character_id: UUID,
    character: Any,
    state: dict[str, Any],
    world: dict[str, Any],
    world_now: datetime | None,
    hour_now: int,
    current_location: Any,
    scene_runtime_map: dict[str, tuple[float, list[str]]],
    relations_map: dict[str, int],
    plans: list[Any],
    graph_fact_lines: list[str],
    parsed_active_events: list[tuple[str, dict[str, Any]]],
    limited_stocks: dict[str, int],
) -> str:
    """在事务外确定性计算信念加权场景引力推荐（零额外 LLM/DB/Redis 开销）。"""
    if not settings.scene_gravity_enabled or not current_location:
        return ""
    try:
        from src.core.character.scene_gravity import format_scene_gravity_hints, rank_scenes_by_gravity
        from src.core.world.evolutions.weather_evolution import WEATHER_IMPACT
        from src.runtime import get_scene_loader

        gravity_loader = get_scene_loader()
        if gravity_loader is None:
            return ""
        weather_str = str(world.get("weather") or "sunny").strip().strip('"') or "sunny"
        impact = WEATHER_IMPACT.get(weather_str)
        move_mult = float(impact["move_multiplier"]) if impact else 1.0
        is_workday = world_now.weekday() < 5 if world_now is not None else True
        ranked_scenes = rank_scenes_by_gravity(
            current_location=str(current_location),
            scenes=gravity_loader.get_all_scenes(),
            scene_loader=gravity_loader,
            scene_runtime=scene_runtime_map,
            relations_map=relations_map,
            state=state,
            character_traits=getattr(character, "traits", None),
            character_occupation=getattr(character, "occupation", None),
            plans=plans,
            fact_texts=graph_fact_lines,
            active_events=parsed_active_events,
            limited_stocks=limited_stocks,
            hour=hour_now,
            is_workday=is_workday,
            weather=weather_str,
            weather_move_multiplier=move_mult,
            top_k=3,
        )
        return format_scene_gravity_hints(ranked_scenes)
    except Exception as exc:
        logger.debug("scene_gravity_rank_failed_continue", character_id=str(character_id), error=str(exc))
        return ""
