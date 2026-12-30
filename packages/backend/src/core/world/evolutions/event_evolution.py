"""事件演化器 - 节日触发与活跃事件维护

根据虚拟日期触发节日事件，事件持续 N 天后自动结束。
状态存储于 Redis Hash: `world:state:events`（field: event_id → JSON{id, name, description, start_date, end_date}）。
"""

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from redis.asyncio import Redis
from structlog import get_logger

from src.actions.world_pack import resolve_world_pack_paths
from src.config import settings
from src.core.clock import parse_world_time
from src.core.world.evolutions.base import WorldEvolution
from src.core.world.evolutions.time_evolution import TIME_KEY
from src.core.world.story_director import (
    init_story_event_stock,
    load_story_event_pool,
    select_story_event_for_day,
    story_stock_key,
)
from src.paths import find_project_root

logger = get_logger(__name__)

# 事件状态在 Redis 中的 Key
EVENTS_KEY = "world:state:events"


# 节日日历：(month, day) → 事件定义（name / 持续天数 / 描述）
def _load_festival_calendar(path: Path | None = None) -> dict[tuple[int, int], dict[str, Any]]:
    """从当前 World Pack（或默认 configs/events.yaml）加载节日日历并校验日期与持续天数结构。"""
    import yaml as _yaml

    if path is not None:
        calendar_path = path
    else:
        pack_events = resolve_world_pack_paths().events_yaml
        calendar_path = pack_events if pack_events.is_file() else find_project_root() / "configs" / "events.yaml"
    if not calendar_path.is_file():
        raise FileNotFoundError(
            f"configs/events.yaml not found at {calendar_path}; 容器部署需挂载 ./configs:/app/configs"
        )
    with open(calendar_path, encoding="utf-8") as f:
        data = _yaml.safe_load(f) or {}

    calendar: dict[tuple[int, int], dict[str, Any]] = {}
    for entry in data.get("events", []):
        if not isinstance(entry, dict):
            raise ValueError(f"events.yaml 节日条目必须为对象: {entry!r}")
        event_id = entry.get("id")
        name = entry.get("name")
        raw_date = str(entry.get("date", ""))
        try:
            parts = raw_date.split("-")
            if len(parts) != 2:
                raise ValueError("expected MM-DD")
            month, day = int(parts[0]), int(parts[1])
            if not (1 <= month <= 12 and 1 <= day <= 31):
                raise ValueError("month/day out of range")
        except ValueError as e:
            raise ValueError(f"events.yaml 节日 {event_id!r} 的 date 非法: {raw_date!r}") from e
        duration = int(entry.get("duration_days", 1))
        if duration < 1:
            raise ValueError(f"events.yaml 节日 {event_id!r} 的 duration_days 必须为正整数: {duration}")

        calendar[(month, day)] = {
            "name": name or event_id,
            "duration_days": duration,
            "description": entry.get("description", ""),
        }

    logger.info("festival_calendar_loaded", source=str(calendar_path), events=len(calendar))
    return calendar


class EventEvolution(WorldEvolution):
    """事件演化器

    每 Tick：
    1. 根据当前虚拟日期匹配节日日历，触发尚未激活的事件；
    2. 清理 end_date 已过的结束事件。
    """

    name = "event"

    def __init__(self, calendar_path: Path | None = None) -> None:
        # 构造时加载节日日历与故事导演事件池，避免模块 import 阶段触发文件 I/O
        self.festival_calendar = _load_festival_calendar(calendar_path)
        story_path = calendar_path.parent / "story_events.yaml" if calendar_path is not None else None
        self.story_event_pool = load_story_event_pool(story_path)

    async def setup(self, redis: Redis) -> None:
        """首次运行时确保事件哈希为空"""
        existing = await redis.hgetall(EVENTS_KEY)
        if not existing:
            await redis.delete(EVENTS_KEY)
            logger.info("event_evolution_initialized")

    async def evolve(self, redis: Redis, tick_id: int, world_state: dict[str, Any]) -> dict[str, Any]:
        """触发节日并清理已结束事件（仅在状态变化时回写 Redis，避免每 Tick 空写）。"""
        raw_wt = world_state.get("world_time")
        if not raw_wt and isinstance(world_state.get("time"), dict):
            raw_wt = world_state["time"].get("world_time")
        if not raw_wt:
            time_state = await self.hgetall_json(redis, TIME_KEY)
            raw_wt = time_state.get("world_time") if time_state else None
        if not raw_wt:
            logger.warning("event_evolution_no_time", tick_id=tick_id)
            return {"active_events": []}

        wt_str = str(raw_wt).strip().strip('"')
        now = parse_world_time(wt_str)
        if now is None:
            logger.warning("event_evolution_invalid_time", tick_id=tick_id, raw_world_time=wt_str[:64])
            return {"active_events": []}
        today = now.date()

        current = await self.hgetall_json(redis, EVENTS_KEY)
        changed = False

        # 1. 触发今日节日
        key = (today.month, today.day)
        festival = self.festival_calendar.get(key)
        if festival:
            event_id = f"{today.year:04d}-{key[0]:02d}-{key[1]:02d}"
            if event_id not in current:
                current[event_id] = {
                    "id": event_id,
                    "name": festival["name"],
                    "description": festival["description"],
                    "start_date": today.isoformat(),
                    "end_date": (today + timedelta(days=festival["duration_days"] - 1)).isoformat(),
                }
                changed = True
                logger.info(
                    "event_triggered",
                    event_id=event_id,
                    name=festival["name"],
                    tick_id=tick_id,
                )

        # 2. 清理已结束事件（end_date 早于今天；损坏或非字典事件一并安全清理，防每 Tick 崩坏）
        ended: list[str] = []
        for eid, ev in current.items():
            if not isinstance(ev, dict):
                ended.append(eid)
                continue
            raw_end = ev.get("end_date")
            if not raw_end:
                continue
            try:
                if datetime.fromisoformat(str(raw_end)).date() < today:
                    ended.append(eid)
            except (ValueError, TypeError):
                logger.warning("event_invalid_end_date_evicted", event_id=eid, end_date=str(raw_end)[:40])
                ended.append(eid)
        for eid in ended:
            logger.info("event_ended", event_id=eid, tick_id=tick_id)
            current.pop(eid, None)
            if hasattr(redis, "delete"):
                try:
                    await redis.delete(story_stock_key(eid))
                except Exception as exc:
                    logger.debug("event_stock_cleanup_failed", event_id=eid, error=str(exc))
            changed = True

        # 2.2 跨虚拟日补货：多日限量微事件进入新的一天时按 daily_stock 刷新当日供应量
        today_iso = today.isoformat()
        for eid, ev in current.items():
            if not isinstance(ev, dict) or not isinstance(ev.get("limited_item"), dict):
                continue
            last_stock_date = str(ev.get("stock_refreshed_date") or ev.get("start_date") or "")
            if last_stock_date and last_stock_date < today_iso:
                await init_story_event_stock(redis, eid, ev, force_reset=True)
                ev["stock_refreshed_date"] = today_iso
                changed = True
                logger.info("story_director_daily_stock_replenished", event_id=eid, day=today_iso, tick_id=tick_id)

        # 2.5 轻量 Story Director：无活跃节日时按虚拟日周期投放一条小镇生活微事件，打破日常同质化
        if settings.story_director_enabled and not current:
            picked = select_story_event_for_day(
                today,
                active_events=current,
                interval_days=settings.story_director_interval_days,
                pool=self.story_event_pool,
            )
            if picked is not None:
                story_id, story_payload = picked
                if isinstance(story_payload.get("limited_item"), dict):
                    story_payload["stock_refreshed_date"] = today_iso
                current[story_id] = story_payload
                await init_story_event_stock(redis, story_id, story_payload)
                changed = True
                logger.info(
                    "story_director_event_triggered",
                    event_id=story_id,
                    name=story_payload["name"],
                    scene=story_payload.get("scene"),
                    tick_id=tick_id,
                )

        # 3. 仅在有新增或清理时写回 Redis（同步 HDEL 已过期事件，避免新事件同日激活时旧字段滞留）
        if changed:
            if current:
                if ended:
                    await redis.hdel(EVENTS_KEY, *ended)
                await self.hset_json(redis, EVENTS_KEY, current)
            else:
                await redis.delete(EVENTS_KEY)

        active_events = list(current.values())
        logger.info("events_updated", tick_id=tick_id, active_count=len(active_events), changed=changed)
        return {"active_events": active_events}
