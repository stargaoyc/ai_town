"""生活类 Action

包含睡眠、进食、休息、阅读、手机、充电等生理与日常行为。

这些 Action 的效果完全由 cost 字段描述（executor=None），执行层通过
apply_cost_fields 应用默认状态更新。
"""

from src.actions.base import Action, ActionCategory


def build_life_actions() -> list[Action]:
    """构造所有生活类 Action（内置回退定义，与 configs/actions.yaml 及资源前置条件保持一致）。"""
    return [
        Action(
            id="sleep",
            name="睡觉",
            description="在住所充分休息恢复体力",
            category=ActionCategory.LIFE,
            scene_tags=["residential"],
            duration_minutes=480,
            energy_cost=40,  # 恢复 40 体力
            satiety_cost=-10,  # 消耗 10 饱腹度
            social_cost=10,  # 独处恢复社交能量
        ),
        Action(
            id="eat",
            name="吃饭",
            description="外出就餐补充饱腹度",
            category=ActionCategory.LIFE,
            scene=None,  # 任意场景
            duration_minutes=30,
            satiety_cost=30,  # 恢复 30 饱腹度
            money_cost=50,  # 花费 50
            precondition=lambda s: s.get("money", 0) >= 50,
        ),
        Action(
            id="eat_at_home",
            name="在家吃饭",
            description="在家做饭或吃简餐",
            category=ActionCategory.LIFE,
            scene_tags=["residential"],
            duration_minutes=30,
            satiety_cost=25,  # 恢复 25 饱腹度
            money_cost=20,  # 花费 20
            precondition=lambda s: s.get("money", 0) >= 20,
        ),
        Action(
            id="relax",
            name="休息",
            description="就地放空小憩，平缓情绪",
            category=ActionCategory.LIFE,
            scene=None,  # 任意场景
            duration_minutes=30,
            energy_cost=15,  # 恢复 15 体力
            social_cost=10,  # 独处恢复社交能量
        ),
        Action(
            id="read_book",
            name="读书",
            description="安静阅读书籍沉浸思考",
            category=ActionCategory.LIFE,
            # 场景限制由 scene_tags 解析（residential ∪ reading ∪ bookstore = {home, library, bookstore}），
            # 替代原 precondition 中对 location 的硬编码场景集判断
            scene_tags=["residential", "reading", "bookstore"],
            duration_minutes=60,
            energy_cost=-5,  # 消耗 5 体力
            social_cost=10,  # 独处恢复社交能量
        ),
        Action(
            id="use_phone",
            name="玩手机",
            description="刷消息或浏览小镇动态",
            category=ActionCategory.LIFE,
            scene=None,  # 任意场景
            duration_minutes=30,
            phone_battery_cost=-15,  # 消耗 15 手机电量
            social_cost=10,  # 恢复 10 社交能量
            precondition=lambda s: s.get("phone_battery", 0) >= 15,
        ),
        Action(
            id="charge_phone",
            name="给手机充电",
            description="在家给手机充满电量",
            category=ActionCategory.LIFE,
            scene_tags=["residential"],
            duration_minutes=30,
            phone_battery_cost=50,  # 恢复 50 手机电量
        ),
    ]
