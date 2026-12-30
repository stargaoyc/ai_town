"""人类活跃度追踪与空闲自动降频（Idle Auto-Pause / Eco Mode）。

当配置 `IDLE_AUTOPAUSE_MINUTES > 0` 且在窗口内无任何 Web/WS/OneBot 人类交互且无在线 WS 连接时，
角色调度循环自动切换至 Eco 降频模式以大幅削减个人自托管场景的空转 LLM 费用；
任意人类请求到达即立刻刷新活跃时间戳并瞬时唤醒。
"""

from __future__ import annotations

import time
from typing import Any

from structlog import get_logger

from src.config import settings

logger = get_logger(__name__)

LAST_HUMAN_ACTIVITY_KEY = "town:last_human_activity_ts"
_THROTTLE_SECONDS = 10.0
_last_touch_monotonic: float = 0.0


async def record_human_activity(redis: Any | None, *, force: bool = False) -> None:
    """记录最近一次人类交互时间戳（内置 10 秒进程内节流，零热路径压力）。"""
    global _last_touch_monotonic
    if redis is None:
        return
    now_mono = time.monotonic()
    if not force and _last_touch_monotonic > 0.0 and (now_mono - _last_touch_monotonic) < _THROTTLE_SECONDS:
        return
    try:
        await redis.set(LAST_HUMAN_ACTIVITY_KEY, str(time.time()))
        _last_touch_monotonic = now_mono
    except Exception as exc:
        logger.debug("human_activity_record_failed", error=str(exc))


async def is_town_idle(redis: Any | None, ws_manager: Any | None = None) -> bool:
    """判断当前小镇是否满足空闲降频条件。

    条件（同时满足）：
    1. settings.idle_autopause_minutes > 0（默认 0 禁用，不改变既有行为）；
    2. 当前无活跃 WebSocket 聊天连接；
    3. Redis 中记录的最近人类交互距今超过 idle_autopause_minutes 分钟（无记录时亦视为空闲）。
    """
    threshold_minutes = settings.idle_autopause_minutes
    if threshold_minutes <= 0:
        return False

    if ws_manager is not None:
        try:
            active_ws = await ws_manager.get_connection_count()
            if active_ws > 0:
                return False
        except Exception as exc:
            logger.debug("idle_monitor_ws_count_failed", error=str(exc))

    if redis is None:
        return False

    try:
        raw = await redis.get(LAST_HUMAN_ACTIVITY_KEY)
    except Exception:
        return False

    if not raw:
        return True

    try:
        text = (raw.decode("utf-8") if isinstance(raw, bytes | bytearray) else str(raw)).strip().strip('"')
        last_ts = float(text)
    except (TypeError, ValueError):
        return False

    return (time.time() - last_ts) >= threshold_minutes * 60.0
