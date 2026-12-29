"""小镇场景加载器

从 YAML 加载场景配置和世界地图，运行时管理场景动态状态。
"""

from __future__ import annotations

from pathlib import Path

import structlog
import yaml
from redis.asyncio import Redis

from src.modules.town.schema import Scene, SceneRuntimeState, WorldMap, is_open_hours

logger = structlog.get_logger(__name__)


class SceneLoader:
    """场景加载器

    职责：
    1. 从 scenes.yaml 加载场景静态配置
    2. 从 world-map.yaml 加载连通矩阵
    3. 运行时查询场景状态（开放/拥挤度）
    4. 维护 Redis 中的场景实时状态

    用法：
        loader = SceneLoader(redis)
        await loader.load_from_files("configs/scenes.yaml", "configs/world-map.yaml")
        is_open = await loader.is_scene_open("cafe", hour=10)
    """

    # Redis key 前缀
    SCENE_STATE_KEY = "scene:{scene_id}:state"
    SCENE_CHARACTERS_KEY = "scene:{scene_id}:characters"
    # 全局在场计数缓存（scene_id → count）：SceneEvolution 拥挤度数据源。
    # 成员名单以上面的 Set 为真相源，此 Hash 是随名单同步更新的派生计数
    VISITORS_KEY = "world:scene:visitors"

    def __init__(self, redis: Redis):
        self.redis = redis
        self._scenes: dict[str, Scene] = {}
        self._world_map: WorldMap = WorldMap()

    def load_configs_sync(self, scenes_path: str | Path, map_path: str | Path) -> None:
        """同步加载场景与地图配置（不初始化 Redis）

        供 Action 注册期解析 scene_tags 及测试使用：解析与校验都是同步逻辑，
        Redis 状态初始化由 load_from_files 单独完成。
        """
        scenes_raw = yaml.safe_load(Path(scenes_path).read_text(encoding="utf-8"))
        if not isinstance(scenes_raw, dict):
            raise ValueError(f"scenes.yaml 根节点必须为映射对象: {scenes_path}")
        scenes_list = scenes_raw.get("scenes")
        if not isinstance(scenes_list, list) or not scenes_list:
            raise ValueError(f"scenes.yaml 必须至少包含一个场景: {scenes_path}")
        self._scenes = {}
        for scene_data in scenes_list:
            scene = Scene.model_validate(scene_data)
            self._scenes[scene.id] = scene
        logger.info("scenes_loaded", count=len(self._scenes))

        map_raw = yaml.safe_load(Path(map_path).read_text(encoding="utf-8"))
        if not isinstance(map_raw, dict):
            raise ValueError(f"world-map.yaml 根节点必须为映射对象: {map_path}")
        self._world_map = WorldMap(adjacency=map_raw.get("adjacency", {}))
        logger.info("world_map_loaded", nodes=len(self._world_map.adjacency))

        # 校验连通矩阵：所有场景互相可达 + 对称性，不满足则启动报错
        self._validate_world_map()

    async def load_from_files(self, scenes_path: str | Path, map_path: str | Path) -> None:
        """从 YAML 文件加载场景、地图并初始化 Redis 状态"""
        self.load_configs_sync(scenes_path, map_path)
        await self._init_redis_state()

    def _validate_world_map(self) -> None:
        """校验连通矩阵：每个场景有出发边、无未知源/目标、矩阵对称、全图可达。

        Raises:
            ValueError: 矩阵不满足约束时抛出，阻止启动
        """
        scene_ids = set(self._scenes.keys())
        if not scene_ids:
            raise ValueError("scenes.yaml 不能为空，至少需要一个场景")
        adjacency = self._world_map.adjacency

        unknown_sources = set(adjacency.keys()) - scene_ids
        if unknown_sources:
            raise ValueError(f"world-map.yaml 包含未在 scenes.yaml 定义的源场景: {sorted(unknown_sources)}")

        missing_sources = scene_ids - set(adjacency.keys())
        if missing_sources:
            raise ValueError(f"world-map.yaml 缺少出发边的场景: {sorted(missing_sources)}")

        for src, targets in adjacency.items():
            unknown = set(targets.keys()) - scene_ids
            if unknown:
                raise ValueError(f"world-map.yaml 场景 {src} 指向未知场景: {sorted(unknown)}")
            for dst, minutes in targets.items():
                reverse = adjacency.get(dst, {}).get(src)
                if reverse is None:
                    raise ValueError(f"world-map.yaml 矩阵不对称: {src} → {dst} 无反向边")
                if reverse != minutes:
                    raise ValueError(
                        f"world-map.yaml 矩阵不对称: {src} → {dst} ({minutes}) ≠ {dst} → {src} ({reverse})"
                    )

        # 可达性：从任一场景 BFS 必须覆盖全部场景
        start = next(iter(scene_ids))
        visited = {start}
        queue = [start]
        while queue:
            current = queue.pop()
            for neighbor in adjacency.get(current, {}):
                if neighbor not in visited:
                    visited.add(neighbor)
                    queue.append(neighbor)
        unreachable = scene_ids - visited
        if unreachable:
            raise ValueError(f"world-map.yaml 存在不可达场景: {sorted(unreachable)}")

    async def _init_redis_state(self) -> None:
        """初始化所有场景的 Redis 状态（支持 pipeline 批量探测与初始化，2N RTT -> 2 RTT）。"""
        scene_ids = list(self._scenes.keys())
        if not scene_ids:
            return
        if hasattr(self.redis, "pipeline"):
            check_pipe = self.redis.pipeline(transaction=False)
            for scene_id in scene_ids:
                check_pipe.exists(self.SCENE_STATE_KEY.format(scene_id=scene_id))
            exists_flags = await check_pipe.execute()
            missing_ids = [sid for sid, flag in zip(scene_ids, exists_flags, strict=False) if not flag]
            if missing_ids:
                init_pipe = self.redis.pipeline(transaction=False)
                for scene_id in missing_ids:
                    state = SceneRuntimeState(scene_id=scene_id)
                    init_pipe.hset(
                        self.SCENE_STATE_KEY.format(scene_id=scene_id),
                        mapping={
                            "is_open": "1" if state.is_open else "0",
                            "current_count": "0",
                            "crowdedness": "0.0",
                        },
                    )
                await init_pipe.execute()
            logger.debug("Redis 场景状态已初始化", initialized=len(missing_ids))
            return

        for scene_id in scene_ids:
            key = self.SCENE_STATE_KEY.format(scene_id=scene_id)
            exists = await self.redis.exists(key)
            if not exists:
                state = SceneRuntimeState(scene_id=scene_id)
                await self.redis.hset(
                    key,
                    mapping={
                        "is_open": "1" if state.is_open else "0",
                        "current_count": "0",
                        "crowdedness": "0.0",
                    },
                )
        logger.debug("Redis 场景状态已初始化")

    def get_scene(self, scene_id: str) -> Scene | None:
        """获取场景配置"""
        return self._scenes.get(scene_id)

    def get_all_scenes(self) -> dict[str, Scene]:
        """获取所有场景"""
        return self._scenes

    def get_scene_ids_by_tag(self, tag: str) -> frozenset[str]:
        """返回带有指定标签的场景 ID 集合（Action scene_tags 解析入口）

        标签未命中任何场景时返回空集合，由注册层负责 fail-fast。
        """
        return frozenset(scene.id for scene in self._scenes.values() if tag in scene.tags)

    def get_travel_time(self, from_scene: str, to_scene: str) -> int | None:
        """获取移动耗时"""
        return self._world_map.get_travel_time(from_scene, to_scene)

    def get_neighbors(self, scene_id: str) -> dict[str, int]:
        """获取场景的直接邻居及移动耗时（分钟）"""
        return self._world_map.get_neighbors(scene_id)

    def is_scene_open(self, scene_id: str, hour: int, is_workday: bool = True) -> bool:
        """查询场景是否开放

        Args:
            scene_id: 场景 ID
            hour: 当前小时（0-23）
            is_workday: 是否工作日

        Returns:
            是否开放
        """
        scene = self._scenes.get(scene_id)
        if scene is None:
            return False

        # 工作日限制
        if scene.workday_only and not is_workday:
            return False

        return is_open_hours(tuple(scene.open_hours), hour)

    async def get_crowdedness(self, scene_id: str) -> float:
        """获取场景拥挤度（0.0-1.0）

        Redis 中实时更新，缓存未命中时从场景容量计算。
        """
        key = self.SCENE_STATE_KEY.format(scene_id=scene_id)
        count_str = await self.redis.hget(key, "current_count")
        if count_str is None:
            return 0.0

        raw_text = count_str.decode("utf-8") if isinstance(count_str, bytes | bytearray) else str(count_str)
        try:
            count = max(0, int(raw_text.strip().strip('"')))
        except (TypeError, ValueError):
            return 0.0
        scene = self._scenes.get(scene_id)
        if scene is None or scene.capacity == 0:
            return 0.0

        return min(count / scene.capacity, 1.0)

    async def character_enter(self, character_id: str, scene_id: str) -> bool:
        """角色进入场景（幂等：仅新加入成员时递增 current_count，防止重复入场人数漂移）。"""
        chars_key = self.SCENE_CHARACTERS_KEY.format(scene_id=scene_id)
        added = await self.redis.sadd(chars_key, character_id)
        changed = added is None or int(added) > 0
        if changed:
            state_key = self.SCENE_STATE_KEY.format(scene_id=scene_id)
            await self.redis.hincrby(state_key, "current_count", 1)
        logger.debug("scene_character_entered", character_id=character_id, scene_id=scene_id, changed=changed)
        return changed

    async def character_leave(self, character_id: str, scene_id: str) -> bool:
        """角色离开场景（幂等：仅确实移出成员时递减 current_count，防止幽灵扣减）。"""
        chars_key = self.SCENE_CHARACTERS_KEY.format(scene_id=scene_id)
        removed = await self.redis.srem(chars_key, character_id)
        changed = removed is None or int(removed) > 0
        if changed:
            state_key = self.SCENE_STATE_KEY.format(scene_id=scene_id)
            count = await self.redis.hincrby(state_key, "current_count", -1)
            if count < 0:
                await self.redis.hset(state_key, "current_count", "0")
        logger.debug("scene_character_left", character_id=character_id, scene_id=scene_id, changed=changed)
        return changed

    async def get_present_characters(self, scene_id: str) -> list[str]:
        """获取场景内的所有角色 ID（兼容 bytes 与 str 成员）"""
        chars_key = self.SCENE_CHARACTERS_KEY.format(scene_id=scene_id)
        members = await self.redis.smembers(chars_key)
        return [m.decode("utf-8") if isinstance(m, bytes | bytearray) else str(m) for m in members]

    async def get_all_scenes_runtime(self) -> dict[str, tuple[float, list[str]]]:
        """批量读取全部场景的拥挤度与在场角色（单次 Redis pipeline：2N RTT → 1 RTT）。"""
        scenes = list(self._scenes.values())
        if not scenes:
            return {}

        if hasattr(self.redis, "pipeline"):
            pipe = self.redis.pipeline(transaction=False)
            for s in scenes:
                pipe.hget(self.SCENE_STATE_KEY.format(scene_id=s.id), "current_count")
                pipe.smembers(self.SCENE_CHARACTERS_KEY.format(scene_id=s.id))
            raw_results = await pipe.execute()
            out: dict[str, tuple[float, list[str]]] = {}
            for idx, s in enumerate(scenes):
                count_str = raw_results[idx * 2]
                members = raw_results[idx * 2 + 1] or ()
                if count_str is None:
                    count = 0
                else:
                    raw_text = count_str.decode("utf-8") if isinstance(count_str, bytes | bytearray) else str(count_str)
                    try:
                        count = max(0, int(raw_text.strip().strip('"')))
                    except (TypeError, ValueError):
                        count = 0
                crowdedness = min(count / s.capacity, 1.0) if s.capacity > 0 else 0.0
                decoded_members = [m.decode("utf-8") if isinstance(m, bytes | bytearray) else str(m) for m in members]
                out[s.id] = (crowdedness, decoded_members)
            return out

        # 兼容无 pipeline 的轻量测试替身
        out = {}
        for s in scenes:
            crowdedness = await self.get_crowdedness(s.id)
            present = await self.get_present_characters(s.id)
            out[s.id] = (crowdedness, present)
        return out

    async def record_movement(self, character_id: str, from_scene: str, to_scene: str) -> None:
        """移动记账单一入口：成员名单、current_count 与 VISITORS_KEY 按真实增减幂等同步并防负值。"""
        if from_scene == to_scene:
            return
        left = await self.character_leave(character_id, from_scene)
        entered = await self.character_enter(character_id, to_scene)
        if left:
            remaining = await self.redis.hincrby(self.VISITORS_KEY, from_scene, -1)
            if remaining <= 0:
                await self.redis.hdel(self.VISITORS_KEY, from_scene)
        if entered:
            await self.redis.hincrby(self.VISITORS_KEY, to_scene, 1)
