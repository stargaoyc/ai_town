"""知识库工具模块 - 小镇设定库查询

从 MCP Server 迁移为直接工具调用，消除 HTTP/SSE 网络开销。
所有函数签名与返回结构保持不变，仅移除 FastMCP 依赖。

为 AI Town 角色（LLM）提供小镇设定检索能力，覆盖世界规则、角色系统、场景系统、
行动系统、记忆系统等核心设定。

设计：
- 内置硬编码知识库（模块级常量），生产环境可通过配置文件覆盖
- 基于关键词的加权检索（keywords > title > content）
- 支持按类别（category）过滤
- 无状态：所有调用不依赖外部存储，单进程即可运行

返回结构：
    {
        "success": bool,
        "query": str,
        "category": str | None,
        "results": [
            {
                "id": str,
                "category": str,
                "title": str,
                "content": str,
                "keywords": list[str],
                "score": float,
            }
        ],
        "total": int,
        "error": str | None,
    }
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any

import structlog
from pydantic import BaseModel, Field

logger = structlog.get_logger()


# ============================================================
# 知识库数据模型
# ============================================================


class KBEntry(BaseModel):
    """知识库条目定义"""

    id: str = Field(description="条目唯一标识")
    category: str = Field(description="类别：world_rules/character_system/scene_system/action_system/memory_system")
    title: str = Field(description="条目标题")
    content: str = Field(description="条目内容（设定详细说明）")
    keywords: list[str] = Field(default_factory=list, description="关键词列表，用于检索匹配")


# ============================================================
# 内置知识库数据（模块级常量）
# 生产环境可通过配置文件覆盖
# ============================================================

DEFAULT_KB: list[KBEntry] = [
    # ----------------------------------------------------------
    # 世界规则（world_rules）
    # ----------------------------------------------------------
    KBEntry(
        id="world_time_system",
        category="world_rules",
        title="时间系统",
        content=(
            "虚拟时钟支持加速模式（默认每 Tick 推进 10 分钟、一天共 144 Ticks）"
            "与真实同步模式（realtime，1:1 跟随现实时间）。"
            "世界引擎按节拍推进所有角色状态、行动结算与事件触发，便于换算行动耗时。"
        ),
        keywords=["时间", "tick", "时钟", "10分钟", "144", "虚拟时钟", "realtime"],
    ),
    KBEntry(
        id="world_weather_system",
        category="world_rules",
        title="天气系统",
        content=(
            "每 60 Tick 更新一次天气（即每虚拟 10 小时刷新一次）。"
            "天气类型包括：晴、阴、雨、暴雨、雪、雾等，影响场景拥挤度与部分行动可行性。"
        ),
        keywords=["天气", "weather", "60 tick", "晴", "雨", "雪", "雾"],
    ),
    KBEntry(
        id="world_season_system",
        category="world_rules",
        title="季节系统",
        content=(
            "四季按北半球自然月份轮转：春（3-5月）、夏（6-8月）、秋（9-11月）、冬（12-2月）。"
            "季节影响天气概率分布、环境气温与对应节日活动（如春季赏樱、夏季烟花、冬日雪景）。"
        ),
        keywords=["季节", "season", "春樱", "夏阳", "秋叶", "冬雪", "四季", "月份"],
    ),
    KBEntry(
        id="world_tick_lock",
        category="world_rules",
        title="世界时钟推进机制",
        content=("世界时钟由单一主引擎按节拍统一推进，确保所有小镇居民共享一致的虚拟时间、天气与节日状态。"),
        keywords=["tick", "时钟", "世界引擎", "同步", "单实例"],
    ),
    # ----------------------------------------------------------
    # 角色系统（character_system）
    # ----------------------------------------------------------
    KBEntry(
        id="character_attributes",
        category="character_system",
        title="角色属性",
        content=(
            "角色核心属性：stamina(体力)、satiety(饱腹)、mood(情绪)、money(金钱)、social_energy(社交能量)。"
            "属性随行动消耗/恢复，过低会触发负面状态（如体力为 0 强制休息）。"
        ),
        keywords=[
            "属性",
            "stamina",
            "体力",
            "satiety",
            "饱腹",
            "mood",
            "情绪",
            "money",
            "金钱",
            "social_energy",
            "社交能量",
        ],
    ),
    KBEntry(
        id="character_sleep_schedule",
        category="character_system",
        title="作息类型",
        content=(
            "角色作息类型分三种：early_bird(早起鸟)、normal(普通)、night_owl(夜猫子)。"
            "作息类型决定角色最佳睡眠时段、精力恢复效率与可执行行动的偏好时段。"
        ),
        keywords=["作息", "early_bird", "早起鸟", "normal", "普通", "night_owl", "夜猫子", "睡眠"],
    ),
    KBEntry(
        id="character_relationship_levels",
        category="character_system",
        title="关系等级",
        content=(
            "角色间关系等级递进：stranger(陌生人) → acquaintance(熟人) → friend(朋友) "
            "→ close_friend(密友) → best_friend(挚友)。"
            "关系等级影响社交行动成功率与可触发的特殊事件。"
        ),
        keywords=[
            "关系",
            "relationship",
            "stranger",
            "陌生人",
            "acquaintance",
            "熟人",
            "friend",
            "朋友",
            "close_friend",
            "密友",
            "best_friend",
            "挚友",
        ],
    ),
    KBEntry(
        id="character_state_storage",
        category="character_system",
        title="角色状态存储",
        content=(
            "角色状态以 PostgreSQL 为单一事实真相源（character_states 与 outbox_events 同事务提交），"
            "Redis 承担低延迟热缓存、分布式锁与跨进程事件扇出。"
        ),
        keywords=["存储", "redis", "postgresql", "pg", "实时", "持久化", "快照", "状态"],
    ),
    # ----------------------------------------------------------
    # 场景系统（scene_system）
    # ----------------------------------------------------------
    KBEntry(
        id="scene_types",
        category="scene_system",
        title="场景类型",
        content=(
            "小镇共有 12 个场景：home(家)、school(学校)、cafe(咖啡店)、bookstore(书店)、"
            "library(图书馆)、park(公园)、shrine(神社)、coast(海岸)、forest(森林)、"
            "plaza(中央广场)、shopping_street(商业街)、convenience_store(便利店)。"
            "每个场景有各自的开放时段与支持活动。"
        ),
        keywords=[
            "场景",
            "scene",
            "home",
            "家",
            "school",
            "学校",
            "cafe",
            "咖啡店",
            "bookstore",
            "书店",
            "library",
            "图书馆",
            "park",
            "公园",
            "shrine",
            "神社",
            "coast",
            "海岸",
            "forest",
            "森林",
            "plaza",
            "中央广场",
            "shopping_street",
            "商业街",
            "convenience_store",
            "便利店",
        ],
    ),
    KBEntry(
        id="scene_crowdness",
        category="scene_system",
        title="场景拥挤度",
        content=(
            "场景拥挤度取值 0.0-1.0，影响行动耗时（拥挤度越高，行动耗时越长）。"
            "拥挤度随时间、天气、事件动态变化，由世界引擎每 Tick 更新。"
        ),
        keywords=["拥挤度", "crowdness", "0.0", "1.0", "耗时", "动态"],
    ),
    KBEntry(
        id="scene_open_hours",
        category="scene_system",
        title="场景开放时间",
        content=(
            "部分场景有开放时间限制（如 cafe 07:00-22:00、library 09:00-20:00），"
            "非开放时段角色无法进入或执行该场景专属行动。home 场景全天开放。"
        ),
        keywords=["开放时间", "open hours", "cafe", "library", "时段", "限制"],
    ),
    KBEntry(
        id="scene_move_matrix",
        category="scene_system",
        title="场景移动矩阵",
        content=(
            "场景间移动耗时由连通矩阵定义，结合当前天气移动倍率计算实际步行分钟数，并校验目标场景开放时间与容量上限。"
        ),
        keywords=["移动", "move", "matrix", "邻接", "耗时", "矩阵", "步行"],
    ),
    # ----------------------------------------------------------
    # 行动系统（action_system）
    # ----------------------------------------------------------
    KBEntry(
        id="action_categories",
        category="action_system",
        title="Action 分类",
        content=(
            "Action 分四大类：life(生活，如吃饭/睡觉/阅读)、work(工作，如打工/创作)、"
            "social(社交，如聊天/送礼/约会)、move(移动，如前往其他场景)。"
        ),
        keywords=["action", "行动", "分类", "life", "生活", "work", "工作", "social", "社交", "move", "移动"],
    ),
    KBEntry(
        id="action_limits",
        category="action_system",
        title="行动限制",
        content=(
            "每日行动受体力/饱腹/社交能量限制：属性不足时对应行动不可执行或效率降低。"
            "如社交行动消耗 social_energy，工作行动消耗 stamina，吃饭恢复 satiety。"
        ),
        keywords=["限制", "体力", "饱腹", "社交能量", "每日", "消耗", "恢复"],
    ),
    KBEntry(
        id="action_transaction",
        category="action_system",
        title="Action 事务化执行",
        content=(
            "Action 执行为事务化：PostgreSQL 事务记录行动日志 + Redis 状态原子更新。"
            "任一步失败则整体回滚，保证角色状态一致性。"
        ),
        keywords=["事务", "transaction", "postgresql", "pg", "redis", "回滚", "原子", "一致", "日志"],
    ),
    # ----------------------------------------------------------
    # 记忆系统（memory_system）
    # ----------------------------------------------------------
    KBEntry(
        id="memory_types",
        category="memory_system",
        title="记忆类型",
        content=(
            "记忆分两类：episode(情节记忆，记录具体事件) 与 reflection(反思，由 LLM 对情节归纳生成)。"
            "反思记忆权重更高，影响角色长期性格与决策倾向。"
        ),
        keywords=["记忆", "memory", "episode", "情节", "reflection", "反思", "归纳"],
    ),
    KBEntry(
        id="memory_retrieval",
        category="memory_system",
        title="记忆检索方式",
        content=(
            "记忆检索采用 PostgreSQL 18 + pgvector halfvec HNSW 混合召回"
            "（语义相似度 + 重要性 + 时间衰减 + RRF 词汇重排 + 同场轻图跳边），"
            "兼顾长期语义相关性与近期事件时效性。"
        ),
        keywords=["检索", "retrieval", "pgvector", "hnsw", "向量", "相似度", "embedding", "最近邻"],
    ),
    KBEntry(
        id="memory_partition",
        category="memory_system",
        title="记忆分区",
        content=(
            "memory_episodes 表按 character_id HASH 分区（16 分区），"
            "避免单表过大并提升按角色查询的吞吐。每个分区独立维护索引与 HNSW 图。"
        ),
        keywords=["分区", "partition", "hash", "memory_episodes", "character_id", "16", "索引", "hnsw"],
    ),
]


# 类别描述映射（供 list_categories 返回）
CATEGORY_DESCRIPTIONS: dict[str, str] = {
    "world_rules": "世界规则（时间/天气/季节/Tick 调度）",
    "character_system": "角色系统（属性/作息/关系/状态存储）",
    "scene_system": "场景系统（场景类型/拥挤度/开放时间/移动矩阵）",
    "action_system": "行动系统（Action 分类/限制/事务化执行）",
    "memory_system": "记忆系统（记忆类型/检索/分区）",
}


# ============================================================
# 检索逻辑
# ============================================================

# 检索匹配权重
SCORE_KEYWORD_MATCH = 3.0  # keywords 完全匹配
SCORE_TITLE_CONTAIN = 2.0  # title 包含关键词
SCORE_CONTENT_CONTAIN = 1.0  # content 包含关键词


def _score_entry(entry: KBEntry, tokens: list[str]) -> float:
    """计算单条知识条目相对查询词的匹配分数

    匹配规则：
        - keywords 列表中存在完全匹配的 token：+3 分
        - title 包含某 token：+2 分
        - content 包含某 token：+1 分
    每个 token 对每种匹配类型独立计分。

    Args:
        entry: 知识库条目
        tokens: 查询分词后的 token 列表

    Returns:
        匹配总分
    """
    if not tokens:
        return 0.0

    keywords_lower = [k.lower() for k in entry.keywords]
    title_lower = entry.title.lower()
    content_lower = entry.content.lower()

    score = 0.0
    for token in tokens:
        token_lower = token.lower()
        if not token_lower:
            continue
        # keywords 完全匹配
        if token_lower in keywords_lower:
            score += SCORE_KEYWORD_MATCH
        # title 包含关键词
        if token_lower in title_lower:
            score += SCORE_TITLE_CONTAIN
        # content 包含关键词
        if token_lower in content_lower:
            score += SCORE_CONTENT_CONTAIN

    return score


@lru_cache(maxsize=256)
def _query_kb_cached(
    normalized_query: str,
    category: str | None,
    limit: int,
) -> tuple[dict[str, Any], ...]:
    """静态设定库只读检索 LRU 缓存，避免高频重复关键词查询重复扫描。"""
    tokens = [t for t in normalized_query.split() if t]

    scored: list[tuple[float, KBEntry]] = []
    for entry in DEFAULT_KB:
        if category and entry.category != category:
            continue
        score = _score_entry(entry, tokens)
        if score > 0:
            scored.append((score, entry))

    scored.sort(key=lambda x: x[0], reverse=True)

    results: list[dict[str, Any]] = []
    for score, entry in scored[:limit]:
        results.append(
            {
                "id": entry.id,
                "category": entry.category,
                "title": entry.title,
                "content": entry.content,
                "keywords": tuple(entry.keywords),
                "score": score,
            }
        )
    return tuple(results)


def _query_kb_internal(
    query: str,
    category: str | None,
    limit: int,
) -> list[dict[str, Any]]:
    """执行知识库检索的内部实现（命中进程内确定性 LRU 缓存并返回浅拷贝防篡改）。"""
    normalized = " ".join(query.strip().lower().split())
    cached = _query_kb_cached(normalized, category, limit)
    return [{**item, "keywords": list(item["keywords"])} for item in cached]


# ============================================================
# 工具函数
# ============================================================


async def query_kb(
    query: str,
    category: str | None = None,
    limit: int = 5,
) -> dict[str, Any]:
    """关键词检索小镇设定库

    支持按类别过滤，返回加权排序后的匹配条目。
    匹配权重：keywords 完全匹配 (+3) > title 包含 (+2) > content 包含 (+1)。

    Args:
        query: 查询关键词（多个关键词以空格分隔，中英文均可）
        category: 可选类别过滤，可选值：
            world_rules / character_system / scene_system / action_system / memory_system
        limit: 返回结果上限，默认 5，范围 1-50

    Returns:
        {
            "success": bool,
            "query": str,
            "category": str | None,
            "results": [
                {
                    "id": str,
                    "category": str,
                    "title": str,
                    "content": str,
                    "keywords": list[str],
                    "score": float,
                }
            ],
            "total": int,
            "error": str | None,
        }
    """
    # 输入校验
    if not query or not query.strip():
        logger.info("query_kb_empty_query", category=category)
        return {
            "success": False,
            "query": query,
            "category": category,
            "results": [],
            "total": 0,
            "error": "Query must not be empty",
        }

    if limit < 1:
        limit = 1
    if limit > 50:
        limit = 50

    # 校验类别（若提供）
    valid_categories = set(CATEGORY_DESCRIPTIONS.keys())
    if category and category not in valid_categories:
        logger.info(
            "query_kb_invalid_category",
            category=category,
            valid=list(valid_categories),
        )
        return {
            "success": False,
            "query": query,
            "category": category,
            "results": [],
            "total": 0,
            "error": f"Invalid category: {category}. Valid: {sorted(valid_categories)}",
        }

    results = _query_kb_internal(query, category, limit)

    logger.info(
        "query_kb_called",
        query=query,
        category=category,
        limit=limit,
        returned=len(results),
    )

    return {
        "success": True,
        "query": query,
        "category": category,
        "results": results,
        "total": len(results),
        "error": None,
    }


async def list_categories() -> dict[str, Any]:
    """列出知识库所有类别及其条目数量

    Returns:
        {
            "categories": [
                {"name": str, "entry_count": int, "description": str}
            ],
            "total": int,
        }
    """
    # 统计每个类别的条目数
    count_by_cat: dict[str, int] = {}
    for entry in DEFAULT_KB:
        count_by_cat[entry.category] = count_by_cat.get(entry.category, 0) + 1

    categories: list[dict[str, Any]] = []
    for name, desc in CATEGORY_DESCRIPTIONS.items():
        categories.append(
            {
                "name": name,
                "entry_count": count_by_cat.get(name, 0),
                "description": desc,
            }
        )

    logger.info("list_categories_called", total_categories=len(categories))

    return {
        "categories": categories,
        "total": len(categories),
    }
