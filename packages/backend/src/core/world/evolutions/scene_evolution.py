"""场景演化器 - 更新场景开放状态与拥挤度

根据当前虚拟时间判断各场景是否开放，并基于在场角色数 / 容量计算拥挤度。
状态存储于 Redis Hash: `world:state:scenes`（field: scene_id → JSON{open, crowded, visitors, capacity}）。
场景静态配置唯一真相源为 configs/scenes.yaml，经 SceneLoader 注入。
"""

from typing import Any

from redis.asyncio import Redis
from structlog import get_logger

from src.core.clock import parse_world_hour, parse_world_time
from src.core.world.evolutions.base import WorldEvolution
from src.core.world.evolutions.time_evolution import TIME_KEY
from src.modules.town.loader import SceneLoader
from src.modules.town.schema import is_open_hours
from src.runtime import get_scene_loader

logger = get_logger(__name__)

# 场景状态在 Redis 中的 Key
SCENES_KEY = "world:state:scenes"
# 各场景在场角色数（scene_id → count），由 SceneLoader.record_movement 统一维护
VISITORS_KEY = SceneLoader.VISITORS_KEY

# 开放时间判断统一委托 schema.is_open_hours
is_open = is_open_hours


class SceneEvolution(WorldEvolution):
    """场景演化器

    每 Tick 根据虚拟时间刷新所有场景的开放状态与拥挤度。
    拥挤度 = min(100, round(visitors / capacity * 100))。
    """

    name = "scene"

    def __init__(self, scenes: dict[str, dict[str, Any]] | None = None) -> None:
        if scenes is not None:
            self.scenes = scenes
            return
        # 未显式传入时从 SceneLoader（configs/scenes.yaml 的运行时形态）解析。
        # WorldEngine 在 lifespan 中晚于 set_scene_loader 构造，此处 loader 必已就绪；
        # loader 属可选模块（见 main.py 模块降级策略），缺失时演化为空操作并告警。
        loader = get_scene_loader()
        if loader is None:
            self.scenes = {}
            logger.warning("scene_evolution_no_scene_source", hint="SceneLoader 未初始化，场景状态将不刷新")
            return
        self.scenes = {
            scene_id: {
                "open_hours": tuple(scene.open_hours),
                "capacity": scene.capacity,
                "workday_only": bool(getattr(scene, "workday_only", False)),
            }
            for scene_id, scene in loader.get_all_scenes().items()
        }

    async def setup(self, redis: Redis) -> None:
        """首次运行时初始化场景状态"""
        existing = await redis.hgetall(SCENES_KEY)
        if not existing:
            await self._refresh(redis, hour=8, visitors_map={})
            logger.info("scene_evolution_initialized", scenes=list(self.scenes.keys()))

    async def evolve(self, redis: Redis, tick_id: int, world_state: dict[str, Any]) -> dict[str, Any]:
        """刷新所有场景状态（同步校验营业时段与 workday_only 周末闭馆规则）。"""
        raw_wt = world_state.get("world_time")
        if not raw_wt and isinstance(world_state.get("time"), dict):
            raw_wt = world_state["time"].get("world_time")
        if not raw_wt:
            time_state = await self.hgetall_json(redis, TIME_KEY)
            raw_wt = time_state.get("world_time") if time_state else None

        parsed_hour = parse_world_hour(raw_wt) if raw_wt else None
        hour = parsed_hour if parsed_hour is not None else int(world_state.get("hour", 8))
        is_workday = True
        if raw_wt:
            try:
                parsed_wt = parse_world_time(raw_wt)
                if parsed_wt is not None:
                    is_workday = parsed_wt.weekday() < 5
            except Exception:
                is_workday = True

        visitors_map = await self.hgetall_json(redis, VISITORS_KEY)
        scenes_state = await self._refresh(redis, hour, visitors_map, is_workday=is_workday)

        logger.info("scenes_updated", tick_id=tick_id, hour=hour, is_workday=is_workday, scene_count=len(scenes_state))
        return {"locations": scenes_state}

    async def _refresh(
        self,
        redis: Redis,
        hour: int,
        visitors_map: dict[str, Any],
        *,
        is_workday: bool = True,
    ) -> dict[str, dict[str, Any]]:
        """根据小时、工作日标志与在场人数重算并写回所有场景状态。"""
        scenes_state: dict[str, dict[str, Any]] = {}
        for scene_id, cfg in self.scenes.items():
            raw_vis = visitors_map.get(scene_id, 0)
            try:
                vis_text = (raw_vis.decode("utf-8") if isinstance(raw_vis, bytes | bytearray) else str(raw_vis)).strip()
                visitors = max(0, int(float(vis_text.strip('"'))) if vis_text else 0)
            except (TypeError, ValueError, UnicodeDecodeError):
                visitors = 0
            capacity = max(1, cfg["capacity"])
            crowdedness = min(100, round(visitors / capacity * 100))
            workday_ok = True if not cfg.get("workday_only") else is_workday
            scene_state = {
                "open": is_open(cfg["open_hours"], hour) and workday_ok,
                "crowded": crowdedness,
                "visitors": visitors,
                "capacity": capacity,
            }
            scenes_state[scene_id] = scene_state

        await self.hset_json(redis, SCENES_KEY, scenes_state)
        return scenes_state
