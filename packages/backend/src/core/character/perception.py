"""Character Tick 感知组装 - PerceptionMixin

仅负责只读装配角色决策上下文，不含状态写入。
虚拟时钟解析统一委托 src.core.clock。
"""

from typing import Any
from uuid import UUID

from redis.asyncio import Redis
from structlog import get_logger

from src.config import settings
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


def format_limited_stock_hint(limited_item: dict[str, Any], remaining: int | None) -> str:
    """将 Story Director 限量活动商品的实时剩余库存格式化为决策提示语。"""
    item_name = str(limited_item.get("name") or limited_item.get("item_id") or "限定商品")
    item_id = str(limited_item.get("item_id") or "")
    price = max(1, int(limited_item.get("base_price", 50)))
    daily_stock = max(1, int(limited_item.get("daily_stock", 3)))
    left = max(0, remaining) if remaining is not None else daily_stock
    if left <= 0:
        return f"【限量商品「{item_name}」今日已售罄，可和朋友聊聊扑空的遗憾】"
    id_part = f"item_id={item_id}, " if item_id else ""
    if left == 1:
        return (
            f"【限量商品「{item_name}」({id_part}{price}金币) "
            "仅剩最后 1 份！若在场且感兴趣可尽快用 shop.buy_item 抢购】"
        )
    return f"【限量商品「{item_name}」({id_part}{price}金币) 今日限量剩余 {left} 份，先到先得】"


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

        # 先在 DB 会话外生成语义查询向量，避免持数据库连接等待外部 HTTP RTT
        hour_now = _world_hour(world)
        time_band = "凌晨" if hour_now < 6 else "上午" if hour_now < 12 else "下午" if hour_now < 18 else "晚上"
        plan_titles = "、".join(p.title for p in plans[:3]) if plans else "无"
        query = (
            f"{character.name}在{state.get('location')}，{time_band}，"
            f"情绪{state.get('mood', '平静')}，计划：{plan_titles}，最近的经历与相关往事"
        )
        memories: list[dict[str, Any]] = []
        query_vec: list[float] = []
        try:
            query_vec = await self.llm.embed(query)
        except Exception as e:
            logger.warning(
                "memory_retrieval_failed_continue",
                character_id=str(character_id),
                error=str(e),
            )

        # 事务外一次性从 L1 内存或 Redis pipeline 预取进行中事件、广场公告板与短 TTL 检索缓存
        raw_active_ev: dict[Any, Any] = {}
        raw_bulletins: list[Any] = []
        cached_memories: list[dict[str, Any]] | None = None
        prefetched_cache_outcome: str | None = None
        ret_cache_key = (
            retrieval_cache_key(character_id, query_vec, 10, query_text=query)
            if query_vec and settings.memory_retrieval_cache_ttl_seconds > 0
            else None
        )
        need_redis_ret_cache = False
        if ret_cache_key is not None:
            cached_memories = get_local_retrieval_cache(ret_cache_key)
            if cached_memories is not None:
                prefetched_cache_outcome = "hit_local"
            elif hasattr(self.redis, "get"):
                need_redis_ret_cache = True
        try:
            from src.core.world.evolutions.event_evolution import EVENTS_KEY

            if hasattr(self.redis, "pipeline") and hasattr(self.redis, "lrange"):
                rpipe = self.redis.pipeline(transaction=False)
                rpipe.hgetall(EVENTS_KEY)
                rpipe.lrange("town:bulletin", 0, 2)
                if need_redis_ret_cache and ret_cache_key is not None:
                    rpipe.get(ret_cache_key)
                pipe_res = await rpipe.execute()
                raw_active_ev = pipe_res[0] or {}
                raw_bulletins = pipe_res[1] or []
                if need_redis_ret_cache and len(pipe_res) >= 3:
                    cached_memories = deserialize_retrieval_rows(pipe_res[2])
                    if cached_memories is not None and ret_cache_key is not None:
                        put_local_retrieval_cache(ret_cache_key, cached_memories)
                        prefetched_cache_outcome = "hit_redis"
            else:
                if hasattr(self.redis, "hgetall"):
                    raw_active_ev = await self.redis.hgetall(EVENTS_KEY)
                if hasattr(self.redis, "lrange"):
                    raw_bulletins = await self.redis.lrange("town:bulletin", 0, 2)
                if need_redis_ret_cache and ret_cache_key is not None:
                    cached_memories = deserialize_retrieval_rows(await self.redis.get(ret_cache_key))
                    if cached_memories is not None:
                        put_local_retrieval_cache(ret_cache_key, cached_memories)
                        prefetched_cache_outcome = "hit_redis"
        except Exception:
            raw_active_ev = {}
            raw_bulletins = []
            if need_redis_ret_cache:
                cached_memories = None
                prefetched_cache_outcome = None

        # 事务外解析活跃事件并批量预取限量活动真实剩余库存（供决策 Prompt 注入稀缺性提示）
        parsed_active_events: list[tuple[str, dict[str, Any]]] = []
        limited_stocks: dict[str, int] = {}
        if raw_active_ev:
            import json as _json

            for raw_ek, raw_ev in raw_active_ev.items():
                try:
                    ek = raw_ek.decode("utf-8") if isinstance(raw_ek, bytes | bytearray) else str(raw_ek)
                    ev_text = raw_ev.decode("utf-8") if isinstance(raw_ev, bytes | bytearray) else str(raw_ev)
                    ev_obj = _json.loads(ev_text)
                    if isinstance(ev_obj, dict) and ev_obj.get("name"):
                        eid = str(ev_obj.get("id") or ek)
                        parsed_active_events.append((eid, ev_obj))
                except Exception:
                    continue

            limited_eids = [eid for eid, ev_obj in parsed_active_events if isinstance(ev_obj.get("limited_item"), dict)]
            if limited_eids and hasattr(self.redis, "get"):
                try:
                    from src.core.world.story_director import get_story_event_stock, story_stock_key

                    if hasattr(self.redis, "pipeline"):
                        spipe = self.redis.pipeline(transaction=False)
                        for eid in limited_eids:
                            spipe.get(story_stock_key(eid))
                        stock_raws = await spipe.execute()
                        for eid, raw_val in zip(limited_eids, stock_raws, strict=True):
                            if raw_val is not None:
                                text_val = (
                                    raw_val.decode("utf-8") if isinstance(raw_val, bytes | bytearray) else str(raw_val)
                                )
                                limited_stocks[eid] = max(0, int(text_val))
                    else:
                        for eid in limited_eids:
                            val = await get_story_event_stock(self.redis, eid, fallback=None)
                            if val is not None:
                                limited_stocks[eid] = val
                except Exception:
                    limited_stocks = {}

        # 事务外一次性预取全镇场景拥挤度与在场成员快照（供 CitySim / AgentSociety 2 信念加权引力打分，单次 pipeline）
        scene_runtime_map: dict[str, tuple[float, list[str]]] = {}
        if settings.scene_gravity_enabled:
            try:
                from src.runtime import get_scene_loader

                loader_for_gravity = get_scene_loader()
                if loader_for_gravity is not None and hasattr(loader_for_gravity, "get_all_scenes_runtime"):
                    scene_runtime_map = await loader_for_gravity.get_all_scenes_runtime()
            except Exception as exc:
                logger.debug("scene_gravity_runtime_prefetch_failed", error=str(exc))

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
                try:
                    if parsed_active_events:
                        from src.runtime import get_scene_loader

                        scene_loader = get_scene_loader()
                        for eid, ev_obj in parsed_active_events:
                            ev_scene = str(ev_obj.get("scene") or "").strip()
                            ev_desc = str(ev_obj.get("description") or "")[:90]
                            lim_obj = ev_obj.get("limited_item")
                            stock_tag = (
                                format_limited_stock_hint(lim_obj, limited_stocks.get(eid))
                                if isinstance(lim_obj, dict)
                                else ""
                            )
                            if ev_scene:
                                scene_obj = scene_loader.get_scene(ev_scene) if scene_loader is not None else None
                                scene_label = scene_obj.name if scene_obj is not None else ev_scene
                                here_tag = "（就在你当前所在场景！）" if ev_scene == current_location else ""
                                world_event_lines.append(
                                    f"- [小镇进行中事件 @ {scene_label}({ev_scene})] "
                                    f"{ev_obj['name']}：{ev_desc}{here_tag}{stock_tag}"
                                )
                            else:
                                world_event_lines.append(f"- [小镇进行中节日] {ev_obj['name']}：{ev_desc}{stock_tag}")
                except Exception as exc:
                    logger.debug("perception_active_events_format_failed", error=str(exc))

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
                try:
                    if raw_bulletins:
                        import json as _json

                        for item in raw_bulletins:
                            text_item = item.decode("utf-8") if isinstance(item, bytes | bytearray) else str(item)
                            parsed_b = _json.loads(text_item)
                            if isinstance(parsed_b, dict) and parsed_b.get("title"):
                                content_b = str(parsed_b.get("content") or "")[:80]
                                world_event_lines.append(
                                    f"- [广场公告] <user_fact>{parsed_b['title']}：{content_b}</user_fact>"
                                )
                except Exception as exc:
                    logger.debug("perception_bulletin_format_failed", error=str(exc))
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

        # 事务外纯确定性计算 CitySim / AgentSociety 2 信念加权场景引力推荐（零额外 LLM/DB/Redis 开销）
        scene_gravity_hints = ""
        if settings.scene_gravity_enabled and current_location:
            try:
                from src.core.character.scene_gravity import format_scene_gravity_hints, rank_scenes_by_gravity
                from src.core.world.evolutions.weather_evolution import WEATHER_IMPACT
                from src.runtime import get_scene_loader

                gravity_loader = get_scene_loader()
                if gravity_loader is not None:
                    weather_str = str(world.get("weather") or "sunny").strip().strip('"') or "sunny"
                    impact = WEATHER_IMPACT.get(weather_str)
                    move_mult = float(impact["move_multiplier"]) if impact else 1.0
                    is_workday = world_now.weekday() < 5 if world_now is not None else True
                    ranked_scenes = rank_scenes_by_gravity(
                        current_location=str(current_location),
                        scenes=gravity_loader.get_all_scenes(),
                        scene_loader=gravity_loader,
                        scene_runtime=scene_runtime_map,
                        relations_map=relations_map,
                        state=state,
                        character_traits=getattr(character, "traits", None),
                        character_occupation=getattr(character, "occupation", None),
                        plans=plans,
                        fact_texts=graph_fact_lines,
                        active_events=parsed_active_events,
                        limited_stocks=limited_stocks,
                        hour=hour_now,
                        is_workday=is_workday,
                        weather=weather_str,
                        weather_move_multiplier=move_mult,
                        top_k=3,
                    )
                    scene_gravity_hints = format_scene_gravity_hints(ranked_scenes)
            except Exception as exc:
                logger.debug("scene_gravity_rank_failed_continue", character_id=str(character_id), error=str(exc))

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
