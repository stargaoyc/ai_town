"""世界域服务：封装世界实时状态与事件时间线查询。"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from src.db.models import Character, WorldEvent
from src.db.repositories import WorldEventRepository
from src.runtime import get_redis, get_world_engine

logger = get_logger(__name__)


class WorldService:
    """世界域服务：Redis/DB 编排 + 响应序列化"""

    def __init__(self, session: AsyncSession):
        self._session = session

    @staticmethod
    def _parse_world_time(raw: str) -> str:
        """兼容历史数据：world_time 可能被 JSON 序列化过两次"""
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, str):
                return parsed
        except (json.JSONDecodeError, TypeError):
            pass
        return raw

    async def get_world_state(self) -> dict[str, Any] | None:
        """世界当前状态（Redis 实时热态 + PG 活跃角色数）。

        Returns:
            状态 dict；Redis 未连接返回 None（503 语义由路由层决定）
        """
        redis = get_redis()
        if not redis:
            return None

        raw_state = await redis.hgetall("world:state")
        state: dict[str, Any] = {
            (k.decode("utf-8") if isinstance(k, bytes | bytearray) else str(k)): (
                v.decode("utf-8") if isinstance(v, bytes | bytearray) else v
            )
            for k, v in (raw_state or {}).items()
        }
        tick_id = 0
        raw_tick_val = state.get("tick_id")
        if raw_tick_val is not None:
            try:
                tick_id = int(str(raw_tick_val).strip().strip('"'))
            except (TypeError, ValueError):
                tick_id = 0
        world_time_raw = str(state.get("world_time", ""))
        weather = str(state.get("weather", "sunny")).strip().strip('"') or "sunny"
        temperature = state.get("temperature")

        active_characters = 0
        try:
            count_stmt = select(func.count()).select_from(Character).where(Character.is_active.is_(True))
            active_characters = int((await self._session.execute(count_stmt)).scalar_one() or 0)
        except Exception as e:
            logger.warning("world_state_active_characters_failed", error=str(e))

        parsed_temp: int | None = None
        if temperature is not None:
            temp_clean = str(temperature).strip().strip('"')
            if temp_clean:
                try:
                    parsed_temp = int(float(temp_clean))
                except (TypeError, ValueError):
                    parsed_temp = None

        return {
            "tick_id": tick_id,
            "world_time": self._parse_world_time(world_time_raw),
            "weather": weather,
            "temperature": parsed_temp,
            "active_characters": active_characters,
        }

    async def get_world_events(self, tick_id: int) -> list[dict[str, Any]] | None:
        """指定 Tick 的世界事件；无事件返回 None（404 语义由路由层决定）"""
        repo = WorldEventRepository(self._session)
        events = await repo.get_by_tick(tick_id)
        if not events:
            return None
        return [
            {
                "event_type": e.event_type,
                "payload": e.payload,
                "created_at": e.created_at.isoformat(),
            }
            for e in events
        ]

    async def get_world_events_range(
        self,
        start_tick: int,
        end_tick: int,
        event_type: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Tick 区间世界事件（事件时间线）"""
        if end_tick == 0:
            world_engine = get_world_engine()
            if world_engine:
                end_tick = world_engine.tick_id
            else:
                # 拆分部署下 API 进程无本地 WorldEngine，从 Redis world:state 获取最新全局 tick_id
                redis = get_redis()
                if redis is not None:
                    try:
                        raw_tick = await redis.hget("world:state", "tick_id")
                        if raw_tick:
                            tick_text = (
                                raw_tick.decode("utf-8") if isinstance(raw_tick, bytes | bytearray) else str(raw_tick)
                            )
                            end_tick = int(tick_text.strip().strip('"'))
                    except Exception as exc:
                        logger.debug("world_events_redis_tick_read_failed", error=str(exc))

        stmt = (
            select(WorldEvent)
            .where(
                WorldEvent.tick_id >= start_tick,
                WorldEvent.tick_id <= end_tick,
            )
            .order_by(WorldEvent.tick_id.desc(), WorldEvent.created_at.desc())
            .limit(limit)
        )
        if event_type:
            stmt = stmt.where(WorldEvent.event_type == event_type)

        result = await self._session.execute(stmt)
        # 按最新截取 limit 条后再翻回时间正序，避免长运行后时间线永远停在开服最早 100 条
        events = list(result.scalars())
        events.reverse()
        return [
            {
                "id": str(e.id),
                "tick_id": e.tick_id,
                "event_type": e.event_type,
                "event_key": e.event_key,
                "payload": e.payload,
                "created_at": e.created_at.isoformat() if e.created_at else None,
            }
            for e in events
        ]
