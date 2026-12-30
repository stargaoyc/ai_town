"""Character Tick - 角色行为决策与执行闭环

五阶段流程：
1. 感知环境：读取角色状态、世界状态、记忆
2. 候选过滤：ActionRegistry.get_candidates(state)
3. LLM 决策：结构化输出 DecisionResult
4. 执行 Action：事务化执行，更新状态
5. 记忆沉淀：写入 MemoryEpisode + 反思检查

并发控制：
- 使用 asyncio.Semaphore 限制并发 Tick 数量
- 使用 Redis 分布式锁避免同一角色重复 Tick
"""

import asyncio
import time
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from redis.asyncio import Redis
from structlog import get_logger

from src.actions import Action, ActionRegistry, DecisionResult
from src.config import settings
from src.core.character.action_runner import ActionExecutionMixin
from src.core.character.actor import ActorEvent
from src.core.character.decision_builder import (
    _ACTIVITY_LABELS,
    _MAX_DYNAMIC_DURATION,
    _action_param_hint,
    _build_schedule_text,
    _clamp_dynamic_duration,
    _resolve_action_id,
    _schema_example,
    build_decision_schema,
    format_decision_sections,
    format_personality_with_growth,
)
from src.core.character.memory_pipeline import (
    build_memory_content,
    compute_action_importance,
    should_persist_memory,
)
from src.core.character.perception import (
    PerceptionMixin,
    _world_hour,
    _world_time_from_world,
)
from src.core.character.plan_applier import PlanChangeApplier as PlanChangeApplier
from src.core.character.react import _TOOL_MEMORY_IMPORTANCE, ReactMixin
from src.core.character.social import SocialMixin
from src.core.character.system1 import DecisionPath, _safe_stat, evaluate_fast_path
from src.core.clock import parse_world_hour as _parse_world_hour
from src.core.locks import release_lock, watch_locks
from src.core.world.evolutions.weather_evolution import WEATHER_IMPACT
from src.cost_control import CircuitOpen
from src.db.models import Character
from src.db.repositories import (
    ActionRepository as ActionRepository,
)
from src.db.repositories import (
    CharacterRepository as CharacterRepository,
)
from src.db.repositories import (
    MemoryRepository as MemoryRepository,
)
from src.db.repositories import (
    PlanRepository as PlanRepository,
)
from src.db.session import db as db
from src.llm import LLMClient, PromptTemplates
from src.llm.client import bind_cost_scope, clear_cost_scope
from src.memory import EpisodeService, ReflectionService
from src.modules.relation.graph import RelationGraph
from src.observability.langfuse_tracing import end_tick_trace, start_tick_trace
from src.observability.metrics import (
    ACTION_EXECUTION_DURATION as ACTION_EXECUTION_DURATION,
)
from src.observability.metrics import (
    ACTION_EXECUTION_TOTAL as ACTION_EXECUTION_TOTAL,
)
from src.observability.metrics import (
    CHARACTER_TICK_DURATION,
    CHARACTER_TICK_TOTAL,
    DECISION_PATH_TOTAL,
    MEMORY_WRITE_GATED_TOTAL,
)
from src.observability.metrics import (
    OUTBOX_EVENTS_TOTAL as OUTBOX_EVENTS_TOTAL,
)
from src.observability.tracing import trace_span
from src.runtime import (
    get_duration_calculator as get_duration_calculator,
)
from src.runtime import (
    get_movement_system as get_movement_system,
)
from src.runtime import (
    get_scene_loader as get_scene_loader,
)
from src.runtime import (
    get_schedule_system as get_schedule_system,
)
from src.tools import ToolRegistry

logger = get_logger(__name__)


# Re-export 保持既有导入路径与测试 monkeypatch 目标兼容
__all__ = [
    "ACTION_EXECUTION_DURATION",
    "ACTION_EXECUTION_TOTAL",
    "ActionRepository",
    "CharacterRepository",
    "CharacterTickEngine",
    "EpisodeService",
    "MemoryRepository",
    "OUTBOX_EVENTS_TOTAL",
    "PlanChangeApplier",
    "PlanRepository",
    "RelationGraph",
    "ToolRegistry",
    "_ACTIVITY_LABELS",
    "_MAX_DYNAMIC_DURATION",
    "_TOOL_MEMORY_IMPORTANCE",
    "_action_param_hint",
    "_build_schedule_text",
    "_clamp_dynamic_duration",
    "_resolve_action_id",
    "_schema_example",
    "db",
    "get_duration_calculator",
    "get_movement_system",
    "get_scene_loader",
    "get_schedule_system",
]


class CharacterTickEngine(PerceptionMixin, SocialMixin, ReactMixin, ActionExecutionMixin):
    """角色 Tick 引擎 - 管理所有角色的行为闭环"""

    SEMAPHORE: asyncio.Semaphore | None = None  # 并发控制信号量
    SEMAPHORE_LIMIT: int = 0  # 当前信号量容量（用于检测 character_max_concurrent 热更新）
    LOCK_PREFIX = "char:tick:lock:"  # 角色锁前缀
    LOCK_TTL = 30  # 锁 TTL（秒）

    def __init__(
        self,
        redis: Redis,
        registry: ActionRegistry,
        llm: LLMClient,
        prompts: PromptTemplates,
    ):
        """初始化 Tick 引擎

        Args:
            redis: Redis 客户端（用于分布式锁和状态缓存）
            registry: Action 注册表
            llm: LLM 客户端
            prompts: Prompt 模板管理器
        """
        self.redis = redis
        self.registry = registry
        self.llm = llm
        self.prompts = prompts

        self._ensure_semaphore()

    async def handle_actor_event(self, character_id: UUID, event: ActorEvent) -> None:
        """Virtual Actor 邮箱回调：按事件类型转发至角色闭环。"""
        await self.tick_character(character_id, has_interrupt=event.is_interrupt)

    @trace_span("character.tick")
    async def tick_character(self, character_id: UUID, *, has_interrupt: bool = False) -> None:
        """执行单个角色的 Tick（分布式锁 + 并发信号量 + 双系统闭环）。"""
        lock_key = f"{self.LOCK_PREFIX}{character_id}"
        lock_token = uuid4().hex

        acquired = await self.redis.set(lock_key, lock_token, ex=self.LOCK_TTL, nx=True)
        if not acquired:
            logger.debug("character_tick_skipped", character_id=str(character_id))
            return

        bind_cost_scope(character_id=str(character_id))
        renew_stop = asyncio.Event()
        lock_lost = asyncio.Event()
        watchdog = asyncio.create_task(
            watch_locks(self.redis, renew_stop, {lock_key: lock_token}, self.LOCK_TTL, lock_lost=lock_lost)
        )

        try:
            semaphore = self._ensure_semaphore()
            async with semaphore:
                await self._execute_tick(
                    character_id,
                    lock_lost=lock_lost,
                    lock_key=lock_key,
                    lock_token=lock_token,
                    has_interrupt=has_interrupt,
                )
        except CircuitOpen:
            logger.warning("character_tick_skipped_circuit_open", character_id=str(character_id))
        finally:
            clear_cost_scope()
            renew_stop.set()
            with suppress(asyncio.CancelledError):
                await watchdog
            try:
                await release_lock(self.redis, lock_key, lock_token)
            except Exception:
                logger.warning("character_tick_lock_release_failed", character_id=str(character_id))

    @classmethod
    def _ensure_semaphore(cls) -> asyncio.Semaphore:
        """确保信号量容量与 character_max_concurrent 配置一致（热更新生效点）

        重建瞬间旧信号量仍被持有中的协程引用，短暂双信号量无害：
        旧引用随协程结束释放，新请求全部走新信号量。
        """
        if cls.SEMAPHORE is None or cls.SEMAPHORE_LIMIT != settings.character_max_concurrent:
            cls.SEMAPHORE = asyncio.Semaphore(settings.character_max_concurrent)
            cls.SEMAPHORE_LIMIT = settings.character_max_concurrent
            logger.info(
                "character_tick_semaphore_rebuilt",
                max_concurrent=settings.character_max_concurrent,
            )
        return cls.SEMAPHORE

    async def _execute_tick(
        self,
        character_id: UUID,
        *,
        lock_lost: asyncio.Event,
        lock_key: str,
        lock_token: str,
        has_interrupt: bool = False,
    ) -> None:
        """角色单轮事件闭环：感知 -> 耗时/System1 门控 -> (System2 ReAct) -> 执行 -> 沉淀。"""
        logger.info("character_tick_start", character_id=str(character_id))

        start_perf = time.perf_counter()
        cid = str(character_id)
        final_action = "skipped"

        start_tick_trace(cid)
        try:
            # 1. 轻量预检：仅读实时状态与基础档案，不触发 Embedding 与向量检索
            context = await self._perceive_light(character_id)

            # O(1) 检查是否存在待回复的跨角色会话（作为唤醒 System 2 的中断信号）
            has_pending_social = False
            try:
                from src.memory.social_conversation import SocialConversationService

                has_pending_social = bool(await SocialConversationService().pending_for(cid))
            except Exception as e:
                logger.warning("pending_conversation_probe_failed", character_id=cid, error=str(e))

            # 2. 候选过滤
            candidates = self.registry.get_candidates(context["state"], scene=context["state"].get("location"))
            if not candidates:
                logger.warning("no_candidates", character_id=cid)
                return

            # 2.5 动作耗时门控与 System 1 快路径判定（在重感知与 Embedding 之前截断）
            world_now = self._world_time_from_context(context)
            schedule_system = get_schedule_system()
            is_sleeping_hour = False
            if schedule_system is not None:
                traits = getattr(context["character"], "traits", None) or {}
                schedule_name = schedule_system.get_schedule_from_traits(traits)
                is_sleeping_hour = schedule_system.is_sleeping(schedule_name, _world_hour(context["world"]))

            fast_outcome = evaluate_fast_path(
                state=context["state"],
                candidates=candidates,
                world_now=world_now,
                is_sleeping_hour=is_sleeping_hour,
                has_interrupt=has_interrupt or has_pending_social,
            )
            DECISION_PATH_TOTAL.labels(path=fast_outcome.path.value).inc()

            if fast_outcome.path == DecisionPath.SKIP_BUSY:
                final_action = "busy_continue"
                logger.debug("character_tick_skipped_busy", character_id=cid, reason=fast_outcome.reason)
                return

            # 3. 决策分流：System 1 零 LLM/零向量检索 vs System 2 完整感知与 ReAct
            if fast_outcome.path == DecisionPath.SYSTEM1 and fast_outcome.decision is not None:
                decision = fast_outcome.decision
                logger.info(
                    "character_system1_decision",
                    character_id=cid,
                    action=decision.action,
                    trigger=fast_outcome.reason,
                )
            else:
                context = await self._enrich_perception(character_id, context)

                if has_pending_social:
                    try:
                        await self._handle_pending_conversations(character_id, context, lock_lost=lock_lost)
                    except TypeError:
                        await self._handle_pending_conversations(character_id, context)
                    except Exception as e:
                        logger.warning("pending_conversation_step_failed", character_id=cid, error=str(e))

                if any(a.id == "group_activity" for a in candidates):
                    if len(context.get("nearby_characters") or []) < 2:
                        candidates = [a for a in candidates if a.id != "group_activity"]
                if not candidates:
                    logger.warning("no_candidates", character_id=cid)
                    return

                decision = await self._decide(character_id, context, candidates, [])
                decision = await self._run_react_loop(character_id, context, candidates, decision, lock_lost=lock_lost)
                if lock_lost.is_set():
                    logger.warning("character_tick_aborted_lock_lost", character_id=cid)
                    return
                decision = await self._maybe_structured_encounter(character_id, decision, context, lost=lock_lost)

            if lock_lost.is_set():
                logger.warning("character_tick_aborted_lock_lost", character_id=cid)
                return

            final_action = decision.action

            # 4. 执行 Action（单事务写 PG + Outbox，随后更新 Redis 缓存）
            await self._execute_action(
                character_id,
                decision,
                context,
                lock_lost=lock_lost,
                lock_key=lock_key,
                lock_token=lock_token,
            )

            # 5. 记忆沉淀
            if lock_lost.is_set():
                logger.warning("character_tick_aborted_lock_lost", character_id=cid)
                return
            await self._memorize(character_id, decision, context)

            # 5.5 传闻传播
            try:
                if lock_lost.is_set():
                    logger.warning("character_tick_aborted_lock_lost", character_id=cid)
                    return
                await self._propagate_gossip(character_id)
            except Exception as e:
                logger.warning("gossip_tick_failed", character_id=cid, error=str(e), exc_info=True)

            # 6. 主动分享
            if decision.proactive_share_intent:
                try:
                    await self._maybe_proactive_share(character_id, decision, context)
                except Exception as e:
                    logger.warning("proactive_share_tick_failed", character_id=cid, error=str(e), exc_info=True)

            tick_elapsed = time.perf_counter() - start_perf
            CHARACTER_TICK_DURATION.observe(tick_elapsed)
            CHARACTER_TICK_TOTAL.labels(character_id=cid).inc()
            logger.info("character_tick_end", character_id=cid, action=decision.action)
        finally:
            # 兜底补偿：若 ReAct 阶段预扣了限量/常规商品库存，但随后因失锁/异常/早退未能完成 PG 主事务提交，则归还库存
            if (
                "context" in locals()
                and isinstance(context, dict)
                and (
                    context.get("pending_story_stock_consumptions") or context.get("pending_market_stock_consumptions")
                )
            ):
                try:
                    await self._compensate_pending_story_stock(context)
                except Exception as comp_exc:
                    logger.warning(
                        "tick_pending_stock_compensation_failed",
                        character_id=cid,
                        error=str(comp_exc),
                    )
            tick_ms = int((time.perf_counter() - start_perf) * 1000)
            end_tick_trace(action=final_action, duration_ms=tick_ms)

    async def _maybe_structured_encounter(
        self,
        character_id: UUID,
        decision: DecisionResult,
        context: dict[str, Any],
        *,
        lost: asyncio.Event,
    ) -> DecisionResult:
        """结构化相遇：空闲时按概率发起同场景闲聊并写入冷却键。"""
        if lost.is_set() or not settings.social_encounter_enabled or decision.action != "wait":
            return decision
        # 遵守 chat_with 前置条件：显式给出社交能量且不足 10 时不强行触发偶遇闲聊（兼容带引号/浮点字符串）
        state = context.get("state") or {}
        if "social_energy" in state and _safe_stat(state, "social_energy", 50) < 10:
            return decision
        nearby = context.get("nearby_characters") or []
        idle_targets = [n for n in nearby if not n.get("current_action")]
        if not idle_targets:
            return decision

        import random

        if random.random() >= settings.social_encounter_probability:
            return decision

        cooldown_key = f"char:{character_id}:encounter:cooldown"
        if await self.redis.get(cooldown_key) is not None:
            return decision

        target = random.choice(idle_targets)
        logger.info(
            "structured_encounter_triggered",
            character_id=str(character_id),
            target_id=target["id"],
            nearby_count=len(idle_targets),
        )
        try:
            await self.redis.set(cooldown_key, "1", ex=settings.social_encounter_cooldown_seconds)
        except Exception as e:
            logger.warning("encounter_cooldown_set_failed", error=str(e))
        return decision.model_copy(
            update={
                "action": "chat_with",
                "reason": f"偶遇{target['name']}，主动打个招呼聊聊天",
                "params": {"target_character_id": target["id"]},
                "duration": 30,
            }
        )

    @trace_span("character.decide")
    async def _decide(
        self,
        character_id: UUID,
        context: dict[str, Any],
        candidates: list[Action],
        tool_observations: list[dict[str, Any]] | None = None,
    ) -> DecisionResult:
        """LLM 决策 - 结构化输出（ReAct 模式）

        使用 PromptTemplates.render() 生成决策 Prompt
        调用 LLMClient.structured_output() 获取结构化结果

        ReAct 循环：当 LLM 决策为 use_tool 时，执行工具后将结果加入 tool_observations，
        再次调用本方法让 LLM 基于工具结果推理下一步行动。

        Args:
            character_id: 角色 ID
            context: 感知环境结果
            candidates: 候选 Action 列表
            tool_observations: 前序工具调用的观察结果（ReAct 模式）

        Returns:
            DecisionResult: 决策结果
        """
        character = context["character"]
        state = context["state"]
        world = context["world"]

        sections = format_decision_sections(
            character=character,
            state=state,
            world=world,
            context=context,
            candidates=candidates,
        )

        # 构建工具列表文本（无启用工具时 formatter 返回 None，整段跳过工具说明）
        tool_registry = ToolRegistry()
        tools_text = await tool_registry.format_tools_for_prompt()

        schema = build_decision_schema()

        # 分层渲染决策 Prompt：静态前缀走 system_prompt 激活 Prefix Caching，动态上下文走 user prompt
        personality_text = format_personality_with_growth(getattr(character, "traits", None), sep=", ")
        backstory_text = character.backstory or "无"
        output_example = _schema_example(schema)
        system_prompt: str | None = None
        if self.prompts.has_system("decision"):
            system_prompt = self.prompts.render_system(
                "decision",
                name=character.name,
                personality=personality_text,
                backstory=backstory_text,
                output_json_example=output_example,
            )

        mood_for_prompt = str(state.get("mood") or "平静")
        if (
            settings.continuous_emotion_enabled
            and state.get("mood_valence") is not None
            and state.get("mood_arousal") is not None
        ):
            from src.core.character.emotion import describe_emotion

            try:
                mv = float(str(state["mood_valence"]).strip().strip('"'))
                ma = float(str(state["mood_arousal"]).strip().strip('"'))
                mood_for_prompt = f"{mood_for_prompt}（{describe_emotion(mv, ma)}）"
            except (TypeError, ValueError):
                pass

        prompt = self.prompts.render(
            "decision",
            name=character.name,
            personality=personality_text,
            backstory=backstory_text,
            location=state.get("location", "未知"),
            energy=state.get("stamina", 50),
            satiety=state.get("satiety", 50),
            mood=mood_for_prompt,
            world_time=world.get("world_time", datetime.now(UTC).isoformat()),
            weather=world.get("weather", "sunny"),
            scenes=sections["scenes"],
            schedule=sections["schedule"],
            memories=sections["memories"],
            reflections=context.get("reflections", "暂无高层认知"),
            diary=context.get("diary", "暂无日记"),
            gossips=context.get("recent_gossip", "暂无听说的消息"),
            world_events=context.get("world_events", "暂无近期世界动态"),
            plans=sections["plans"],
            recent_actions=sections["recent_actions"],
            candidates=sections["candidates"],
            nearby_characters=sections["nearby_characters"],
            person_memory=context.get("known_users", "（暂无认识的用户）"),
            output_json_example=output_example,
        )

        if tools_text is not None:
            prompt += self.prompts.render("decision_tools", tools_text=tools_text)

        if tool_observations:
            from src.security.prompt_guard import check_injection

            obs_lines = []
            for i, obs in enumerate(tool_observations, 1):
                success_tag = "成功" if obs.get("success") else "失败"
                result_str = str(obs.get("result") or obs.get("error") or "")[:800]
                safe_result, _pattern = check_injection(result_str)
                if not safe_result:
                    result_str = "[检测到潜在注入内容，已屏蔽]"
                obs_lines.append(
                    f"<observation>{i}. 调用 {obs['tool_name']}({obs.get('tool_args', {})}) "
                    f"[{success_tag}]\n   结果: {result_str}</observation>"
                )
            prompt += self.prompts.render("decision_react", observations=chr(10).join(obs_lines))

        if system_prompt:
            try:
                result = await self.llm.structured_output(prompt, schema, model="chat", system_prompt=system_prompt)
            except TypeError:
                result = await self.llm.structured_output(prompt, schema, model="chat")
        else:
            result = await self.llm.structured_output(prompt, schema, model="chat")

        # 验证 Action ID 合法性（use_tool 保留字豁免逻辑收敛在 _resolve_action_id）
        action_id = _resolve_action_id(result.get("action"), candidates)

        # 防御性处理 LLM 返回值类型
        # 注意：LLM 可能返回 "planChanges": null，此时 dict.get() 返回 None 而非默认值 []
        raw_plan_changes = result.get("planChanges") or []
        plan_changes = [pc if isinstance(pc, dict) else {"description": str(pc)} for pc in raw_plan_changes]

        raw_creates = result.get("createPlanChanges") or []
        create_plan_changes = [pc for pc in raw_creates if isinstance(pc, dict)]

        raw_share_intent = result.get("proactiveShareIntent", False)
        proactive_share_intent = bool(raw_share_intent) if raw_share_intent is not None else False

        clamped_duration = _clamp_dynamic_duration(result.get("duration"))

        return DecisionResult(
            action=action_id,
            reason=str(result.get("reason") or ""),
            params=result.get("params") or {},
            duration=clamped_duration,
            plan_changes=plan_changes,
            create_plan_changes=create_plan_changes,
            proactive_share_intent=proactive_share_intent,
        )

    @staticmethod
    def _current_world_hour(context: dict[str, Any]) -> int | None:
        """从世界状态解析当前虚拟小时；解析失败返回 None（移动校验跳过开放时间检查）"""
        return _parse_world_hour(str(context.get("world", {}).get("world_time") or ""))

    @staticmethod
    def _world_time_from_context(context: dict[str, Any]) -> datetime | None:
        """从上下文解析当前虚拟世界时间。"""
        return _world_time_from_world(context.get("world") or {})

    @staticmethod
    def _current_is_workday(context: dict[str, Any]) -> bool:
        """从虚拟世界时钟推导是否工作日（周一至五），解析失败按工作日处理。"""
        dt = _world_time_from_world(context.get("world") or {})
        return dt.weekday() < 5 if dt is not None else True

    @staticmethod
    def _weather_move_multiplier(context: dict[str, Any]) -> float:
        """当前天气的移动耗时倍率，无记录时返回 1.0。"""
        weather = str(context.get("world", {}).get("weather") or "").strip().strip('"').lower()
        impact = WEATHER_IMPACT.get(weather)
        return impact["move_multiplier"] if impact else 1.0

    @staticmethod
    def _build_memory_content(
        character_name: str,
        state: dict[str, Any],
        decision: DecisionResult,
        *,
        discrepancies: list[dict[str, Any]] | None = None,
    ) -> str:
        """委托 memory_pipeline.build_memory_content 生成差异化叙事记忆正文。"""
        return build_memory_content(character_name, state, decision, discrepancies=discrepancies)

    @staticmethod
    def _should_persist_memory(decision: DecisionResult, context: dict[str, Any], importance: int) -> bool:
        """委托 memory_pipeline.should_persist_memory 执行显著性门禁判断。"""
        return should_persist_memory(decision, context, importance)

    @trace_span("memory.write")
    async def _memorize(self, character_id: UUID, decision: DecisionResult, context: dict[str, Any]) -> None:
        """记忆沉淀：计算重要度 -> 显著性门禁 -> 写入 MemoryEpisode -> 触发反思检查。"""
        character = context["character"]
        state = context.get("post_state") or context["state"]
        discrepancies = context.get("action_discrepancies") or None

        importance = compute_action_importance(decision, discrepancies=discrepancies)

        if not self._should_persist_memory(decision, context, importance):
            MEMORY_WRITE_GATED_TOTAL.labels(action_id=decision.action).inc()
            logger.debug(
                "memory_write_gated",
                character_id=str(character_id),
                action=decision.action,
                importance=importance,
            )
            return

        memory_content = self._build_memory_content(character.name, state, decision, discrepancies=discrepancies)
        nearby = context.get("nearby_characters") or []
        related_ids = [UUID(n["id"]) for n in nearby if n.get("id")]

        # 若启用 LLM 重要度评分，先在数据库事务外完成评分，绝不持数据库连接等待 HTTP RTT
        scored_importance = importance
        if settings.memory_llm_scoring_enabled and character.name:
            scorer = EpisodeService(self.llm, MemoryRepository(None), prompts=self.prompts)  # type: ignore[arg-type]
            scored_importance = await scorer.score_importance_with_llm(
                character_name=character.name,
                content=memory_content,
                action_id=decision.action,
                reason=decision.reason,
                mood=state.get("mood"),
                location=state.get("location"),
                fallback_importance=importance,
            )

        # 阶段一（短会话）：仅写入 MemoryEpisode 后立即提交并释放数据库连接
        saved_episode = None
        async with db.session() as session:
            mem_repo = MemoryRepository(session)
            episode_service = EpisodeService(self.llm, mem_repo, prompts=self.prompts)
            saved_episode = await episode_service.create_episode(
                character_id,
                memory_content,
                action_id=decision.action,
                location=state.get("location"),
                importance=scored_importance,
                character_name=character.name,
                reason=decision.reason,
                mood=state.get("mood"),
                related_characters=related_ids,
                skip_llm_scoring=True,
            )

        # 阶段 1.5（异步预存储推理 / EDU）：高重要度事件在后台以低价 utility 模型拆解为结构化三元组落入 character_facts
        if (
            saved_episode is not None
            and settings.pre_storage_reasoning_enabled
            and scored_importance >= settings.pre_storage_min_importance
        ):
            try:
                from src.memory.pre_storage_reasoning import schedule_pre_storage_reasoning

                schedule_pre_storage_reasoning(
                    session_factory=db.session,
                    llm=self.llm,
                    character_id=character_id,
                    character_name=character.name,
                    content=memory_content,
                    importance=scored_importance,
                    location=state.get("location"),
                    mood=state.get("mood"),
                    nearby_characters=nearby,
                    prompts=self.prompts,
                )
            except Exception as exc:
                logger.debug("pre_storage_edu_schedule_failed", character_id=str(character_id), error=str(exc))

        # 阶段二（短会话读 → 事务外 LLM/Embed → 短会话写）：解耦反思与记忆写入事务
        await ReflectionService.run_reflection_short_txn(
            session_factory=db.session,
            llm=self.llm,
            character_id=character_id,
            major_importance=scored_importance,
            prompts=self.prompts,
            redis=self.redis,
        )

        logger.debug(
            "memory_created",
            character_id=str(character_id),
            action=decision.action,
        )

    async def tick_all_active(
        self,
        characters: list[Character] | None = None,
        *,
        has_interrupt: bool = False,
    ) -> list[tuple[Character, BaseException | None]]:
        """并发执行所有活跃角色的 Tick

        Args:
            characters: 可选，外部已查询的活跃角色列表；None 时自行查询。
                主循环传入以复用查询结果并获取逐角色执行结果。
            has_interrupt: 为 True 时绕过忙碌门控（供管理端强制 Tick 使用）。

        Returns:
            (character, exception) 列表；exception 为 None 表示该角色 Tick 成功
        """
        if characters is None:
            async with db.session() as session:
                char_repo = CharacterRepository(session)
                characters = await char_repo.get_active_characters()

        logger.info("tick_all_start", count=len(characters), has_interrupt=has_interrupt)

        results = await asyncio.gather(
            *(
                self.tick_character(char.id, has_interrupt=True) if has_interrupt else self.tick_character(char.id)
                for char in characters
            ),
            return_exceptions=True,
        )

        logger.info("tick_all_end", count=len(characters))
        return list(zip(characters, results, strict=True))
