"""商店工具模块 - 角色商店购买模拟

从 MCP Server 迁移为直接工具调用，消除 HTTP/SSE 网络开销。
所有函数签名与返回结构保持不变，仅移除 FastMCP 依赖。

设计：
- 无状态：每次调用由 caller 传入角色当前 money + inventory
- 商店目录内置（可由配置文件覆盖）
- 校验事务可行性，返回 deltas 由 caller 应用到 character_states
- 价格可配置随机浮动（模拟市场波动）

返回结构：
    {
        "success": bool,
        "action": "buy" | "sell",
        "item_id": str,
        "quantity": int,
        "unit_price": int,
        "total_price": int,
        "money_delta": int,           # 负为支出，正为收入
        "inventory_delta": dict,       # {item_id: quantity_change}
        "error": str | None,
    }

caller（Action executor）拿到结果后：
    new_money = current_money + money_delta
    new_inventory = merge(current_inventory, inventory_delta)
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import structlog
from pydantic import BaseModel, Field

from src.core.world.evolutions.event_evolution import EVENTS_KEY
from src.core.world.evolutions.resource_evolution import RESOURCES_KEY
from src.core.world.story_director import (
    get_story_event_stock,
    init_story_event_stock,
    try_consume_story_stock,
)
from src.runtime import get_redis

logger = structlog.get_logger()

# 商店品类与 ResourceEvolution 宏观资源键的映射，使世界供需波动联动商店零售价
_CATEGORY_TO_RESOURCE_KEY: dict[str, str] = {
    "food": "food",
    "drink": "coffee",
    "book": "book",
    "medicine": "energy",
}


# ============================================================
# 商店目录数据模型
# ============================================================


class ShopItem(BaseModel):
    """商店商品定义"""

    item_id: str = Field(description="商品唯一标识")
    name: str = Field(description="商品显示名")
    category: str = Field(description="分类：food/drink/book/toy/medicine/clothing/other")
    base_price: int = Field(ge=0, description="基准价格（金币）")
    description: str = Field(default="", description="商品描述")
    sellable: bool = Field(default=True, description="是否允许角色反向出售给商店")
    stackable: bool = Field(default=True, description="是否可堆叠")
    # 出售给商店的折价率（角色卖出价为买入价的百分比）
    sell_back_ratio: float = Field(default=0.5, ge=0.0, le=1.0)


# 默认商店目录（24 件商品覆盖主要品类）
# 生产环境可通过 YAML 配置文件覆盖
DEFAULT_CATALOG: list[ShopItem] = [
    # 食物
    ShopItem(
        item_id="bread", name="面包", category="food", base_price=15, description="新鲜出炉的面包，恢复 20 饱腹度"
    ),
    ShopItem(item_id="rice_ball", name="饭团", category="food", base_price=20, description="海苔饭团，恢复 25 饱腹度"),
    ShopItem(
        item_id="cake", name="蛋糕", category="food", base_price=50, description="草莓蛋糕，恢复 40 饱腹度并提升情绪"
    ),
    ShopItem(item_id="bento", name="便当", category="food", base_price=35, description="精致便当，恢复 35 饱腹度"),
    # 饮料
    ShopItem(item_id="water", name="矿泉水", category="drink", base_price=10, description="解渴，无特殊效果"),
    ShopItem(item_id="coffee", name="咖啡", category="drink", base_price=25, description="恢复 15 精力"),
    ShopItem(item_id="juice", name="果汁", category="drink", base_price=18, description="恢复 10 精力并小幅提升情绪"),
    ShopItem(item_id="tea", name="茶", category="drink", base_price=15, description="温和恢复 8 精力"),
    # 书籍
    ShopItem(item_id="novel", name="小说", category="book", base_price=45, description="阅读可提升情绪与社交能量"),
    ShopItem(
        item_id="textbook",
        name="教科书",
        category="book",
        base_price=80,
        description="学习用，长时间阅读恢复较多社交能量",
    ),
    ShopItem(item_id="comic", name="漫画", category="book", base_price=30, description="轻松阅读，大幅提升情绪"),
    # 玩具
    ShopItem(item_id="puzzle", name="拼图", category="toy", base_price=40, description="休闲益智，小幅恢复精力"),
    ShopItem(item_id="plush_toy", name="毛绒玩具", category="toy", base_price=60, description="提升情绪，可送礼"),
    # 药品
    ShopItem(item_id="medicine", name="感冒药", category="medicine", base_price=70, description="治疗疾病状态"),
    ShopItem(
        item_id="vitamin", name="维生素", category="medicine", base_price=35, description="提升体力上限 5（持续 1 天）"
    ),
    ShopItem(item_id="bandage", name="创可贴", category="medicine", base_price=12, description="处理小伤口"),
    # 服装
    ShopItem(item_id="tshirt", name="T恤", category="clothing", base_price=55, description="基础服装，无特殊效果"),
    ShopItem(item_id="dress", name="连衣裙", category="clothing", base_price=120, description="提升情绪与自信"),
    ShopItem(item_id="hat", name="帽子", category="clothing", base_price=38, description="装饰用，小幅提升情绪"),
    # 其他
    ShopItem(item_id="flower", name="花束", category="other", base_price=45, description="可送礼，大幅提升对方好感"),
    ShopItem(item_id="gift_box", name="礼物盒", category="other", base_price=100, description="通用礼物，提升对方好感"),
    ShopItem(
        item_id="phone_charger", name="手机充电器", category="other", base_price=28, description="恢复手机电量 30"
    ),
    ShopItem(item_id="umbrella", name="雨伞", category="other", base_price=42, description="下雨天必备"),
    ShopItem(item_id="notebook", name="笔记本", category="other", base_price=22, description="记录用，无特殊效果"),
    ShopItem(item_id="pen", name="钢笔", category="other", base_price=35, description="书写工具"),
]


# 价格浮动范围（基于 base_price 的 ±10% 随机浮动）
PRICE_FLOAT_RATIO = 0.10


def _get_catalog_dict() -> dict[str, ShopItem]:
    """获取商品 ID → ShopItem 映射"""
    return {item.item_id: item for item in DEFAULT_CATALOG}


async def _load_market_resources() -> dict[str, dict[str, Any]]:
    """从 Redis `world:state:resources` 读取宏观供需价格与库存快照。"""
    redis = get_redis()
    if redis is None:
        return {}
    try:
        raw_map = await redis.hgetall(RESOURCES_KEY)
    except Exception:
        return {}
    resources: dict[str, dict[str, Any]] = {}
    for key, raw in (raw_map or {}).items():
        k = key.decode("utf-8") if isinstance(key, bytes | bytearray) else str(key)
        try:
            text = raw.decode("utf-8") if isinstance(raw, bytes | bytearray) else str(raw)
            data = json.loads(text)
            if isinstance(data, dict):
                resources[k] = data
        except (ValueError, TypeError, json.JSONDecodeError):
            continue
    return resources


def _multipliers_from_resources(resources: dict[str, dict[str, Any]]) -> dict[str, float]:
    """从已加载的资源快照提取宏观供需价格倍率（price / base_price）。"""
    multipliers: dict[str, float] = {}
    for k, data in resources.items():
        try:
            base_price = float(data.get("base_price") or 0)
            price = float(data.get("price") or 0)
            if base_price > 0 and price > 0:
                multipliers[k] = max(0.5, min(2.0, price / base_price))
        except (ValueError, TypeError):
            continue
    return multipliers


async def _load_market_multipliers() -> dict[str, float]:
    """从 Redis `world:state:resources` 读取宏观供需价格倍率（price / base_price）。"""
    return _multipliers_from_resources(await _load_market_resources())


def _resource_key_for_item(item: ShopItem, resources: dict[str, dict[str, Any]]) -> str | None:
    if item.item_id in resources:
        return item.item_id
    res_key = _CATEGORY_TO_RESOURCE_KEY.get(item.category)
    if res_key and res_key in resources:
        return res_key
    return None


# 原子校验并扣减常规世界资源库存（防并发购买超卖与 HGET/HSET 丢失更新）
# 返回: {remaining, 1} 成功 | {-1, current} 库存不足 | {-2, 0} 未追踪库存（放行）
_LUA_DEDUCT_MARKET_STOCK = """
local raw = redis.call('HGET', KEYS[1], ARGV[1])
if not raw then
  return {-2, 0}
end
local ok, data = pcall(cjson.decode, raw)
if not ok or type(data) ~= 'table' or data['inventory'] == nil then
  return {-2, 0}
end
local cur = math.max(0, math.floor(tonumber(data['inventory']) or 0))
local qty = math.floor(tonumber(ARGV[2]) or 0)
if cur < qty then
  return {-1, cur}
end
local left = cur - qty
data['inventory'] = left
redis.call('HSET', KEYS[1], ARGV[1], cjson.encode(data))
return {left, 1}
"""


# 原子归还常规世界资源库存（PG 事务回滚或 Tick 失锁中止时补偿）
_LUA_RESTORE_MARKET_STOCK = """
local raw = redis.call('HGET', KEYS[1], ARGV[1])
if not raw then
  return -1
end
local ok, data = pcall(cjson.decode, raw)
if not ok or type(data) ~= 'table' or data['inventory'] == nil then
  return -1
end
local cur = math.max(0, math.floor(tonumber(data['inventory']) or 0))
local qty = math.max(0, math.floor(tonumber(ARGV[2]) or 0))
local restored = cur + qty
data['inventory'] = restored
redis.call('HSET', KEYS[1], ARGV[1], cjson.encode(data))
return restored
"""


async def restore_market_resource_inventory(resource_key: str, quantity: int) -> int | None:
    """原子归还 `world:state:resources` 预扣库存（事务回滚/失锁补偿用）。"""
    if quantity <= 0 or not resource_key:
        return None
    redis = get_redis()
    if redis is None:
        return None
    if hasattr(redis, "eval"):
        try:
            res = await redis.eval(_LUA_RESTORE_MARKET_STOCK, 1, RESOURCES_KEY, resource_key, int(quantity))
            val = int(res)
            return val if val >= 0 else None
        except Exception as exc:
            logger.debug("market_stock_restore_lua_fallback", resource_key=resource_key, error=str(exc))
    if not hasattr(redis, "hget") or not hasattr(redis, "hset"):
        return None
    try:
        raw = await redis.hget(RESOURCES_KEY, resource_key)
        if not raw:
            return None
        text = raw.decode("utf-8") if isinstance(raw, bytes | bytearray) else str(raw)
        data = json.loads(text)
        if not isinstance(data, dict) or data.get("inventory") is None:
            return None
        restored = max(0, int(data["inventory"])) + int(quantity)
        data["inventory"] = restored
        await redis.hset(RESOURCES_KEY, resource_key, json.dumps(data, ensure_ascii=False))
        return restored
    except Exception:
        return None


async def _try_deduct_market_resource_inventory(resource_key: str, quantity: int) -> tuple[bool, int | None]:
    """原子校验并扣减 `world:state:resources` 对应库存。

    返回 `(是否允许购买, 扣减后剩余库存或不足时的当前库存)`；未追踪库存时返回 `(True, None)`。
    """
    redis = get_redis()
    if redis is None:
        return True, None
    if hasattr(redis, "eval"):
        try:
            res = await redis.eval(_LUA_DEDUCT_MARKET_STOCK, 1, RESOURCES_KEY, resource_key, int(quantity))
            if isinstance(res, list | tuple) and len(res) >= 2:
                status_or_left = int(res[0])
                flag_or_cur = int(res[1])
                if status_or_left == -2:
                    return True, None
                if status_or_left >= 0 and flag_or_cur == 1:
                    return True, status_or_left
                return False, max(0, flag_or_cur)
        except Exception as exc:
            logger.debug("market_stock_lua_fallback", resource_key=resource_key, error=str(exc))
    if not hasattr(redis, "hget") or not hasattr(redis, "hset"):
        return True, None
    try:
        raw = await redis.hget(RESOURCES_KEY, resource_key)
        if not raw:
            return True, None
        text = raw.decode("utf-8") if isinstance(raw, bytes | bytearray) else str(raw)
        data = json.loads(text)
        if not isinstance(data, dict) or data.get("inventory") is None:
            return True, None
        cur = max(0, int(data["inventory"]))
        if cur < quantity:
            return False, cur
        left = cur - quantity
        data["inventory"] = left
        await redis.hset(RESOURCES_KEY, resource_key, json.dumps(data, ensure_ascii=False))
        return True, left
    except Exception:
        return True, None


async def _load_active_limited_items() -> dict[str, tuple[str, ShopItem, int]]:
    """加载当前进行中 Story Director 限量微事件商品：`item_id -> (event_id, ShopItem, remaining_stock)`。"""
    redis = get_redis()
    if redis is None or not hasattr(redis, "hgetall"):
        return {}
    try:
        raw_events = await redis.hgetall(EVENTS_KEY)
    except Exception:
        return {}
    result: dict[str, tuple[str, ShopItem, int]] = {}
    for raw_eid, raw_ev in (raw_events or {}).items():
        eid = raw_eid.decode("utf-8") if isinstance(raw_eid, bytes | bytearray) else str(raw_eid)
        try:
            text = raw_ev.decode("utf-8") if isinstance(raw_ev, bytes | bytearray) else str(raw_ev)
            ev = json.loads(text)
        except (ValueError, TypeError, json.JSONDecodeError):
            continue
        if not isinstance(ev, dict):
            continue
        lim = ev.get("limited_item")
        if not isinstance(lim, dict) or not lim.get("item_id") or not lim.get("name"):
            continue
        daily_stock = max(1, int(lim.get("daily_stock", 3)))
        remaining = await get_story_event_stock(redis, eid, fallback=None)
        if remaining is None:
            await init_story_event_stock(redis, eid, ev)
            remaining = await get_story_event_stock(redis, eid, fallback=daily_stock)
        item = ShopItem(
            item_id=str(lim["item_id"]),
            name=str(lim["name"]),
            category=str(lim.get("category") or "food"),
            base_price=max(1, int(lim.get("base_price", 50))),
            description=str(lim.get("description") or ev.get("description") or ""),
            sellable=False,
        )
        result[item.item_id] = (eid, item, max(0, int(remaining if remaining is not None else daily_stock)))
    return result


def _compute_current_price(item: ShopItem, market_multipliers: dict[str, float] | None = None) -> int:
    """计算当前售价：结合当日确定性浮动与 ResourceEvolution 宏观供需倍率。"""
    today_seed = datetime.now(UTC).timetuple().tm_yday
    item_hash = sum(ord(c) for c in item.item_id)
    float_factor = 1.0 + (((today_seed + item_hash) % 100) / 100.0 - 0.5) * 2 * PRICE_FLOAT_RATIO
    market_factor = 1.0
    if market_multipliers:
        res_key = _CATEGORY_TO_RESOURCE_KEY.get(item.category)
        if item.item_id in market_multipliers:
            market_factor = market_multipliers[item.item_id]
        elif res_key and res_key in market_multipliers:
            market_factor = market_multipliers[res_key]
    return max(1, int(round(item.base_price * float_factor * market_factor)))


# ============================================================
# 工具函数
# ============================================================


async def list_items(category: str | None = None) -> dict[str, Any]:
    """列出商店所有商品（可按分类过滤）

    Args:
        category: 可选分类过滤（food/drink/book/toy/medicine/clothing/other）

    Returns:
        {
            "items": [
                {
                    "item_id": str,
                    "name": str,
                    "category": str,
                    "current_price": int,
                    "base_price": int,
                    "description": str,
                    "sellable": bool,
                }
            ],
            "total": int,
        }
    """
    market_resources = await _load_market_resources()
    market_multipliers = _multipliers_from_resources(market_resources)
    limited_items = await _load_active_limited_items()
    items = []
    for item in DEFAULT_CATALOG:
        if category and item.category != category:
            continue
        current_price = _compute_current_price(item, market_multipliers)
        res_key = _resource_key_for_item(item, market_resources)
        stock_val = (
            int(market_resources[res_key]["inventory"])
            if res_key and market_resources[res_key].get("inventory") is not None
            else None
        )
        entry: dict[str, Any] = {
            "item_id": item.item_id,
            "name": item.name,
            "category": item.category,
            "current_price": current_price,
            "base_price": item.base_price,
            "description": item.description,
            "sellable": item.sellable,
        }
        if stock_val is not None:
            entry["stock"] = max(0, stock_val)
        items.append(entry)

    for _event_id, lim_item, remaining in limited_items.values():
        if category and lim_item.category != category:
            continue
        items.append(
            {
                "item_id": lim_item.item_id,
                "name": lim_item.name,
                "category": lim_item.category,
                "current_price": lim_item.base_price,
                "base_price": lim_item.base_price,
                "description": f"{lim_item.description}（今日限量剩余 {remaining} 份）",
                "sellable": False,
                "is_limited": True,
                "stock": remaining,
            }
        )

    logger.info(
        "list_items_called",
        category=category,
        returned=len(items),
    )

    return {
        "items": items,
        "total": len(items),
    }


async def get_item_details(item_id: str) -> dict[str, Any]:
    """查询单个商品详情

    Args:
        item_id: 商品 ID

    Returns:
        商品完整信息，不存在返回 error
    """
    catalog = _get_catalog_dict()
    item = catalog.get(item_id)
    limited_items = await _load_active_limited_items()
    if item is None and item_id in limited_items:
        _event_id, lim_item, remaining = limited_items[item_id]
        return {
            "success": True,
            "error": None,
            "item": {
                "item_id": lim_item.item_id,
                "name": lim_item.name,
                "category": lim_item.category,
                "current_price": lim_item.base_price,
                "base_price": lim_item.base_price,
                "sell_price": 0,
                "description": lim_item.description,
                "sellable": False,
                "stackable": True,
                "sell_back_ratio": 0.0,
                "is_limited": True,
                "stock": remaining,
            },
        }
    if item is None:
        return {
            "success": False,
            "error": f"Item not found: {item_id}",
            "item": None,
        }

    market_resources = await _load_market_resources()
    market_multipliers = _multipliers_from_resources(market_resources)
    current_price = _compute_current_price(item, market_multipliers)
    sell_price = int(current_price * item.sell_back_ratio) if item.sellable else 0
    res_key = _resource_key_for_item(item, market_resources)
    stock_val = (
        max(0, int(market_resources[res_key]["inventory"]))
        if res_key and market_resources[res_key].get("inventory") is not None
        else None
    )

    item_out: dict[str, Any] = {
        "item_id": item.item_id,
        "name": item.name,
        "category": item.category,
        "current_price": current_price,
        "base_price": item.base_price,
        "sell_price": sell_price,
        "description": item.description,
        "sellable": item.sellable,
        "stackable": item.stackable,
        "sell_back_ratio": item.sell_back_ratio,
    }
    if stock_val is not None:
        item_out["stock"] = stock_val

    return {
        "success": True,
        "error": None,
        "item": item_out,
    }


async def buy_item(
    item_id: str,
    quantity: int,
    current_money: int,
    current_inventory: dict[str, int] | None = None,
) -> dict[str, Any]:
    """模拟购买商品事务

    校验：商品存在、数量合法、金钱充足
    返回 deltas 由 caller 应用到 character_states

    Args:
        item_id: 商品 ID
        quantity: 购买数量（>=1）
        current_money: 角色当前金钱（caller 从 character_states.money 传入）
        current_inventory: 角色当前库存（caller 从 character_states.inventory 传入）

    Returns:
        {
            "success": bool,
            "action": "buy",
            "item_id": str,
            "item_name": str,
            "quantity": int,
            "unit_price": int,
            "total_price": int,
            "money_delta": int,           # 负数（支出）
            "inventory_delta": dict,       # {item_id: +quantity}
            "new_money": int,              # 预期新金钱（供 caller 校验）
            "error": str | None,
        }
    """
    current_inventory = current_inventory or {}

    # 校验数量
    if quantity < 1:
        return _error_result("buy", item_id, quantity, "Quantity must be >= 1")

    if quantity > 99:
        return _error_result("buy", item_id, quantity, "Quantity exceeds limit (99)")

    # 校验商品存在（支持常规目录 + 当前进行中的 Story Director 限量微事件商品）
    catalog = _get_catalog_dict()
    item = catalog.get(item_id)
    limited_entry: tuple[str, ShopItem, int] | None = None
    if item is None:
        limited_items = await _load_active_limited_items()
        limited_entry = limited_items.get(item_id)
        if limited_entry is not None:
            item = limited_entry[1]
    if item is None:
        return _error_result("buy", item_id, quantity, f"Item not found: {item_id}")

    # 计算总价（限量商品按活动定价，常规商品复用已加载的 ResourceEvolution 宏观供需倍率，避免重复读 Redis）
    market_resources = await _load_market_resources()
    if limited_entry is not None:
        unit_price = item.base_price
    else:
        market_multipliers = _multipliers_from_resources(market_resources)
        unit_price = _compute_current_price(item, market_multipliers)
    total_price = unit_price * quantity

    # 校验金钱
    if current_money < total_price:
        return _error_result(
            "buy",
            item_id,
            quantity,
            f"Insufficient money: have {current_money}, need {total_price}",
            unit_price=unit_price,
        )

    # 稀缺性校验与扣减：限量活动商品走 Redis Lua 原子计数；常规商品在世界资源追踪库存时校验并扣减
    remaining_stock: int | None = None
    deducted_market_resource_key: str | None = None
    if limited_entry is not None:
        event_id = limited_entry[0]
        ok, left = await try_consume_story_stock(get_redis(), event_id, quantity)
        if not ok:
            if left <= 0:
                msg = f"今日限量「{item.name}」已售罄"
            else:
                msg = f"今日限量「{item.name}」库存不足（仅剩 {left} 份）"
            return _error_result("buy", item_id, quantity, msg, unit_price=unit_price)
        remaining_stock = left
    else:
        res_key = _resource_key_for_item(item, market_resources)
        if res_key is not None and market_resources[res_key].get("inventory") is not None:
            ok, market_left = await _try_deduct_market_resource_inventory(res_key, quantity)
            if not ok:
                avail = max(0, market_left or 0)
                return _error_result(
                    "buy",
                    item_id,
                    quantity,
                    f"商店「{item.name}」库存不足（当前仅剩 {avail} 件，请等待补货）",
                    unit_price=unit_price,
                )
            if market_left is not None:
                deducted_market_resource_key = res_key
                remaining_stock = market_left
            else:
                remaining_stock = max(0, int(market_resources[res_key]["inventory"]) - quantity)

    # 计算 deltas
    money_delta = -total_price
    inventory_delta = {item_id: quantity}

    logger.info(
        "buy_item_validated",
        item_id=item_id,
        quantity=quantity,
        unit_price=unit_price,
        total_price=total_price,
        money_delta=money_delta,
        remaining_stock=remaining_stock,
    )

    out: dict[str, Any] = {
        "success": True,
        "action": "buy",
        "item_id": item_id,
        "item_name": item.name,
        "quantity": quantity,
        "unit_price": unit_price,
        "total_price": total_price,
        "money_delta": money_delta,
        "inventory_delta": inventory_delta,
        "new_money": current_money + money_delta,
        "error": None,
    }
    if remaining_stock is not None:
        out["remaining_stock"] = remaining_stock
    if limited_entry is not None:
        out["story_event_id"] = limited_entry[0]
    if deducted_market_resource_key is not None:
        out["market_resource_key"] = deducted_market_resource_key
    return out


async def sell_item(
    item_id: str,
    quantity: int,
    current_money: int,
    current_inventory: dict[str, int] | None = None,
) -> dict[str, Any]:
    """模拟出售商品事务

    校验：商品存在且 sellable=True、角色库存足够
    出售价 = 当前售价 × sell_back_ratio（默认 50%）

    Args:
        item_id: 商品 ID
        quantity: 出售数量（>=1）
        current_money: 角色当前金钱
        current_inventory: 角色当前库存

    Returns:
        同 buy_item 结构，money_delta 为正数（收入）
    """
    current_inventory = current_inventory or {}

    # 校验数量
    if quantity < 1:
        return _error_result("sell", item_id, quantity, "Quantity must be >= 1")

    # 校验商品存在
    catalog = _get_catalog_dict()
    item = catalog.get(item_id)
    if item is None:
        return _error_result("sell", item_id, quantity, f"Item not found: {item_id}")

    # 校验可出售
    if not item.sellable:
        return _error_result("sell", item_id, quantity, f"Item {item_id} is not sellable")

    # 校验库存
    have_quantity = current_inventory.get(item_id, 0)
    if have_quantity < quantity:
        return _error_result(
            "sell",
            item_id,
            quantity,
            f"Insufficient inventory: have {have_quantity}, need {quantity}",
        )

    # 计算总收入（联动世界市场价格倍率）
    market_multipliers = await _load_market_multipliers()
    current_buy_price = _compute_current_price(item, market_multipliers)
    unit_sell_price = int(current_buy_price * item.sell_back_ratio)
    total_income = unit_sell_price * quantity

    money_delta = total_income
    inventory_delta = {item_id: -quantity}

    logger.info(
        "sell_item_validated",
        item_id=item_id,
        quantity=quantity,
        unit_sell_price=unit_sell_price,
        total_income=total_income,
        money_delta=money_delta,
    )

    return {
        "success": True,
        "action": "sell",
        "item_id": item_id,
        "item_name": item.name,
        "quantity": quantity,
        "unit_price": unit_sell_price,
        "total_price": total_income,
        "money_delta": money_delta,
        "inventory_delta": inventory_delta,
        "new_money": current_money + money_delta,
        "error": None,
    }


async def get_shop_categories() -> dict[str, Any]:
    """列出商店所有商品分类（供 LLM 角色浏览目录）

    Returns:
        {
            "categories": [
                {"name": "food", "item_count": 4, "price_range": [15, 50]},
                ...
            ]
        }
    """
    catalog_by_cat: dict[str, list[ShopItem]] = {}
    for item in DEFAULT_CATALOG:
        catalog_by_cat.setdefault(item.category, []).append(item)

    market_multipliers = await _load_market_multipliers()
    categories = []
    for cat, items in catalog_by_cat.items():
        prices = [_compute_current_price(i, market_multipliers) for i in items]
        categories.append(
            {
                "name": cat,
                "item_count": len(items),
                "price_range": [min(prices), max(prices)],
            }
        )

    return {
        "categories": categories,
        "total_categories": len(categories),
    }


# ============================================================
# 辅助函数
# ============================================================


def _error_result(
    action: str,
    item_id: str,
    quantity: int,
    error: str,
    unit_price: int = 0,
) -> dict[str, Any]:
    """构造错误返回结构"""
    return {
        "success": False,
        "action": action,
        "item_id": item_id,
        "item_name": None,
        "quantity": quantity,
        "unit_price": unit_price,
        "total_price": 0,
        "money_delta": 0,
        "inventory_delta": {},
        "new_money": None,
        "error": error,
    }
