"""商店商品静态目录与定价模型（从 tools/shop.py 抽离以保持模块精简）。"""

from __future__ import annotations

from pydantic import BaseModel, Field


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
