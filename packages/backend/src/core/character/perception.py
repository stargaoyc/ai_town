"""Character Tick 感知组装 - PerceptionMixin

仅负责只读装配角色决策上下文，不含状态写入。
虚拟时钟解析统一委托 src.core.clock。
"""

import asyncio
from typing import Any
from uuid import UUID

from redis.asyncio import Redis
from structlog import get_logger

from src.config import settings
from src.core.character.perception_helpers import (
    compute_scene_gravity_hints,
    format_active_event_lines,
    format_bulletin_lines,
    parse_active_events_and_stocks,
)
from src.core.character.perception_helpers import (
    format_limited_stock_hint as format_limited_stock_hint,
)
from src.core.clock import world_hour as _world_hour
from src.core.clock import world_time_from_state as _world_time_from_world
from src.core.state_codec import decode_state_value
from src.db.models import Reflection
from src.db.repositories import (
    ActionRepository,
    CharacterRepository,
    DiaryRepository,
    MemoryRepository,
    PlanRepository,
    ReflectionRepository,
    RelationRepository,
    WorldEventRepository,
)
from src.db.session import db
from src.llm import LLMClient
from src.memory import RetrievalService
from src.memory.person_memory_service import PersonMemoryService
from src.memory.retrieval_service import (
    deserialize_retrieval_rows,
    get_local_retrieval_cache,
    put_local_retrieval_cache,
    retrieval_cache_key,
    set_cached_retrieval_results,
)
from src.observability.metrics import MEMORY_RETRIEVE_CACHE_TOTAL
from src.observability.tracing import trace_span

logger = get_logger(__name__)

# 决策 Prompt 中单条反思/记忆的截断上限，防止长文本撑爆上下文预算
_DECISION_ITEM_MAX_CHARS = 500


__all__ = [
    "PerceptionMixin",
    "_DECISION_ITEM_MAX_CHARS",
    "_world_hour",
    "_world_time_from_world",
    "format_limited_stock_hint",
]


class PerceptionMixin:
    """感知环境 Mixin。

    契约：不定义 __init__，依赖宿主引擎初始化的属性：
    - redis：Redis 客户端（实时角色/世界状态读取）
    - llm：LLM 客户端（记忆检索 embedding）
    """

    redis: Redis
    llm: LLMClient

    @trace_span("character.perceive_light")
    async def _perceive_light(self, character_id: UUID) -> dict[str, Any]:
        """轻量感知：仅读取角色实时状态、世界状态与基础档案，不触发向量检索与重查询。

        供忙碌跳过（skip_busy）与 System 1 确定性快路径前置判定使用。
        """
        # 单次 pipeline 合并读取角色热态与世界摘要（2 RTT -> 1 RTT；兼容无 pipeline 测试替身）
        if hasattr(self.redis, "pipeline"):
            pipe = self.redis.pipeline(transaction=False)
            pipe.hgetall(f"char:{character_id}:state")
            pipe.hgetall("world:state")
            redis_state, world_state = await pipe.execute()
        else:
            redis_state = await self.redis.hgetall(f"char:{character_id}:state")
            world_state = await self.redis.hgetall("world:state")
        state: dict[str, Any] = {}
        for raw_k, raw_v in (redis_state or {}).items():
            k_str = raw_k.decode("utf-8") if isinstance(raw_k, bytes | bytearray) else str(raw_k)
            val = decode_state_value(k_str, raw_v)
            if k_str in ("location", "mood") and isinstance(val, str):
                val = val.strip().strip('"')
            state[k_str] = val
        world: dict[str, Any] = {}
        for raw_k, raw_v in (world_state or {}).items():
            k_str = raw_k.decode("utf-8") if isinstance(raw_k, bytes | bytearray) else str(raw_k)
            v_str = raw_v.decode("utf-8") if isinstance(raw_v, bytes | bytearray) else raw_v
            if isinstance(v_str, str):
                stripped = v_str.strip()
                if len(stripped) >= 2 and stripped[0] == '"' and stripped[-1] == '"':
                    v_str = stripped[1:-1]
            world[k_str] = v_str

        async with db.session() as session:
            result = await CharacterRepository(session).get_character_with_state(character_id)
            if result is None:
                raise ValueError(f"角色不存在: {character_id}")
            character, char_state = result

        numeric_keys = {"stamina", "satiety", "money", "phone_battery", "social_energy"}
        for key in numeric_keys:
            if key not in state and char_state:
                state[key] = getattr(char_state, key, 50)
        if "mood" not in state and char_state:
            state["mood"] = getattr(char_state, "mood", "calm")
        if "mood_valence" not in state and char_state and getattr(char_state, "mood_valence", None) is not None:
            state["mood_valence"] = float(char_state.mood_valence)
        if "mood_arousal" not in state and char_state and getattr(char_state, "mood_arousal", None) is not None:
            state["mood_arousal"] = float(char_state.mood_arousal)
        if "current_action" not in state and char_state and char_state.current_action:
            state["current_action"] = char_state.current_action

        if not redis_state and char_state:
            state["location"] = char_state.location
            state["stamina"] = char_state.stamina
            state["satiety"] = char_state.satiety
            state["mood"] = char_state.mood
            state["money"] = char_state.money
            state["phone_battery"] = char_state.phone_battery
            state["social_energy"] = char_state.social_energy
            state["inventory"] = char_state.inventory
            state["current_action"] = char_state.current_action

        return {
            "character": character,
            "state": state,
            "world": world,
            "memories": [],
            "reflections": "暂无高层认知",
            "diary": "暂无日记",
            "recent_gossip": "暂无听说的消息",
            "world_events": "暂无近期世界动态",
            "plans": [],
            "recent_actions": [],
            "nearby_characters": [],
            "relations": {},
            "known_users": "（暂无认识的用户）",
        }

    @trace_span("character.perceive_enrich")
    async def _enrich_perception(self, character_id: UUID, base_context: dict[str, Any]) -> dict[str, Any]:
        """重感知补全：仅在进入 System 2（LLM 决策）时执行计划加载、向量检索与社交上下文组装。"""
        character = base_context["character"]
        state = base_context["state"]
        world = base_context["world"]
        world_now = _world_time_from_world(world)

        async with db.session() as session:
            plans = await PlanRepository(session).get_active_plans(character_id, world_time=world_now)

        # 事务外异构 I/O 并发：Embedding HTTP 调用与 Redis 事件/公告/场景拥挤度预取互不依赖，
        # 并行执行可将多路 Redis RTT 完全折叠进 Embedding 等待窗口，同时保持单角色仅占 1 条 PG 连接
        hour_now = _world_hour(world)
        time_band = "凌晨" if hour_now < 6 else "上午" if hour_now < 12 else "下午" if hour_now < 18 else "晚上"
        plan_titles = "、".join(p.title for p in plans[:3]) if plans else "无"
        query = (
            f"{character.name}在{state.get('location')}，{time_band}，"
            f"情绪{state.get('mood', '平静')}，计划：{plan_titles}，最近的经历与相关往事"
        )
        memories: list[dict[str, Any]] = []

        async def _embed_query() -> list[float]:
            try:
                return await self.llm.embed(query)
            except Exception as e:
                logger.warning(
                    "memory_retrieval_failed_continue",
                    character_id=str(character_id),
                    error=str(e),
                )
                return []

        async def _prefetch_events_and_bulletins() -> tuple[dict[Any, Any], list[Any]]:
            try:
                from src.core.world.evolutions.event_evolution import EVENTS_KEY

                if hasattr(self.redis, "pipeline") and hasattr(self.redis, "lrange"):
                    rpipe = self.redis.pipeline(transaction=False)
                    rpipe.hgetall(EVENTS_KEY)
                    rpipe.lrange("town:bulletin", 0, 2)
                    pipe_res = await rpipe.execute()
                    return (pipe_res[0] or {}, pipe_res[1] or [])
                ev_res = await self.redis.hgetall(EVENTS_KEY) if hasattr(self.redis, "hgetall") else {}
                bul_res = await self.redis.lrange("town:bulletin", 0, 2) if hasattr(self.redis, "lrange") else []
                return (ev_res or {}, bul_res or [])
            except Exception as exc:
                logger.debug("perception_redis_prefetch_failed", error=str(exc))
                return ({}, [])

        async def _prefetch_scene_runtime() -> dict[str, tuple[float, list[str]]]:
            if not settings.scene_gravity_enabled:
                return {}
            try:
                from src.runtime import get_scene_loader

                loader_for_gravity = get_scene_loader()
                if loader_for_gravity is not None and hasattr(loader_for_gravity, "get_all_scenes_runtime"):
                    return await loader_for_gravity.get_all_scenes_runtime()
            except Exception as exc:
                logger.debug("scene_gravity_runtime_prefetch_failed", error=str(exc))
            return {}

        query_vec, (raw_active_ev, raw_bulletins), scene_runtime_map = await asyncio.gather(
            _embed_query(),
            _prefetch_events_and_bulletins(),
            _prefetch_scene_runtime(),
        )

        # 基于 query_vec 查询 L1 内存 / L2 Redis 检索缓存
        cached_memories: list[dict[str, Any]] | None = None
        prefetched_cache_outcome: str | None = None
        ret_cache_key = (
            retrieval_cache_key(character_id, query_vec, 10, query_text=query)
            if query_vec and settings.memory_retrieval_cache_ttl_seconds > 0
            else None
        )
        if ret_cache_key is not None:
            cached_memories = get_local_retrieval_cache(ret_cache_key)
            if cached_memories is not None:
                prefetched_cache_outcome = "hit_local"
            elif hasattr(self.redis, "get"):
                try:
                    cached_memories = deserialize_retrieval_rows(await self.redis.get(ret_cache_key))
                    if cached_memories is not None:
                        put_local_retrieval_cache(ret_cache_key, cached_memories)
                        prefetched_cache_outcome = "hit_redis"
                except Exception as exc:
                    logger.debug("perception_retrieval_cache_read_failed", error=str(exc))
                    cached_memories = None
                    prefetched_cache_outcome = None

        # 事务外解析活跃事件并批量预取限量活动真实剩余库存（供决策 Prompt 注入稀缺性提示）
        parsed_active_events, limited_stocks = await parse_active_events_and_stocks(self.redis, raw_active_ev)

        # 单会话批量加载记忆、世界动态、反思、日报、传闻、关系与同场景角色（全程无外部 HTTP/Redis 阻塞）
        reflections_text = "暂无高层认知"
        diary_text = "暂无日记"
        gossips_text = "暂无听说的消息"
        relations_map: dict[str, int] = {}
        relation_types: dict[str, str] = {}
        nearby_characters: list[dict[str, Any]] = []
        recent_actions: list[dict[str, Any]] = []
        graph_fact_lines: list[str] = []
        current_location = state.get("location")
        cache_miss_fetched = False
        nearby_entity_ids: list[UUID] = []
        async with db.session() as session:
            # 优先加载关系与当前同场景邻里，使下方情景记忆检索可融合「在场实体链接」第 3 路 RRF 信号
            try:
                rels = await RelationRepository(session).get_relations(character_id)
                relations_map = {str(r.target_id): r.strength for r in rels}
                relation_types = {str(r.target_id): r.relationship_type for r in rels}
            except Exception as e:
                await session.rollback()
                logger.warning(
                    "relations_load_failed_continue",
                    character_id=str(character_id),
                    error=str(e),
                )

            if current_location:
                try:
                    others = await CharacterRepository(session).get_characters_by_location(
                        location=current_location,
                        exclude_id=character_id,
                    )
                    for other_char, other_state in others:
                        oid = str(other_char.id)
                        nearby_entity_ids.append(other_char.id)
                        rel_type = relation_types.get(oid, "stranger")
                        rel_strength = relations_map.get(oid, 0)

                        personality = (other_char.traits or {}).get("personality", [])
                        personality_text = "、".join(personality) if isinstance(personality, list) else str(personality)

                        nearby_characters.append(
                            {
                                "id": oid,
                                "name": other_char.name,
                                "personality": personality_text,
                                "mood": other_state.mood,
                                "relationship_type": rel_type,
                                "strength": rel_strength,
                                "current_action": (other_state.current_action or {}).get("action_name")
                                if other_state.current_action
                                else None,
                            }
                        )
                except Exception as e:
                    await session.rollback()
                    logger.warning(
                        "nearby_characters_query_failed_continue",
                        character_id=str(character_id),
                        location=current_location,
                        error=str(e),
                    )

            effective_cached = cached_memories
            effective_cache_outcome = prefetched_cache_outcome
            if nearby_entity_ids and query_vec and settings.memory_retrieval_cache_ttl_seconds > 0:
                ent_cache_key = retrieval_cache_key(
                    character_id,
                    query_vec,
                    10,
                    query_text=query,
                    co_present_character_ids=nearby_entity_ids,
                )
                effective_cached = get_local_retrieval_cache(ent_cache_key)
                effective_cache_outcome = "hit_local" if effective_cached is not None else None

            if effective_cached is not None:
                if effective_cache_outcome is not None:
                    MEMORY_RETRIEVE_CACHE_TOTAL.labels(outcome=effective_cache_outcome).inc()
                memories = effective_cached
            elif query_vec:
                if ret_cache_key is not None:
                    MEMORY_RETRIEVE_CACHE_TOTAL.labels(outcome="miss").inc()
                try:
                    mem_repo = MemoryRepository(session)
                    retrieval_service = RetrievalService(self.llm, mem_repo)
                    try:
                        memories = await retrieval_service.search_with_vec(
                            character_id,
                            query_vec,
                            top_k=10,
                            query_text=query,
                            co_present_character_ids=nearby_entity_ids or None,
                            use_cache=False,
                        )
                    except TypeError:
                        memories = await retrieval_service.search_with_vec(
                            character_id, query_vec, top_k=10, query_text=query
                        )
                    cache_miss_fetched = True
                except Exception as e:
                    await session.rollback()
                    logger.warning(
                        "memory_retrieval_failed_continue",
                        character_id=str(character_id),
                        error=str(e),
                    )
            world_event_lines: list[str] = []
            world_events_text = "暂无近期世界动态"
            try:
                # 优先展示进行中的 Story Director 微事件与节日（附带目标场景强联动与实时限量库存提示）
                world_event_lines.extend(
                    format_active_event_lines(parsed_active_events, limited_stocks, current_location)
                )

                raw_tick = str(world.get("tick_id", "0") or "0").strip().strip('"')
                try:
                    current_tick = int(raw_tick) if raw_tick else 0
                except ValueError:
                    current_tick = 0
                if current_tick > 0:
                    notable = await WorldEventRepository(session).get_recent_notable(current_tick)
                    if notable:
                        world_event_lines.extend(
                            f"- [Tick {e.tick_id}] {e.event_type}: {str(e.payload)[:120]}" for e in notable
                        )
                # 叠加广场公告板（人类远方笔友发布的近期小镇话题，以 <user_fact> 边界隔离）
                world_event_lines.extend(format_bulletin_lines(raw_bulletins))
                if world_event_lines:
                    world_events_text = "\n".join(world_event_lines[:6])
            except Exception as e:
                await session.rollback()
                logger.warning(
                    "world_events_load_failed_continue",
                    character_id=str(character_id),
                    error=str(e),
                )

            # 加载近 5 次历史动作，供反重复多样性提示使用（复用单短会话，零额外连接）
            try:
                past_actions = await ActionRepository(session).get_by_character(character_id, limit=5)
                recent_actions = [
                    {
                        "action_id": a.action_id,
                        "action_name": a.action_name,
                        "location": a.location,
                    }
                    for a in past_actions
                ]
            except Exception as e:
                await session.rollback()
                logger.warning(
                    "recent_actions_load_failed_continue",
                    character_id=str(character_id),
                    error=str(e),
                )

            try:
                refs: list[Reflection] = []
                if query_vec:
                    refs = await ReflectionRepository(session).search_semantic(character_id, query_vec, limit=5)
                if len(refs) < 5:
                    seen_ids = {r.id for r in refs}
                    recent = await ReflectionRepository(session).get_by_character(character_id, limit=5)
                    refs.extend(r for r in recent if r.id not in seen_ids)
                refs = refs[:5]
                if refs:
                    reflections_text = "\n".join(f"- {r.content[:_DECISION_ITEM_MAX_CHARS]}" for r in refs)
            except Exception as e:
                await session.rollback()
                logger.warning(
                    "reflections_load_failed_continue",
                    character_id=str(character_id),
                    error=str(e),
                )

            try:
                latest_diary = await DiaryRepository(session).get_latest(character_id, period="day")
                if latest_diary and latest_diary.content:
                    diary_text = latest_diary.content[:300]
            except Exception as e:
                await session.rollback()
                logger.warning(
                    "diary_load_failed_continue",
                    character_id=str(character_id),
                    error=str(e),
                )

            # 加载近期传闻作为社交话题提示注入（以 <hearsay> 标记低可信二手来源，防延迟提示注入）
            try:
                gossips = await MemoryRepository(session).fetch_recent_gossip(character_id, hours=24, limit=2)
                if gossips:
                    gossips_text = "\n".join(f"- <hearsay>{g}</hearsay>" for g in gossips)
            except Exception as e:
                await session.rollback()
                logger.warning(
                    "gossip_context_load_failed_continue",
                    character_id=str(character_id),
                    error=str(e),
                )

            # 叠加 PG 双时态语义事实账本 + SQL-native 2-hop 共同熟人桥梁（复用同短会话）
            try:
                from src.memory.fact_ledger_service import CharacterFactService

                focus_names = [str(n["name"]) for n in nearby_characters if n.get("name")]
                focus_ids = list(nearby_entity_ids)
                graph_lines = await CharacterFactService(session).build_graph_context(
                    character_id,
                    focus_names=focus_names or None,
                    focus_ids=focus_ids or None,
                    limit=4,
                )
                if graph_lines:
                    graph_fact_lines = list(graph_lines)
                    world_event_lines.extend(graph_lines)
                    world_events_text = "\n".join(world_event_lines[:8])
            except Exception as e:
                await session.rollback()
                logger.debug(
                    "character_fact_graph_load_failed_continue",
                    character_id=str(character_id),
                    error=str(e),
                )

        if cache_miss_fetched and query_vec and memories:
            await set_cached_retrieval_results(
                self.redis,
                character_id,
                query_vec,
                10,
                memories,
                query_text=query,
                co_present_character_ids=nearby_entity_ids or None,
            )

        known_users_text = "（暂无认识的用户）"
        try:
            pm_service = PersonMemoryService(session_factory=db.session)
            known_users_text = await pm_service.get_top_users_context(character_id) or "（暂无认识的用户）"
        except Exception as e:
            logger.warning(
                "known_users_query_failed_continue",
                character_id=str(character_id),
                error=str(e),
            )

        # 事务外纯确定性计算信念加权场景引力推荐（零额外 LLM/DB/Redis 开销）
        scene_gravity_hints = compute_scene_gravity_hints(
            character_id=character_id,
            character=character,
            state=state,
            world=world,
            world_now=world_now,
            hour_now=hour_now,
            current_location=current_location,
            scene_runtime_map=scene_runtime_map,
            relations_map=relations_map,
            plans=plans,
            graph_fact_lines=graph_fact_lines,
            parsed_active_events=parsed_active_events,
            limited_stocks=limited_stocks,
        )

        return {
            **base_context,
            "memories": memories,
            "reflections": reflections_text,
            "diary": diary_text,
            "recent_gossip": gossips_text,
            "world_events": world_events_text,
            "plans": plans,
            "recent_actions": recent_actions,
            "nearby_characters": nearby_characters,
            "relations": relations_map,
            "known_users": known_users_text,
            "scene_gravity_hints": scene_gravity_hints,
        }

    @trace_span("character.perceive")
    async def _perceive(self, character_id: UUID) -> dict[str, Any]:
        """完整感知入口（轻量读取 + 重感知补全）。"""
        base = await self._perceive_light(character_id)
        return await self._enrich_perception(character_id, base)
