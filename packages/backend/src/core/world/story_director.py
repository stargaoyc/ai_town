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

STORY_STOCK_KEY_PREFIX = "world:story:stock:"
_STORY_STOCK_TTL_SECONDS = 3 * 86400

# 原子扣减限量活动库存：库存不足时拒绝扣减并返回 {-1, current}，成功返回 {remaining, 1}
_LUA_CONSUME_STORY_STOCK = """
local cur = tonumber(redis.call('GET', KEYS[1]))
if not cur then
  return {-2, 0}
end
local qty = tonumber(ARGV[1])
if cur < qty then
  return {-1, cur}
end
local left = redis.call('DECRBY', KEYS[1], qty)
return {left, 1}
"""

# 默认小镇微事件池（生活化、有轻量稀缺性与社交话题张力；含限量商品的事件自动绑定真实 Redis 库存）
DEFAULT_STORY_EVENTS: tuple[dict[str, Any], ...] = (
    {
        "id": "cafe_matcha_limited",
        "name": "咖啡店限定抹茶巴斯克",
        "description": "咖啡店推出限时限量供应的宇治抹茶巴斯克，每天限量 3 份，很快成了街坊话题。",
        "duration_days": 2,
        "scene": "cafe",
        "limited_item": {
            "item_id": "matcha_basque",
            "name": "限定宇治抹茶巴斯克",
            "category": "food",
            "base_price": 58,
            "daily_stock": 3,
            "description": "咖啡店限时限量供应的宇治抹茶巴斯克，先到先得。",
        },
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
        "limited_item": {
            "item_id": "popup_crepe",
            "name": "快闪手工可丽饼",
            "category": "food",
            "base_price": 38,
            "daily_stock": 5,
            "description": "商业街夜间快闪餐车限定供应的手工可丽饼。",
        },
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
        "limited_item": {
            "item_id": "seasonal_bento",
            "name": "季节限定便当",
            "category": "food",
            "base_price": 42,
            "daily_stock": 4,
            "description": "便利店每日限量上架的季节限定便当与热饮组合。",
        },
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
                    **(
                        {"limited_item": dict(item["limited_item"])}
                        if isinstance(item.get("limited_item"), dict)
                        else {}
                    ),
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
    payload: dict[str, Any] = {
        "id": event_id,
        "name": chosen["name"],
        "description": chosen.get("description", ""),
        "scene": chosen.get("scene", "plaza"),
        "source": "story_director",
        "start_date": today.isoformat(),
        "end_date": (today + timedelta(days=duration - 1)).isoformat(),
    }
    if isinstance(chosen.get("limited_item"), dict):
        payload["limited_item"] = dict(chosen["limited_item"])
    return event_id, payload


def story_stock_key(event_id: str) -> str:
    """限量微事件库存 Redis Key。"""
    return f"{STORY_STOCK_KEY_PREFIX}{event_id}"


async def init_story_event_stock(
    redis: Any | None,
    event_id: str,
    payload: dict[str, Any],
    *,
    force_reset: bool = False,
) -> int | None:
    """为携带 limited_item 的微事件初始化或按新虚拟日重置真实 Redis 限量库存计数器。"""
    if redis is None or not isinstance(payload, dict):
        return None
    limited = payload.get("limited_item")
    if not isinstance(limited, dict):
        return None
    daily_stock = max(1, int(limited.get("daily_stock", 3)))
    key = story_stock_key(event_id)
    if hasattr(redis, "set"):
        try:
            if force_reset:
                await redis.set(key, str(daily_stock), ex=_STORY_STOCK_TTL_SECONDS)
            else:
                await redis.set(key, str(daily_stock), ex=_STORY_STOCK_TTL_SECONDS, nx=True)
            return daily_stock
        except TypeError:
            # 兼容不接受 nx/ex 的轻量测试替身
            if force_reset:
                await redis.set(key, str(daily_stock))
                return daily_stock
            existing = await redis.get(key) if hasattr(redis, "get") else None
            if existing is None:
                await redis.set(key, str(daily_stock))
            return daily_stock
        except Exception as exc:
            logger.debug("story_stock_init_failed", event_id=event_id, error=str(exc))
    return None


async def get_story_event_stock(redis: Any | None, event_id: str, fallback: int | None = None) -> int | None:
    """读取限量微事件当前剩余库存；键缺失时返回 fallback。"""
    if redis is None or not hasattr(redis, "get"):
        return fallback
    try:
        raw = await redis.get(story_stock_key(event_id))
        if raw is None:
            return fallback
        text = (raw.decode("utf-8") if isinstance(raw, bytes | bytearray) else str(raw)).strip().strip('"')
        return max(0, int(text))
    except Exception:
        return fallback


async def try_consume_story_stock(redis: Any | None, event_id: str, quantity: int = 1) -> tuple[bool, int]:
    """原子扣减限量微事件库存，返回 `(是否成功, 扣减后剩余库存)`。"""
    if quantity <= 0:
        return False, 0
    if redis is None:
        return False, 0
    key = story_stock_key(event_id)
    if hasattr(redis, "eval"):
        try:
            res = await redis.eval(_LUA_CONSUME_STORY_STOCK, 1, key, int(quantity))
            if isinstance(res, list | tuple) and len(res) >= 2:
                status_or_left = int(res[0])
                ok_or_cur = int(res[1])
                if status_or_left >= 0 and ok_or_cur == 1:
                    return True, status_or_left
                return False, max(0, ok_or_cur)
        except Exception as exc:
            logger.debug("story_stock_lua_failed", event_id=event_id, error=str(exc))
            return False, 0
    # 轻量测试替身回退（无 eval）
    if hasattr(redis, "get") and hasattr(redis, "set"):
        raw = await redis.get(key)
        if raw is None:
            return False, 0
        raw_text = (raw.decode("utf-8") if isinstance(raw, bytes | bytearray) else str(raw)).strip().strip('"')
        try:
            cur = max(0, int(raw_text))
        except (TypeError, ValueError):
            return False, 0
        if cur < quantity:
            return False, cur
        left = cur - quantity
        await redis.set(key, str(left))
        return True, left
    return False, 0


# 原子补偿归还限量库存（仅当键仍存在时回加，防过期事件复活）
_LUA_RESTORE_STORY_STOCK = """
local cur = tonumber(redis.call('GET', KEYS[1]))
if not cur then
  return -2
end
local qty = tonumber(ARGV[1])
return redis.call('INCRBY', KEYS[1], qty)
"""


async def restore_story_stock(redis: Any | None, event_id: str, quantity: int = 1) -> int | None:
    """补偿回退已扣减的限量微事件库存（仅当主 PG 事务回滚或失锁中止时调用）。"""
    if quantity <= 0 or redis is None or not event_id:
        return None
    key = story_stock_key(event_id)
    if hasattr(redis, "eval"):
        try:
            res = await redis.eval(_LUA_RESTORE_STORY_STOCK, 1, key, int(quantity))
            val = int(res)
            return val if val >= 0 else None
        except Exception as exc:
            logger.debug("story_stock_restore_lua_failed", event_id=event_id, error=str(exc))
            return None
    if hasattr(redis, "get") and hasattr(redis, "set"):
        raw = await redis.get(key)
        if raw is None:
            return None
        raw_text = (raw.decode("utf-8") if isinstance(raw, bytes | bytearray) else str(raw)).strip().strip('"')
        try:
            cur = max(0, int(raw_text))
        except (TypeError, ValueError):
            return None
        restored = cur + int(quantity)
        await redis.set(key, str(restored))
        return restored
    return None
