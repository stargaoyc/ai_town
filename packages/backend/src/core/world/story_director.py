"""轻量小镇故事导演（Story Director）。

解决长期运行下纯日常循环的“同质化熵增”问题：
- 零额外 LLM 调用，纯确定性按虚拟日周期从微事件池挑选贴合小镇生活的动态事件；
- 优先加载当前 World Pack 下的 `story_events.yaml`，缺省使用内置 10 个日常微事件池；
- 由 EventEvolution 在无活跃节日且满足冷却周期时派发，持续 1-2 虚拟日后自动收束。
"""

from __future__ import annotations

import hashlib
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import yaml
from structlog import get_logger

from src.actions.world_pack import resolve_world_pack_paths

logger = get_logger(__name__)

# 默认小镇微事件池（生活化、有轻量稀缺性与社交话题张力）
DEFAULT_STORY_EVENTS: tuple[dict[str, Any], ...] = (
    {
        "id": "cafe_matcha_limited",
        "name": "咖啡店限定抹茶巴斯克",
        "description": "咖啡店推出限时不限量供应的宇治抹茶巴斯克，每天限量 3 份，很快成了街坊话题。",
        "duration_days": 2,
        "scene": "cafe",
    },
    {
        "id": "bookstore_mystery_letter",
        "name": "书店旧书漂流角",
        "description": "书店新辟了二手旧书漂流角，有人在一本旧诗集里发现了夹着的未寄出明信片。",
        "duration_days": 2,
        "scene": "bookstore",
    },
    {
        "id": "plaza_flea_market",
        "name": "中央广场手作跳蚤市集",
        "description": "居民们在中央广场摆起了手作小物与二手好物摊位，热闹非凡。",
        "duration_days": 1,
        "scene": "plaza",
    },
    {
        "id": "coast_sunset_guitar",
        "name": "海岸黄昏露天弹唱",
        "description": "傍晚海岸边有人架起了原声吉他即兴弹唱，海风和旋律吸引了不少散步的居民。",
        "duration_days": 1,
        "scene": "coast",
    },
    {
        "id": "library_night_reading",
        "name": "图书馆主题共读周",
        "description": "图书馆开放了「城市与海」主题书展，并鼓励居民留下读书便签互相推荐。",
        "duration_days": 2,
        "scene": "library",
    },
    {
        "id": "shrine_wind_chimes",
        "name": "神社风铃祈愿廊",
        "description": "神社檐下挂满玻璃风铃，微风拂过清脆作响，大家纷纷去写下近期心愿签。",
        "duration_days": 2,
        "scene": "shrine",
    },
    {
        "id": "park_morning_jog",
        "name": "公园晨跑打卡挑战",
        "description": "公园发起了轻运动晨跑与拉伸打卡，早起的居民们互相加油打气。",
        "duration_days": 2,
        "scene": "park",
    },
    {
        "id": "shopping_bakery_pop_up",
        "name": "商业街夜间甜品快闪摊",
        "description": "商业街转角出现了一辆香气四溢的手工可丽饼快闪餐车，吸引了晚归的人。",
        "duration_days": 1,
        "scene": "shopping_street",
    },
    {
        "id": "forest_firefly_trail",
        "name": "森林萤火虫小径",
        "description": "森林溪畔夜间出现了点点萤火，安静而治愈，不少人约着结伴去散步。",
        "duration_days": 2,
        "scene": "forest",
    },
    {
        "id": "convenience_new_bento",
        "name": "便利店季节新品试吃",
        "description": "便利店上架了限定季节便当与热饮组合，大家都在讨论哪款最好吃。",
        "duration_days": 1,
        "scene": "convenience_store",
    },
)


def load_story_event_pool(path: Path | None = None) -> list[dict[str, Any]]:
    """加载 Story Director 事件池：优先 World Pack `story_events.yaml`，否则回退内置池。"""
    candidate = path
    if candidate is None:
        try:
            pack_path = resolve_world_pack_paths().root / "story_events.yaml"
            if pack_path.is_file():
                candidate = pack_path
        except FileNotFoundError:
            candidate = None

    if candidate is not None and candidate.is_file():
        try:
            raw = yaml.safe_load(candidate.read_text(encoding="utf-8")) or {}
            items = raw.get("story_events") or raw.get("events") or []
            parsed = [
                {
                    "id": str(item["id"]),
                    "name": str(item["name"]),
                    "description": str(item.get("description") or ""),
                    "duration_days": max(1, min(7, int(item.get("duration_days", 1)))),
                    "scene": str(item.get("scene") or "plaza"),
                }
                for item in items
                if isinstance(item, dict) and item.get("id") and item.get("name")
            ]
            if parsed:
                return parsed
        except Exception as exc:
            logger.warning("story_events_yaml_load_failed_fallback", path=str(candidate), error=str(exc))

    return [dict(item) for item in DEFAULT_STORY_EVENTS]


def select_story_event_for_day(
    today: date,
    *,
    active_events: dict[str, Any],
    interval_days: int = 2,
    pool: list[dict[str, Any]] | None = None,
) -> tuple[str, dict[str, Any]] | None:
    """按虚拟日期确定性挑选一条 Story Director 微事件。

    仅在满足以下条件时触发：
    1. 当前没有任何活跃事件（避免与节日或其他微事件重叠刷屏）；
    2. `today.toordinal() % interval_days == 0`；
    3. 事件池非空。
    """
    if active_events or interval_days <= 0:
        return None
    if today.toordinal() % interval_days != 0:
        return None

    candidates = pool if pool is not None else load_story_event_pool()
    if not candidates:
        return None

    digest = hashlib.blake2b(today.isoformat().encode("utf-8"), digest_size=4).digest()
    idx = int.from_bytes(digest, "big") % len(candidates)
    chosen = candidates[idx]
    duration = max(1, int(chosen.get("duration_days", 1)))
    event_id = f"story-{today.isoformat()}-{chosen['id']}"
    payload = {
        "id": event_id,
        "name": chosen["name"],
        "description": chosen.get("description", ""),
        "scene": chosen.get("scene", "plaza"),
        "source": "story_director",
        "start_date": today.isoformat(),
        "end_date": (today + timedelta(days=duration - 1)).isoformat(),
    }
    return event_id, payload
