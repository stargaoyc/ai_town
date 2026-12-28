"""移动系统

处理角色在场景间的移动，包括路径规划和耗时计算。
"""

from __future__ import annotations

from dataclasses import dataclass

import structlog

from src.modules.town.loader import SceneLoader

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class MovementResult:
    """移动结果

    Attributes:
        success: 是否成功（可达且场景开放）
        path: 移动路径（场景 ID 列表，含起点和终点）
        total_minutes: 总耗时（虚拟分钟）
        reason: 失败原因（success=False 时有值）
    """

    success: bool
    path: list[str]
    total_minutes: int
    reason: str | None = None


class MovementSystem:
    """移动系统

    用法：
        system = MovementSystem(scene_loader)
        result = await system.move(character_id, "home", "cafe", hour=10)
        if result.success:
            # 应用移动结果
            ...

    职责：
    1. 查询两场景间是否可达
    2. 计算移动耗时（基础耗时 + 动态调整）
    3. 更新 Redis 中的角色位置和场景人数
    """

    def __init__(self, scene_loader: SceneLoader):
        self.scene_loader = scene_loader

    async def calculate_move(
        self,
        from_scene: str,
        to_scene: str,
        hour: int | None = None,
        is_workday: bool = True,
        *,
        weather_move_multiplier: float = 1.0,
    ) -> MovementResult:
        """计算移动结果（不实际执行）

        Args:
            from_scene: 起始场景 ID
            to_scene: 目标场景 ID
            hour: 当前小时（用于场景开放判断），None 跳过判断
            is_workday: 是否工作日（workday_only 场景据此放行/拒绝）
            weather_move_multiplier: 天气移动耗时倍率（来自 WEATHER_IMPACT.move_multiplier），
                乘入矩阵耗时；缺省 1.0 保持无天气记录时的原行为

        Returns:
            MovementResult
        """
        # 同场景无需移动
        if from_scene == to_scene:
            return MovementResult(
                success=True,
                path=[from_scene],
                total_minutes=0,
            )

        # 查询移动耗时
        travel_time = self.scene_loader.get_travel_time(from_scene, to_scene)
        if travel_time is None:
            return MovementResult(
                success=False,
                path=[],
                total_minutes=0,
                reason=f"场景 {from_scene} 无法直达 {to_scene}",
            )

        # 检查目标场景是否开放
        if hour is not None:
            if not self.scene_loader.is_scene_open(to_scene, hour, is_workday):
                return MovementResult(
                    success=False,
                    path=[from_scene, to_scene],
                    total_minutes=travel_time,
                    reason=f"场景 {to_scene} 当前未开放",
                )

        # 容量准入：满员公共场景拒绝进入；住宅区（residential）代表各自居所，禁止因其他居民回家睡觉而锁死回家路径
        scene = self.scene_loader.get_scene(to_scene)
        if scene is not None and scene.capacity > 0 and "residential" not in (scene.tags or ()):
            state_key = SceneLoader.SCENE_STATE_KEY.format(scene_id=to_scene)
            count_raw = await self.scene_loader.redis.hget(state_key, "current_count")
            if count_raw is not None:
                count_text = count_raw.decode("utf-8") if isinstance(count_raw, bytes | bytearray) else str(count_raw)
                try:
                    current_count = int(count_text.strip().strip('"'))
                except (TypeError, ValueError):
                    current_count = 0
                if current_count >= scene.capacity:
                    return MovementResult(
                        success=False,
                        path=[from_scene, to_scene],
                        total_minutes=travel_time,
                        reason=f"场景 {to_scene} 已满（{current_count}/{scene.capacity}）",
                    )

        return MovementResult(
            success=True,
            path=[from_scene, to_scene],
            # 天气倍率乘入最终耗时；下限 1 分钟防极端配置把耗时归零
            total_minutes=max(1, round(travel_time * weather_move_multiplier)),
        )

    async def execute_move(
        self,
        character_id: str,
        from_scene: str,
        to_scene: str,
        hour: int | None = None,
        is_workday: bool = True,
    ) -> MovementResult:
        """执行移动（更新 Redis 状态）

        Args:
            character_id: 角色 ID
            from_scene: 起始场景
            to_scene: 目标场景
            hour: 当前小时
            is_workday: 是否工作日

        Returns:
            MovementResult
        """
        result = await self.calculate_move(from_scene, to_scene, hour, is_workday)

        if not result.success:
            logger.warning(
                "character_move_failed",
                character_id=character_id,
                from_scene=from_scene,
                to_scene=to_scene,
                reason=result.reason,
            )
            return result

        if from_scene != to_scene:
            await self.scene_loader.record_movement(character_id, from_scene, to_scene)
            logger.info(
                "character_moved",
                character_id=character_id,
                from_scene=from_scene,
                to_scene=to_scene,
                duration_minutes=result.total_minutes,
            )

        return result

    # find_shortest_path 已删除：零调用者，BFS 路径规划从未被使用。
    # 如需多跳路径，按场景从 world-map.yaml 矩阵查询或扩展 calculate_move 即可。
