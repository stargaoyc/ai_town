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
from src.actions.base import apply_cost_fields
from src.config import settings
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
from src.core.character.plan_applier import PlanChangeApplier
from src.core.character.react import _TOOL_MEMORY_IMPORTANCE, ReactMixin
from src.core.character.social import SocialMixin
from src.core.character.system1 import DecisionPath, evaluate_fast_path
from src.core.clock import compute_action_end_time
from src.core.clock import parse_world_hour as _parse_world_hour
from src.core.locks import release_lock, watch_locks
from src.core.state_codec import encode_state_mapping
from src.core.world.evolutions.scene_evolution import VISITORS_KEY
from src.core.world.evolutions.weather_evolution import WEATHER_IMPACT
from src.cost_control import CircuitOpen
from src.db.models import ActionRecord, Character, CharacterStateHistory, OutboxEvent
from src.db.repositories import (
    ActionRepository,
    CharacterRepository,
    MemoryRepository,
    PlanRepository,
)
from src.db.session import db
from src.llm import LLMClient, PromptTemplates
from src.llm.client import bind_cost_scope, clear_cost_scope
from src.memory import EpisodeService, ReflectionService
from src.modules.relation.graph import RelationGraph
from src.modules.town.schema import SceneType
from src.observability.langfuse_tracing import end_tick_trace, start_tick_trace
from src.observability.metrics import (
    ACTION_EXECUTION_DURATION,
    ACTION_EXECUTION_TOTAL,
    CHARACTER_TICK_DURATION,
    CHARACTER_TICK_TOTAL,
    DECISION_PATH_TOTAL,
    MEMORY_WRITE_GATED_TOTAL,
    OUTBOX_EVENTS_TOTAL,
)
from src.observability.tracing import trace_span
from src.runtime import get_duration_calculator, get_movement_system, get_scene_loader, get_schedule_system
from src.tools import ToolRegistry

logger = get_logger(__name__)


# Re-export 保持既有导入路径与测试 monkeypatch 目标兼容
__all__ = [
    "ActionRepository",
    "CharacterRepository",
    "CharacterTickEngine",
    "EpisodeService",
    "MemoryRepository",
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
    "get_schedule_system",
]


class CharacterTickEngine(PerceptionMixin, SocialMixin, ReactMixin):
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

        bind_cost_scope(character_id=str(character_id))

        acquired = await self.redis.set(lock_key, lock_token, ex=self.LOCK_TTL, nx=True)
        if not acquired:
            logger.debug("character_tick_skipped", character_id=str(character_id))
            clear_cost_scope()
            return

        renew_stop = asyncio.Event()
        lock_lost = asyncio.Event()
        watchdog = asyncio.create_task(
            watch_locks(self.redis, renew_stop, {lock_key: lock_token}, self.LOCK_TTL, lock_lost=lock_lost)
        )

        try:
            self._ensure_semaphore()
            semaphore = CharacterTickEngine.SEMAPHORE
            assert semaphore is not None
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
    def _ensure_semaphore(cls) -> None:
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
        if not settings.social_encounter_enabled or decision.action != "wait":
            return decision
        # 遵守 chat_with 前置条件：显式给出社交能量且不足 10 时不强行触发偶遇闲聊
        state = context.get("state") or {}
        if "social_energy" in state and int(state.get("social_energy") or 0) < 10:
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

            mood_for_prompt = (
                f"{mood_for_prompt}（{describe_emotion(float(state['mood_valence']), float(state['mood_arousal']))}）"
            )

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
            from src.security.prompt_guard import PromptGuard

            guard = PromptGuard()
            obs_lines = []
            for i, obs in enumerate(tool_observations, 1):
                success_tag = "成功" if obs.get("success") else "失败"
                result_str = str(obs.get("result") or obs.get("error") or "")[:800]
                safe_result, _pattern = guard.check_injection(result_str)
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
            reason=result.get("reason", ""),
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
        weather = str(context.get("world", {}).get("weather") or "")
        impact = WEATHER_IMPACT.get(weather)
        return impact["move_multiplier"] if impact else 1.0

    async def _apply_duration_modifiers(self, context: dict[str, Any], base_duration: int) -> int:
        """非移动动作的动态耗时修正（天气、拥挤度、体力、情绪），结果钳制在 [1, _MAX_DYNAMIC_DURATION]。"""
        calculator = get_duration_calculator()
        scene_loader = get_scene_loader()
        if calculator is None or scene_loader is None:
            return base_duration

        state = context["state"]
        location = str(state.get("location") or "")
        scene = scene_loader.get_scene(location)
        adjusted = calculator.calculate_duration(
            base_duration,
            weather=str(context.get("world", {}).get("weather") or "sunny"),
            is_outdoor=scene is not None and scene.type == SceneType.OUTDOOR,
            crowdedness=await scene_loader.get_crowdedness(location),
            stamina=int(state.get("stamina", 100)),
            mood=str(state.get("mood") or "calm"),
        )
        return max(1, min(_MAX_DYNAMIC_DURATION, adjusted))

    @trace_span("action.execute")
    async def _execute_action(
        self,
        character_id: UUID,
        decision: DecisionResult,
        context: dict[str, Any],
        *,
        lock_lost: asyncio.Event | None = None,
        lock_key: str | None = None,
        lock_token: str | None = None,
    ) -> None:
        """执行 Action - 事务化

        流程：
        1. 获取 Action 定义
        2. 计算状态变更
        3. 单一事务：写入 ActionRecord + 更新 PG 状态 + 写入 MemoryEpisode
        4. 更新 Redis 实时状态（持有锁时走 fencing 原子写）

        Args:
            character_id: 角色 ID
            decision: 决策结果
            context: 感知环境结果
            lock_lost: 看门狗失锁信号；缺省时视为未启用失锁闸口（保持既有直接调用方兼容）。
            lock_key: 保护本角色的锁键；与 lock_token 同时给出时 Redis 状态写入
                走 fencing CAS，锁易主即拒绝写入。缺省表示无锁场景（单测直接调用），
                此时不存在并发持有者，直接写入。
            lock_token: 锁持有者令牌（语义同上，须与 lock_key 成对给出）
                置位后在入口、chat_with 关系/记忆写入前、PG 事务前与 Redis 镜像写入前
                四处中止，保证失锁后不再发生任何 PG/Redis 状态写入——含 chat_with 的
                关系/记忆写入与工具暂存记忆
        """
        lost = lock_lost if lock_lost is not None else asyncio.Event()
        if lost.is_set():
            logger.warning("character_tick_aborted_lock_lost", character_id=str(character_id))
            return

        start_perf = time.perf_counter()
        action_def = self.registry.get(decision.action)
        if not action_def:
            logger.error("action_not_found", action=decision.action)

            ACTION_EXECUTION_TOTAL.labels(action_id=decision.action, status="failed").inc()
            return

        # 多智能体交互：chat_with 需要生成对话、更新关系、为双方写记忆
        # 在状态变更前执行，确保对话内容能写入 ActionRecord.result
        chat_dialogue: str | None = None
        if decision.action == "chat_with":
            chat_dialogue = await self._handle_character_chat(character_id, decision, context, lock_lost=lost)
            # 失败时降级为 wait，不阻塞 Tick
            if chat_dialogue is None:
                logger.warning(
                    "chat_with_failed_fallback_to_wait",
                    character_id=str(character_id),
                )
                decision = decision.model_copy(update={"action": "wait", "params": {}})
                action_def = self.registry.get(decision.action)
                if action_def is None:
                    logger.error("fallback_wait_action_not_found", character_id=str(character_id))

                    ACTION_EXECUTION_TOTAL.labels(action_id="chat_with", status="failed").inc()
                    return

        # 群体动力学·群活动：生成集体叙事并为所有参与者写共同经历记忆
        group_narrative: str | None = None
        if decision.action == "group_activity":
            group_narrative = await self._handle_group_activity(character_id, decision, context)
            if group_narrative is None:
                logger.warning(
                    "group_activity_failed_fallback_to_wait",
                    character_id=str(character_id),
                )
                decision = decision.model_copy(update={"action": "wait", "params": {}})
                action_def = self.registry.get(decision.action)
                if action_def is None:
                    logger.error("fallback_wait_action_not_found", character_id=str(character_id))

                    ACTION_EXECUTION_TOTAL.labels(action_id="group_activity", status="failed").inc()
                    return

        # move 决策先经 MovementSystem 校验（目标存在且连通、场景开放），失败降级为 wait。
        # LLM 幻觉的不存在场景在此被拦截，不再直接写入位置
        move_total_minutes: int | None = None
        if decision.action == "move":
            movement_system = get_movement_system()
            if movement_system is None:
                logger.warning(
                    "move_rejected_fallback_to_wait",
                    character_id=str(character_id),
                    reason="movement_system_not_initialized",
                )
                decision = decision.model_copy(update={"action": "wait", "params": {}})
                action_def = self.registry.get(decision.action)
                if action_def is None:
                    logger.error("fallback_wait_action_not_found", character_id=str(character_id))

                    ACTION_EXECUTION_TOTAL.labels(action_id="move", status="failed").inc()
                    return
            else:
                target = str(decision.params.get("target_scene") or "")
                current_location = str(context["state"].get("location") or "")
                move_result = await movement_system.calculate_move(
                    current_location,
                    target,
                    hour=self._current_world_hour(context),
                    is_workday=self._current_is_workday(context),
                    weather_move_multiplier=self._weather_move_multiplier(context),
                )
                if not move_result.success:
                    logger.warning(
                        "move_rejected_fallback_to_wait",
                        character_id=str(character_id),
                        from_scene=current_location,
                        to_scene=target,
                        reason=move_result.reason,
                    )
                    decision = decision.model_copy(update={"action": "wait", "params": {}})
                    action_def = self.registry.get(decision.action)
                    if action_def is None:
                        logger.error("fallback_wait_action_not_found", character_id=str(character_id))

                        ACTION_EXECUTION_TOTAL.labels(action_id="move", status="failed").inc()
                        return
                else:
                    move_total_minutes = move_result.total_minutes

        # 计算状态变更：
        # - move 使用移动矩阵的真实耗时（已在 MovementSystem 内乘天气移动倍率，
        #   不再经 DurationCalculator 二次修正——天气对移动只计费一次）
        # - 其余动作在基础/动态耗时之上叠加天气、拥挤度、体力与情绪修正
        # - LLM 动态时长仅在 Action 声明 allow_dynamic_duration 时生效，防止任意改时长
        if move_total_minutes is not None:
            duration = move_total_minutes
        else:
            if action_def.allow_dynamic_duration and decision.duration:
                duration = decision.duration
            else:
                duration = action_def.duration_minutes
            duration = await self._apply_duration_modifiers(context, duration)
        new_state = context["state"].copy()
        if isinstance(new_state.get("inventory"), dict):
            new_state["inventory"] = dict(new_state["inventory"])

        # 应用资源变更（使用 apply_cost_fields 辅助函数）

        changes = apply_cost_fields(new_state, action_def)
        new_state.update(changes)

        # executor 计算动作特有状态变更（如 move 的位置更新），返回值优先覆盖默认成本字段
        if action_def.executor is not None:
            executor_changes = action_def.executor(new_state, decision.params)
            if executor_changes:
                new_state.update(executor_changes)

        # 连续二维情绪演化（Valence-Arousal）：赋予情绪惯性与自然回落（零额外 LLM 调用）
        if settings.continuous_emotion_enabled:
            from src.core.character.emotion import evolve_emotion, mood_to_vector, personality_baseline

            character_obj = context.get("character")
            baseline = personality_baseline(getattr(character_obj, "traits", None))
            cur_v_raw = new_state.get("mood_valence")
            cur_a_raw = new_state.get("mood_arousal")
            if cur_v_raw is None or cur_a_raw is None:
                cur_v, cur_a = mood_to_vector(new_state.get("mood"))
            else:
                cur_v, cur_a = float(cur_v_raw), float(cur_a_raw)

            # 若本轮工具或动作 executor 已显式改写 mood，则先将向量锚定到该 mood 再叠加自然演进
            tool_mood_override = context.pop("tool_mood_override", None)
            if tool_mood_override or new_state.get("mood") != context["state"].get("mood"):
                cur_v, cur_a = mood_to_vector(tool_mood_override or new_state.get("mood"))

            next_v, next_a, next_mood = evolve_emotion(
                cur_v,
                cur_a,
                baseline=baseline,
                action_id=decision.action,
                stamina=int(new_state.get("stamina", 80) or 0),
                satiety=int(new_state.get("satiety", 60) or 0),
                relation_delta=int(context.get("last_relation_delta", 0) or 0),
            )
            new_state["mood_valence"] = next_v
            new_state["mood_arousal"] = next_a
            new_state["mood"] = next_mood

        # 动作截止时刻严格锚定在虚拟时钟轴上，供后续忙碌门控使用
        world_now = self._world_time_from_context(context) or datetime.now(UTC)
        action_end = compute_action_end_time(world_now, duration)
        new_state["current_action"] = {
            "action_id": decision.action,
            "action_name": action_def.name,
            "params": decision.params,
            "reason": decision.reason,
            "end_time": action_end.isoformat(),
            "virtual_end_time": action_end.isoformat(),
        }

        # 写 PG 前校验锁仍有效，避免决策/对话耗时超过 TTL 后双写
        if lost.is_set():
            logger.warning("character_tick_aborted_lock_lost", character_id=str(character_id))
            return

        # 事务化执行
        try:
            async with db.session() as session:
                action_repo = ActionRepository(session)
                char_repo = CharacterRepository(session)

                # 写入行为记录
                # chat_with 时附带对话内容与对方角色 ID（供回放与关系溯源）
                related_ids: list[UUID] = []
                if decision.action == "chat_with":
                    target_id = decision.params.get("target_character_id")
                    if target_id:
                        related_ids = [UUID(str(target_id))]

                record = ActionRecord(
                    character_id=character_id,
                    action_id=action_def.id,
                    action_name=action_def.name,
                    params=decision.params,
                    reason=decision.reason,
                    result=chat_dialogue or group_narrative,
                    duration_minutes=duration,
                    location=new_state.get("location", "unknown"),
                    related_characters=related_ids,
                    timestamp=datetime.now(UTC),
                )
                await action_repo.add(record)

                await char_repo.update_state(
                    character_id,
                    stamina=int(new_state["stamina"]) if new_state.get("stamina") is not None else None,
                    satiety=int(new_state["satiety"]) if new_state.get("satiety") is not None else None,
                    mood=new_state.get("mood"),
                    mood_valence=float(new_state["mood_valence"])
                    if new_state.get("mood_valence") is not None
                    else None,
                    mood_arousal=float(new_state["mood_arousal"])
                    if new_state.get("mood_arousal") is not None
                    else None,
                    money=int(new_state["money"]) if new_state.get("money") is not None else None,
                    phone_battery=int(new_state["phone_battery"])
                    if new_state.get("phone_battery") is not None
                    else None,
                    social_energy=int(new_state["social_energy"])
                    if new_state.get("social_energy") is not None
                    else None,
                    location=new_state.get("location"),
                    current_action=new_state.get("current_action"),
                    action_ends_at=action_end,
                    inventory=new_state.get("inventory"),
                )

                # 同事务写入领域事件 Outbox，供跨平面异步消费
                session.add(
                    OutboxEvent(
                        event_type="character.action_executed",
                        aggregate_type="character",
                        aggregate_id=str(character_id),
                        payload={
                            "action_id": action_def.id,
                            "location": new_state.get("location"),
                            "duration_minutes": duration,
                            "action_ends_at": action_end.isoformat(),
                        },
                    )
                )
                OUTBOX_EVENTS_TOTAL.labels(event_type="character.action_executed", status="recorded").inc()

                # 写入状态历史快照（支持前端状态趋势图表）

                history = CharacterStateHistory(
                    character_id=character_id,
                    location=new_state.get("location"),
                    stamina=int(new_state.get("stamina", 0) or 0),
                    satiety=int(new_state.get("satiety", 0) or 0),
                    mood=new_state.get("mood"),
                    money=int(new_state.get("money", 0) or 0),
                    phone_battery=int(new_state.get("phone_battery", 0) or 0),
                    social_energy=int(new_state.get("social_energy", 0) or 0),
                    action_id=decision.action,
                    recorded_at=datetime.now(UTC),
                )
                session.add(history)

                completed_plans: list[tuple[UUID, str]] = []
                # 应用 LLM 返回的计划变更
                if decision.plan_changes:
                    plan_repo = PlanRepository(session)
                    await PlanChangeApplier.apply_changes(
                        plan_repo, character_id, decision.plan_changes, completed_out=completed_plans
                    )

                plan_world_now = self._world_time_from_context(context)

                # 启发式计划进度推进与事件型计划自动完成（wait 不作为行动证据）
                if settings.plan_auto_progress_enabled and decision.action != "wait":
                    try:
                        plan_repo = PlanRepository(session)
                        await PlanChangeApplier.auto_progress(
                            plan_repo,
                            character_id,
                            decision,
                            world_time=plan_world_now,
                        )
                    except Exception as e:
                        logger.warning(
                            "plan_auto_progress_failed",
                            character_id=str(character_id),
                            error=str(e),
                        )

                try:
                    if decision.action != "wait" and plan_world_now is not None:
                        plan_repo = PlanRepository(session)
                        await PlanChangeApplier.auto_complete(
                            plan_repo,
                            character_id,
                            decision,
                            location=new_state.get("location"),
                            world_time=plan_world_now,
                            completed_out=completed_plans,
                        )
                except Exception as e:
                    logger.warning(
                        "plan_auto_complete_failed",
                        character_id=str(character_id),
                        error=str(e),
                    )

                # 应用 LLM 新建计划（character_id 服务端绑定，防止跨角色写入）
                if decision.create_plan_changes:
                    plan_repo = PlanRepository(session)
                    await PlanChangeApplier.create_plans(
                        plan_repo,
                        character_id,
                        decision.create_plan_changes,
                        world_time=plan_world_now,
                    )

                # 应用 ReAct 阶段暂存的工具产物（关系增量 / 工具记忆）：
                # 与 ActionRecord 同事务提交，任一失败整体回滚
                await self._apply_pending_artifacts(session, character_id, context)

            # 写 Redis 缓存前复核锁状态，失锁时放弃写入并交由后台对账收敛
            if lost.is_set():
                logger.warning("character_tick_aborted_lock_lost", character_id=str(character_id))
                return

            await self._write_redis_state_with_repair(
                self.redis,
                character_id,
                new_state,
                lock_key=lock_key,
                lock_token=lock_token,
                lock_lost=lost,
            )

            # 主 PG 事务提交后再统一刷新延迟暂存的 Redis 关系缓存，杜绝事务回滚留下脏关系缓存
            for deferred_graph in context.pop("post_commit_relation_graphs", []):
                try:
                    await deferred_graph.flush_cache()
                except Exception as exc:
                    logger.warning("post_commit_relation_cache_flush_failed", error=str(exc))

            # 主 PG 事务提交后再刷新双向送礼收礼方的 Redis 背包缓存，避免事务回滚产生幽灵缓存
            for recipient_id, target_inv in context.pop("post_commit_recipient_inventories", []):
                if self.redis is not None:
                    try:
                        await self.redis.hset(
                            f"char:{recipient_id}:state",
                            mapping=encode_state_mapping({"inventory": target_inv}),  # type: ignore[arg-type]
                        )
                    except Exception:
                        from src.core.reconcile import request_character_repair

                        await request_character_repair(self.redis, recipient_id)

            # 按本次动作虚拟耗时登记事件驱动精确唤醒时刻，减少未到期角色空转扫描
            if decision.action != "wait" and self.redis is not None:
                from src.core.wakeup import compute_clock_multiplier_from_world, schedule_character_wakeup

                await schedule_character_wakeup(
                    self.redis,
                    character_id,
                    duration_minutes=duration,
                    clock_multiplier=compute_clock_multiplier_from_world(context.get("world")),
                )

            # 若本轮有完成的计划绑定了用户聊天承诺，后台异步发送定向履约回信
            if completed_plans and self.redis is not None:
                from src.core.background import spawn_background
                from src.messaging.proactive_sharing import run_commitment_followup_if_any

                spawn_background(
                    run_commitment_followup_if_any(
                        character_id=character_id,
                        completed_plans=list(completed_plans),
                        action_summary=str(decision.reason or action_def.name),
                    ),
                    name=f"commitment_followup:{character_id}",
                )

            # 记录执行后状态供记忆沉淀使用
            context["post_state"] = new_state

            # 位置变化时经 SceneLoader 单一入口记账（成员名单 + 在场计数缓存）
            old_location = context["state"].get("location")
            new_location = new_state.get("location")
            scene_loader = get_scene_loader()
            if decision.action == "move" and new_location and old_location != new_location:
                if scene_loader is not None:
                    await scene_loader.record_movement(str(character_id), str(old_location), str(new_location))
                else:
                    # loader 缺失时退化为仅维护计数缓存（防负值漂移）
                    if old_location:
                        remaining = await self.redis.hincrby(VISITORS_KEY, str(old_location), -1)
                        if remaining <= 0:
                            await self.redis.hdel(VISITORS_KEY, str(old_location))
                    await self.redis.hincrby(VISITORS_KEY, str(new_location), 1)

            ACTION_EXECUTION_TOTAL.labels(action_id=decision.action, status="success").inc()
            ACTION_EXECUTION_DURATION.labels(action_id=decision.action).observe(time.perf_counter() - start_perf)

            logger.info(
                "action_executed",
                character_id=str(character_id),
                action=decision.action,
                duration=duration,
            )
        except Exception:
            ACTION_EXECUTION_TOTAL.labels(action_id=decision.action, status="failed").inc()
            raise

    @staticmethod
    async def _write_redis_state_with_repair(
        redis: Any,
        character_id: UUID,
        new_state: dict[str, Any],
        *,
        lock_key: str | None,
        lock_token: str | None,
        lock_lost: asyncio.Event,
    ) -> bool:
        """写入 Redis 实时状态缓存（持锁时走 fencing CAS，失败重试一次后入优先修复队列）。"""
        from src.core.locks import fenced_state_write
        from src.core.reconcile import request_character_repair

        mapping = encode_state_mapping(new_state)
        state_key = f"char:{character_id}:state"

        # 无锁场景（单测直接调用 _execute_action）：不存在并发持有者，无需 fencing
        if lock_key is None or lock_token is None:
            try:
                await redis.hset(state_key, mapping=mapping)
            except Exception as unfenced_error:
                logger.warning(
                    "redis_state_write_failed_unfenced",
                    character_id=str(character_id),
                    error=str(unfenced_error),
                )
                return False
            return True

        try:
            written = await fenced_state_write(redis, lock_key, lock_token, state_key, mapping)
        except Exception as first_error:
            logger.warning(
                "redis_state_write_failed_retrying",
                character_id=str(character_id),
                error=str(first_error),
            )
            await asyncio.sleep(1.0)
            try:
                written = await fenced_state_write(redis, lock_key, lock_token, state_key, mapping)
                if written:
                    logger.info("redis_state_write_recovered", character_id=str(character_id))
            except Exception as second_error:
                logger.error(
                    "redis_state_write_failed_enqueued_repair",
                    character_id=str(character_id),
                    error=str(second_error),
                    exc_info=True,
                )
                await request_character_repair(redis, character_id)
                return False
        if not written:
            # fencing 拒绝 = 锁已易主，另一实例正在推进同一角色。
            # 置位后本 Tick 的后续所有状态写入（含记忆）都会随之中止。
            logger.warning("redis_state_write_fenced_rejected", character_id=str(character_id))
            lock_lost.set()
            return False
        return True

    @staticmethod
    def _build_memory_content(character_name: str, state: dict[str, Any], decision: DecisionResult) -> str:
        """委托 memory_pipeline.build_memory_content 生成差异化叙事记忆正文。"""
        return build_memory_content(character_name, state, decision)

    @staticmethod
    def _should_persist_memory(decision: DecisionResult, context: dict[str, Any], importance: int) -> bool:
        """委托 memory_pipeline.should_persist_memory 执行显著性门禁判断。"""
        return should_persist_memory(decision, context, importance)

    @trace_span("memory.write")
    async def _memorize(self, character_id: UUID, decision: DecisionResult, context: dict[str, Any]) -> None:
        """记忆沉淀：计算重要度 -> 显著性门禁 -> 写入 MemoryEpisode -> 触发反思检查。"""
        character = context["character"]
        state = context.get("post_state") or context["state"]

        importance = compute_action_importance(decision)

        if not self._should_persist_memory(decision, context, importance):
            MEMORY_WRITE_GATED_TOTAL.labels(action_id=decision.action).inc()
            logger.debug(
                "memory_write_gated",
                character_id=str(character_id),
                action=decision.action,
                importance=importance,
            )
            return

        memory_content = self._build_memory_content(character.name, state, decision)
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
        async with db.session() as session:
            mem_repo = MemoryRepository(session)
            episode_service = EpisodeService(self.llm, mem_repo, prompts=self.prompts)
            await episode_service.create_episode(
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
