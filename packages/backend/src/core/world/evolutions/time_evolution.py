"""时间演化器 - 推进虚拟世界时钟

每 Tick 推进 `world_tick_minutes` 分钟，维护时段（day_phase）与季节（season）。
状态存储于 Redis Hash: `world:state:time`，字段：world_time / tick_id / day_phase / season。

初始虚拟时间可通过环境变量 `WORLD_INITIAL_TIME` 配置（ISO 格式），
未配置时默认使用当前现实日期的 08:00，让虚拟时间与现实时间保持同步。
"""

from datetime import datetime, timedelta
from typing import Any

from redis.asyncio import Redis
from structlog import get_logger

from src.config import settings
from src.core.clock import WORLD_TIMEZONE, parse_world_time
from src.core.world.evolutions.base import WorldEvolution

logger = get_logger(__name__)


def _get_initial_world_time() -> datetime:
    """获取初始虚拟时间

    优先使用环境变量 `WORLD_INITIAL_TIME` 配置的 ISO 格式时间；
    未配置时默认使用当前现实日期的 08:00（本地时区），让虚拟时间与现实时间保持同步。
    """
    configured = settings.world_initial_time.strip()
    if configured:
        parsed = parse_world_time(configured)
        if parsed is not None:
            return parsed
        logger.warning("world_initial_time_parse_failed", value=configured)
    # 默认：当前现实日期 08:00（显式携带 WORLD_TIMEZONE，与 realtime 模式及 action_ends_at 统一时区口径）
    return datetime.now(WORLD_TIMEZONE).replace(hour=8, minute=0, second=0, microsecond=0)


# 时间状态在 Redis 中的 Key
TIME_KEY = "world:state:time"


def compute_day_phase(hour: int) -> str:
    """根据小时计算一天中的阶段

    morning(6-12) / afternoon(12-18) / evening(18-22) / night(22-6)
    """
    if 6 <= hour < 12:
        return "morning"
    if 12 <= hour < 18:
        return "afternoon"
    if 18 <= hour < 22:
        return "evening"
    return "night"


def compute_season(month: int) -> str:
    """根据月份计算季节（北半球）"""
    if month in (3, 4, 5):
        return "spring"
    if month in (6, 7, 8):
        return "summer"
    if month in (9, 10, 11):
        return "autumn"
    return "winter"


class TimeEvolution(WorldEvolution):
    """时间演化器

    每个 Tick 将虚拟时间推进 `settings.world_tick_minutes` 分钟，
    并同步更新 day_phase 与 season，供其他演化器（天气/场景/事件）联动使用。
    """

    name = "time"

    async def setup(self, redis: Redis) -> None:
        """首次运行时初始化时间状态

        初始时间通过 `WORLD_INITIAL_TIME` 环境变量配置（ISO 格式），
        未配置时默认使用当前现实日期的 08:00。
        """
        existing = await redis.hgetall(TIME_KEY)
        if not existing:
            clock_mult, clock_mode = current_clock_pace()
            initial = (
                datetime.now(WORLD_TIMEZONE).replace(microsecond=0)
                if clock_mode == "realtime"
                else _get_initial_world_time()
            )
            await self.hset_json(
                redis,
                TIME_KEY,
                {
                    "world_time": initial.isoformat(),
                    "tick_id": 0,
                    "day_phase": compute_day_phase(initial.hour),
                    "season": compute_season(initial.month),
                    "clock_multiplier": clock_mult,
                    "clock_mode": clock_mode,
                },
            )
            logger.info("time_evolution_initialized", world_time=initial.isoformat(), clock_mode=clock_mode)

    async def evolve(self, redis: Redis, tick_id: int, world_state: dict[str, Any]) -> dict[str, Any]:
        """推进虚拟时钟一个 Tick（支持 accelerated 加速推演与 realtime 1:1 现实陪伴同步）。"""
        clock_mode = (settings.world_clock_mode or "accelerated").strip().lower()
        if clock_mode == "realtime":
            new_time = datetime.now(WORLD_TIMEZONE).replace(microsecond=0)
            step_minutes = round(settings.world_tick_seconds / 60.0, 4)
            clock_multiplier = round(1.0 / 60.0, 6)
        else:
            state = await self.hgetall_json(redis, TIME_KEY)
            if state and state.get("world_time"):
                current = parse_world_time(state["world_time"]) or _get_initial_world_time()
            else:
                # 未初始化或字段损坏时回退到初始时间（可配置）
                current = _get_initial_world_time()

            # 推进 N 分钟（从配置读取，默认 10）
            step_minutes = settings.world_tick_minutes
            new_time = current + timedelta(minutes=step_minutes)
            clock_multiplier = round(step_minutes / max(settings.world_tick_seconds, 1), 6)

        day_phase = compute_day_phase(new_time.hour)
        season = compute_season(new_time.month)

        new_state = {
            "world_time": new_time.isoformat(),
            "tick_id": tick_id,
            "day_phase": day_phase,
            "season": season,
            # 时钟倍率随时间状态一起落 Redis，日记等按真实时间换算
            # 窗口的消费方读取同一快照，避免与幂等键口径错位
            "clock_multiplier": clock_multiplier,
            "clock_mode": clock_mode,
        }
        await self.hset_json(redis, TIME_KEY, new_state)

        logger.info(
            "time_advanced",
            tick_id=tick_id,
            world_time=new_time.isoformat(),
            day_phase=day_phase,
            season=season,
            step_minutes=step_minutes,
        )

        # 返回需要合并到 world:state 主哈希的摘要字段（透传 clock_multiplier 供事件驱动唤醒与实时模式一致）
        return {
            "current_time": new_time.isoformat(),
            "world_time": new_time.isoformat(),
            "day_phase": day_phase,
            "season": season,
            "tick_id": tick_id,
            "clock_multiplier": clock_multiplier,
            "clock_mode": clock_mode,
        }


def current_clock_pace() -> tuple[float, str]:
    """返回当前配置下的 (clock_multiplier, clock_mode) 规范快照，供时间重置与演化共用。"""
    clock_mode = (settings.world_clock_mode or "accelerated").strip().lower()
    if clock_mode == "realtime":
        return round(1.0 / 60.0, 6), "realtime"
    return round(settings.world_tick_minutes / max(settings.world_tick_seconds, 1), 6), "accelerated"


def get_clock_multiplier(state: dict[str, Any] | None) -> float:
    """从时间状态哈希读取时钟倍率（虚拟分钟/真实秒）；缺省按当前配置计算

    日记窗口换算必须使用与幂等键同一来源的倍率——配置热改后
    旧倍率窗口与新倍率键混用会重复或漏生成日记。
    """
    if state:
        raw = state.get("clock_multiplier")
        if raw is None:
            raw = state.get(b"clock_multiplier")  # type: ignore[call-overload]
        if raw is not None:
            try:
                text = raw.decode("utf-8") if isinstance(raw, bytes | bytearray) else str(raw)
                value = float(text.strip().strip('"'))
                if value > 0:
                    return value
            except (TypeError, ValueError):
                pass
    if (settings.world_clock_mode or "").strip().lower() == "realtime":
        return 1.0 / 60.0
    return settings.world_tick_minutes / max(settings.world_tick_seconds, 1)
