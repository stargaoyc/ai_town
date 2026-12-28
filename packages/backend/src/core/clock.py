"""虚拟世界时钟与动作耗时换算。

所有需要解析 world_time、计算动作截止时刻或判断动作是否进行中的模块统一调用本模块，
确保虚拟时间语义与时区口径在全系统一致。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

from src.config import settings

# 虚拟世界默认墙钟时区（与容器 TZ=Asia/Shanghai 对齐）
WORLD_TIMEZONE = timezone(timedelta(hours=8))
_DEFAULT_WORLD_HOUR = 8


def parse_world_time(raw: Any) -> datetime | None:
    """解析 world_time 为带时区的 datetime；支持 ISO 8601 与 JSON 字符串包裹。"""
    if raw is None:
        return None
    text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
    text = text.strip()
    if not text:
        return None
    if text.startswith('"') and text.endswith('"'):
        try:
            unwrapped = json.loads(text)
            if isinstance(unwrapped, str):
                text = unwrapped.strip()
        except (json.JSONDecodeError, TypeError):
            pass
    try:
        dt = datetime.fromisoformat(text)
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=WORLD_TIMEZONE)
    return dt


def parse_world_hour(raw: Any) -> int | None:
    """解析虚拟小时，兼容 ISO datetime 与纯 HH:MM 格式。"""
    dt = parse_world_time(raw)
    if dt is not None:
        return dt.hour
    if raw is None:
        return None
    text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
    text = text.strip()
    if not text:
        return None
    time_part = text.replace("T", " ").split()[-1]
    if ":" not in time_part:
        return None
    try:
        hour = int(time_part.split(":")[0])
        return hour if 0 <= hour <= 23 else None
    except (IndexError, ValueError):
        return None


def world_hour(world: dict[Any, Any], fallback: int = _DEFAULT_WORLD_HOUR) -> int:
    """从 world:state 哈希读取当前虚拟小时；缺失或非法时返回 fallback。"""
    raw = world.get("world_time")
    if raw is None:
        raw = world.get(b"world_time")
    parsed = parse_world_hour(raw)
    return parsed if parsed is not None else fallback


def world_time_from_state(world: dict[Any, Any]) -> datetime | None:
    """从 world:state 哈希解析当前虚拟时间。"""
    raw = world.get("world_time")
    if raw is None:
        raw = world.get(b"world_time")
    return parse_world_time(raw)


def virtual_minutes_to_real_seconds(
    virtual_minutes: float,
    clock_multiplier: float | None = None,
) -> float:
    """将虚拟分钟换算为真实秒数（clock_multiplier 单位：虚拟分钟 / 真实秒）。"""
    if virtual_minutes <= 0:
        return 0.0
    rate = clock_multiplier
    if rate is None or rate <= 0:
        if (settings.world_clock_mode or "").strip().lower() == "realtime":
            rate = 1.0 / 60.0
        else:
            rate = settings.world_tick_minutes / max(settings.world_tick_seconds, 1)
    return virtual_minutes / rate


def compute_action_end_time(world_now: datetime, duration_minutes: int) -> datetime:
    """在虚拟时间轴上计算动作结束时刻。"""
    if world_now.tzinfo is None:
        world_now = world_now.replace(tzinfo=WORLD_TIMEZONE)
    return world_now + timedelta(minutes=max(1, duration_minutes))


def is_action_active(current_action: dict[str, Any] | None, world_now: datetime | None) -> bool:
    """判断角色当前动作在给定虚拟时刻下是否仍在进行中。"""
    if not current_action or world_now is None:
        return False
    # 兼容旧格式（仅 end_time）与显式 virtual_end_time
    raw_end = current_action.get("virtual_end_time") or current_action.get("end_time")
    end_dt = parse_world_time(raw_end)
    if end_dt is None:
        return False
    if world_now.tzinfo is None:
        world_now = world_now.replace(tzinfo=WORLD_TIMEZONE)
    return world_now < end_dt


def format_memory_time_tag(ts: Any, *, include_time: bool = False) -> str:
    """将记忆时间戳格式化为紧凑日期前缀（如 `[2026-12-24] ` 或 `[12-24 14:30] `），防止长程记忆时间线扁平化。

    时间戳缺失或无法解析时返回空串，保持向后兼容。
    """
    if ts is None:
        return ""
    if isinstance(ts, datetime):
        dt: datetime | None = ts if ts.tzinfo is not None else ts.replace(tzinfo=WORLD_TIMEZONE)
    else:
        dt = parse_world_time(ts)
    if dt is None:
        return ""
    local_dt = dt.astimezone(WORLD_TIMEZONE)
    return f"[{local_dt:%m-%d %H:%M}] " if include_time else f"[{local_dt:%Y-%m-%d}] "
