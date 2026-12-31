# 小镇设计

> 本文档定义 AI Town 中"虚拟小镇"的完整设计：地理概念、场景清单、场景属性、移动矩阵、资源系统、节日与事件。
>
> 小镇是角色生活的舞台。设计目标：让场景有真实的开放节奏与拥挤度，让移动有可感知的时间成本，让节日与天气成为生活的一部分。

---

## 一、设计原则

| 原则 | 说明 |
|------|------|
| 世界地图集中维护 | 场景与连通关系集中定义在 `configs/world-map.yaml`，并同步到决策 Prompt |
| 场景有生命 | 场景有营业时间、容量上限、动态拥挤度，不是静态背景板 |
| 移动有成本 | 场景间移动消耗时间与体力，影响行为决策 |
| 室内外区分 | 室内场景不受天气影响，室外场景受天气调节 |
| 节日驱动 | 节日/事件改变场景状态与角色可选行为 |

> 真相源约定：场景元数据定义在 `configs/scenes.yaml`，连通矩阵定义在 `configs/world-map.yaml`，实时态（拥挤度/开放状态）缓存于 Redis `world:state:scenes` 与 `scene:{id}:state`。

---

## 二、小镇地理概念

### 2.1 世界地图（World Map）

小镇采用**节点-边**模型：每个场景是一个节点，场景间的连通关系是边，边权重为移动耗时（分钟）。

```text
                    ┌──────────┐
                    │  神社     │
                    │ shrine   │
                    └────┬─────┘
                         │ 10min
        ┌────────────────┼────────────────┐
        │10min           │                │
   ┌────▼─────┐    ┌─────▼──────┐   ┌─────▼─────┐
   │ 学校      │───►│  中央广场   │◄──│  森林      │
   │ school   │15min│ plaza      │15min│ forest   │
   └────┬─────┘    └─────┬──────┘   └───────────┘
        │5min             │5min
   ┌────▼─────┐    ┌─────▼──────┐   ┌───────────┐
   │ 家        │◄──►│  商业街     │──►│  海岸      │
   │ home     │10min│ shopping_  │10min│ coast    │
   └──────────┘    │  street    │   └───────────┘
                   └─────┬──────┘
                         │3min
              ┌──────────┼──────────┐
              │          │          │
        ┌─────▼────┐ ┌───▼────┐ ┌───▼──────┐
        │ 咖啡店    │ │ 书店    │ │ 便利店    │
        │ cafe     │ │bookstore│ │convenience│
        └──────────┘ └────────┘ └──────────┘
```

### 2.2 场景连通矩阵（移动耗时，单位：虚拟分钟）

| from \ to | home | school | cafe | bookstore | park | shrine | coast | library | plaza | shopping_street |
|-----------|------|--------|------|-----------|------|--------|-------|---------|-------|-----------------|
| home | 0 | 5 | 8 | 8 | 10 | 10 | 12 | 7 | 6 | 10 |
| school | 5 | 0 | 6 | 5 | 8 | 12 | 14 | 4 | 5 | 7 |
| cafe | 8 | 6 | 0 | 3 | 7 | 12 | 12 | 5 | 3 | 3 |
| plaza | 6 | 5 | 3 | 3 | 4 | 10 | 8 | 4 | 0 | 4 |

> 完整矩阵在 `configs/world-map.yaml` 维护。移动 Action 根据 `current_location → target` 查表得到 `duration_minutes`。

---

## 三、场景清单（二次元小镇风）

### 3.1 场景属性 schema

```yaml
scenes:
  - id: cafe                       # 唯一标识
    name: 咖啡店
    type: indoor                    # indoor | outdoor
    open_hours: [7, 22]             # 营业时间（0-24）
    capacity: 20                    # 最大容量
    activities: [eat, drink, work_parttime, chat, relax]
    workday_only: false
    weather_affected: false         # 室内不受天气影响
    description: "飘着咖啡香气的小店，结衣奈父母经营。"
```

### 3.2 场景清单

| 场景 | id | 类型 | 营业时间 | 容量 | 主要活动 | 备注 |
|------|----|------|----------|------|----------|------|
| 家 | `home` | indoor | 全天 | 50 | sleep/eat/relax/study | 角色各自住所（`residential` 标签豁免满员禁入） |
| 学校 | `school` | indoor | 8–17 | 50 | study/chat/exercise | 工作日开放 |
| 咖啡店 | `cafe` | indoor | 7–22 | 20 | eat/drink/work_parttime/chat | 可打工 |
| 书店 | `bookstore` | indoor | 9–21 | 15 | read/buy/work_parttime | 可打工 |
| 图书馆 | `library` | indoor | 9–20 | 30 | study/read/borrow | 安静，禁大声 |
| 公园 | `park` | outdoor | 全天 | 100 | relax/chat/exercise | 受天气影响 |
| 神社 | `shrine` | outdoor | 全天 | 40 | pray/relax/festival | 节日主场 |
| 海岸 | `coast` | outdoor | 全天 | 80 | relax/walk/look_at_sea | 受天气影响 |
| 森林 | `forest` | outdoor | 全天 | 30 | explore/relax/forage | 受天气影响 |
| 中央广场 | `plaza` | outdoor | 全天 | 60 | chat/relax/event | 节日集会点 |
| 商业街 | `shopping_street` | outdoor | 10–22 | 80 | shop/eat/chat | 综合消费 |
| 便利店 | `convenience_store` | indoor | 全天 | 10 | buy/eat | 24h |

### 3.3 场景动态状态

实时态由 `SceneEvolution` 与 `SceneLoader` 分键缓存在 Redis 中：

```text
Hash world:state:scenes  → { scene_id: JSON{"open": true, "crowded": 23, "visitors": 5, "capacity": 20} }
Hash world:scene:visitors → { scene_id: "5" }
Set  scene:{id}:characters → { "<character_uuid>", ... }
Hash scene:{id}:state      → { "current_count": "5" }
```

| 字段 | 说明 | 更新规则 |
|------|------|----------|
| `open` | 是否开放 | 由 `is_open_hours(open_hours, hour)` 与 `workday_only` 计算 |
| `crowded` | 拥挤度 0–100 | 确定性 `min(100, round(visitors / capacity * 100))` |
| `visitors` / `scene:{id}:characters` | 在场人数与成员集合 | Action 移动执行提交后同步，由 `reconcile.py` 单向以 PG `character_states.location` 原子校准 |

---

## 四、场景与行为的关系

### 4.1 活动绑定

每个场景声明它支持的 `activities`，Action 注册时绑定 `scene + activity`：

```python
Action(
    id="work_parttime_cafe",
    name="在咖啡店打工",
    category=ActionCategory.WORK,
    scene="cafe",                    # 必须在咖啡店
    activity="work_parttime",        # 对应场景声明
    precondition=lambda s: (
        s.location == "cafe"
        and s.world.cafe.open
        and has_shift(s)             # 有排班
    ),
    executor=lambda s, p: s.replace(money=s.money + 10, stamina=s.stamina - 8),
    duration_minutes=60,
)
```

### 4.2 拥挤度影响

拥挤度会进入决策 Prompt，并影响部分行为：

| 场景状态 | 影响 |
|----------|------|
| `crowdedness > 80` | 社恐角色倾向离开；社交类 Action 候选增加 |
| `crowdedness < 20` | 适合学习/放松类 Action |
| `open == 0` | 该场景所有 Action 被前置条件过滤 |

---

## 五、移动系统

### 5.1 移动 Action

移动采用单一参数化 Action `move`（定义于 `configs/actions.yaml`，执行器位于 `src/actions/move.py`），在 `params` 中传入 `target` 场景 ID，由 `MovementSystem.calculate_move()` 查表校验连通性、营业时间与容量上限（`residential` 标签豁免满员禁入）。

### 5.2 移动决策与场景引力

- System 2 感知阶段由 `scene_gravity.py`（纯确定性，零 LLM 成本）结合需求、同场熟人、活跃计划、双时态事实、进行中微事件、天气距离阻抗与去扎堆衰减，生成 Top-3 推荐场景注入决策 Prompt。
- LLM 选择 `move` 并在 `params` 中填写目标场景 ID：`{"action": "move", "params": {"target": "cafe"}, "reason": "..."}`。
- 恶劣天气下室外移动耗时受 `WEATHER_IMPACT.move_multiplier` 放大（雨/暴风 ×1.5，雪 ×2.0），详见 [世界引擎设计](world-engine.md)。

---

## 六、小镇资源系统

### 6.1 全局资源

存于 Redis Hash `world:state:resources`（field 为商品键，value 为 `JSON{inventory, price, base_price}`），由 `ResourceEvolution` 每 Tick 更新，并与 `tools/shop.py` 零售定价及 Lua 原子扣减库存联动：

| 资源键 | 说明 | 联动品类 |
|------|------|----------|
| `food` | 食物供给与价格倍率 | `food`（便当、面包、蛋糕等） |
| `coffee` | 饮品供给与价格倍率 | `drink`（咖啡、茶饮等） |
| `book` | 书籍供给与价格倍率 | `book` |
| `energy` | 医疗/能量补给与价格倍率 | `medicine` |

商品清单与基础库存/价格/消耗量由 `configs/resources.yaml` 定义（`ResourceEvolution` 启动期加载校验，缺失即启动失败），详见 [配置参考](config-reference.md)。

### 6.2 资源循环

```text
资源消耗（角色购物/用餐） → 资源下降
     ↓
World Tick 资源补充（模拟补给） → 资源回升
     ↓
资源过低 → 场景物价上涨 / 部分商品缺货（进入 Prompt）
```

---

## 七、节日与事件系统

### 7.1 节日配置

```yaml
# configs/events.yaml
events:
  - id: sakura_festival
    name: 樱花祭
    date: "04-05"                    # 每年 4 月 5 日（虚拟历）
    duration_days: 3
    main_scenes: [shrine, plaza]
    activities: [festival_stall, watch_fireworks, pray, chat]
    weather_preference: sunny
    description: "小镇一年一度的樱花祭，神社会举办祭典。"
  - id: summer_festival
    name: 夏日祭
    date: "08-15"
    duration_days: 1
    main_scenes: [shrine, coast]
    activities: [watch_fireworks, eat_stall_food, wear_yukata]
  - id: cultural_festival
    name: 文化祭
    date: "11-03"
    duration_days: 2
    main_scenes: [school]
    activities: [exhibit, performance, chat]
```

### 7.2 事件触发

World Tick 的 `check_events()` 按虚拟日期检查：

- 触发节日 → 修改场景 `activities`（追加节日活动）→ 广播 `WORLD_EVENT_BROADCAST`
- 节日主场场景 `crowdedness` 显著上升
- 角色在感知阶段收到事件广播，注入决策上下文

### 7.3 突发事件

支持随机突发事件（不影响主线，仅增加生活感）：

| 事件 | 影响 |
|------|------|
| 突降大雨 | 室外场景 `crowdedness` 暴跌；移动耗时 ×1.5 |
| 咖啡店新品 | 咖啡店 `crowdedness` 上升；触发尝鲜 Action |
| 海边出现海豚 | 海岸 `crowdedness` 上升；触发观海 Action |

---

## 八、天气与场景联动

天气类型由 `WeatherEvolution` 按季节权重抽样（`sunny` / `cloudy` / `rainy` / `snowy` / `stormy`），影响户外移动耗时倍率与户外行动耗时：

| 天气 | 移动耗时倍率 | 户外影响 |
|------|--------------|----------|
| `sunny` | `1.0x` | 适合户外活动与出行 |
| `cloudy` | `1.0x` | 正常 |
| `rainy` | `1.5x` | 户外场景引力衰减，室内场景更受偏好 |
| `snowy` | `2.0x` | 户外移动显著变慢，偏好室内休息 |
| `stormy` | `1.5x` | 户外活动耗时增加、引力大幅衰减 |

> 室内场景 `weather_affected: false`，不受上述影响。

---

## 九、世界地图 Prompt 维护

世界地图是决策 Prompt 的重要组成部分，集中维护避免漂移：

```text
[世界地图]
家(home) — 学校(school, 5min) — 咖啡店(cafe, 8min)
家(home) — 商业街(shopping_street, 10min) — 海岸(coast, 10min)
商业街(shopping_street) — 咖啡店(cafe, 3min) — 书店(bookstore, 3min)
中央广场(plaza) — 神社(shrine, 10min) / 森林(forest, 15min) / 海岸(coast, 8min)

[当前场景]
位置: 咖啡店(cafe)
开放: 是 | 拥挤度: 23/100 | 在场: 2人
可活动: eat / drink / work_parttime / chat / relax
```

> 修改场景或连通关系时，必须同步更新 `configs/world-map.yaml` 与决策 Prompt 中的地图描述。

---

## 十、相关文档

| 主题 | 文档 |
|------|------|
| 角色设计 | [character-design.md](character-design.md) |
| 世界引擎 | [world-engine.md](world-engine.md) |
| Action 系统 | [action-system.md](action-system.md) |
| 数据模型 | [data-model.md](data-model.md) |
| 配置参考 | [config-reference.md](config-reference.md) |
