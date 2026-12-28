"""Character Tick 动作事务执行与热缓存写回 Mixin（从 core/character/tick.py 抽离）。

所有外部依赖与仓储类经 `src.core.character.tick` 动态解析，100% 兼容既有单测 monkeypatch。
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from src.actions import ActionRegistry, DecisionResult
from src.actions.base import apply_cost_fields
from src.config import settings
from src.core.character.decision_builder import _MAX_DYNAMIC_DURATION
from src.core.clock import compute_action_end_time
from src.core.state_codec import encode_state_mapping
from src.core.world.evolutions.scene_evolution import VISITORS_KEY
from src.db.models import ActionRecord, CharacterStateHistory, OutboxEvent
from src.modules.town.schema import SceneType
from src.observability.tracing import trace_span

logger = get_logger(__name__)


class ActionExecutionMixin:
    """负责动作前置校验、动态耗时修正、连续情绪演化、PG 事务提交与 Redis fencing 写回。"""

    redis: Redis
    registry: ActionRegistry

    if TYPE_CHECKING:

        @staticmethod
        def _current_world_hour(context: dict[str, Any]) -> int | None: ...

        @staticmethod
        def _world_time_from_context(context: dict[str, Any]) -> datetime | None: ...

        @staticmethod
        def _current_is_workday(context: dict[str, Any]) -> bool: ...

        @staticmethod
        def _weather_move_multiplier(context: dict[str, Any]) -> float: ...

        async def _handle_character_chat(
            self,
            character_id: UUID,
            decision: DecisionResult,
            context: dict[str, Any],
            *,
            lock_lost: asyncio.Event | None = None,
        ) -> str | None: ...

        async def _handle_group_activity(
            self,
            character_id: UUID,
            decision: DecisionResult,
            context: dict[str, Any],
            session_factory: Any | None = None,
            *,
            lock_lost: asyncio.Event | None = None,
        ) -> str | None: ...

        async def _apply_pending_artifacts(
            self,
            session: AsyncSession,
            character_id: UUID,
            context: dict[str, Any],
        ) -> None: ...

    async def _apply_duration_modifiers(self, context: dict[str, Any], base_duration: int) -> int:
        """非移动动作的动态耗时修正（天气、拥挤度、体力、情绪），结果钳制在 [1, _MAX_DYNAMIC_DURATION]。"""
        import src.core.character.tick as tick_mod

        calculator = tick_mod.get_duration_calculator()
        scene_loader = tick_mod.get_scene_loader()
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
        """执行 Action - 事务化写入 PG 后经 fencing CAS 刷新 Redis 热缓存。"""
        import src.core.character.tick as tick_mod

        lost = lock_lost if lock_lost is not None else asyncio.Event()
        if lost.is_set():
            await self._compensate_pending_story_stock(context)
            logger.warning("character_tick_aborted_lock_lost", character_id=str(character_id))
            return

        start_perf = time.perf_counter()
        action_def = self.registry.get(decision.action)
        if not action_def:
            await self._compensate_pending_story_stock(context)
            logger.error("action_not_found", action=decision.action)
            tick_mod.ACTION_EXECUTION_TOTAL.labels(action_id=decision.action, status="failed").inc()
            return

        def _record_discrepancy(kind: str, intended: str, detail: str, severity: float) -> None:
            if not settings.action_awareness_enabled:
                return
            context.setdefault("action_discrepancies", []).append(
                {
                    "kind": kind,
                    "intended_action": intended,
                    "detail": detail,
                    "severity": severity,
                }
            )
            from src.observability.metrics import ACTION_DISCREPANCY_TOTAL

            ACTION_DISCREPANCY_TOTAL.labels(kind=kind).inc()

        try:
            chat_dialogue: str | None = None
            if decision.action == "chat_with":
                chat_dialogue = await self._handle_character_chat(character_id, decision, context, lock_lost=lost)
                if chat_dialogue is None:
                    logger.warning("chat_with_failed_fallback_to_wait", character_id=str(character_id))
                    _record_discrepancy(
                        "chat_unavailable",
                        "chat_with",
                        "本想找同场朋友聊聊天，但对方暂时没空或已经离开",
                        0.45,
                    )
                    decision = decision.model_copy(update={"action": "wait", "params": {}})
                    action_def = self.registry.get(decision.action)
                    if action_def is None:
                        await self._compensate_pending_story_stock(context)
                        logger.error("fallback_wait_action_not_found", character_id=str(character_id))
                        tick_mod.ACTION_EXECUTION_TOTAL.labels(action_id="chat_with", status="failed").inc()
                        return

            group_narrative: str | None = None
            if decision.action == "group_activity":
                group_narrative = await self._handle_group_activity(character_id, decision, context, lock_lost=lost)
                if group_narrative is None:
                    logger.warning("group_activity_failed_fallback_to_wait", character_id=str(character_id))
                    _record_discrepancy(
                        "group_unavailable",
                        "group_activity",
                        "本想组织大家一起小聚，但没能凑齐同伴",
                        0.4,
                    )
                    decision = decision.model_copy(update={"action": "wait", "params": {}})
                    action_def = self.registry.get(decision.action)
                    if action_def is None:
                        await self._compensate_pending_story_stock(context)
                        logger.error("fallback_wait_action_not_found", character_id=str(character_id))
                        tick_mod.ACTION_EXECUTION_TOTAL.labels(action_id="group_activity", status="failed").inc()
                        return

            move_total_minutes: int | None = None
            if decision.action == "move":
                movement_system = tick_mod.get_movement_system()
                if movement_system is None:
                    logger.warning(
                        "move_rejected_fallback_to_wait",
                        character_id=str(character_id),
                        reason="movement_system_not_initialized",
                    )
                    _record_discrepancy("move_rejected", "move", "想出门换个地方，但暂时无法动身", 0.3)
                    decision = decision.model_copy(update={"action": "wait", "params": {}})
                    action_def = self.registry.get(decision.action)
                    if action_def is None:
                        await self._compensate_pending_story_stock(context)
                        logger.error("fallback_wait_action_not_found", character_id=str(character_id))
                        tick_mod.ACTION_EXECUTION_TOTAL.labels(action_id="move", status="failed").inc()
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
                        scene_loader_ref = tick_mod.get_scene_loader()
                        target_scene_obj = scene_loader_ref.get_scene(target) if scene_loader_ref is not None else None
                        target_label = target_scene_obj.name if target_scene_obj is not None else (target or "目的地")
                        _record_discrepancy(
                            "move_rejected",
                            "move",
                            f"本想前往{target_label}，但{move_result.reason or '暂时无法前往'}",
                            0.55,
                        )
                        decision = decision.model_copy(update={"action": "wait", "params": {}})
                        action_def = self.registry.get(decision.action)
                        if action_def is None:
                            await self._compensate_pending_story_stock(context)
                            logger.error("fallback_wait_action_not_found", character_id=str(character_id))
                            tick_mod.ACTION_EXECUTION_TOTAL.labels(action_id="move", status="failed").inc()
                            return
                    else:
                        move_total_minutes = move_result.total_minutes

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

            changes = apply_cost_fields(new_state, action_def)
            new_state.update(changes)

            if action_def.executor is not None:
                executor_changes = action_def.executor(new_state, decision.params)
                if executor_changes:
                    new_state.update(executor_changes)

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

                tool_mood_override = context.pop("tool_mood_override", None)
                if tool_mood_override or new_state.get("mood") != context["state"].get("mood"):
                    cur_v, cur_a = mood_to_vector(tool_mood_override or new_state.get("mood"))

                discrepancies = context.get("action_discrepancies") or []
                discrepancy_severity = (
                    max((float(d.get("severity") or 0.0) for d in discrepancies), default=0.0)
                    if settings.action_awareness_enabled and discrepancies
                    else 0.0
                )
                next_v, next_a, next_mood = evolve_emotion(
                    cur_v,
                    cur_a,
                    baseline=baseline,
                    action_id=decision.action,
                    stamina=int(new_state.get("stamina", 80) or 0),
                    satiety=int(new_state.get("satiety", 60) or 0),
                    relation_delta=int(context.get("last_relation_delta", 0) or 0),
                    discrepancy_severity=discrepancy_severity,
                )
                new_state["mood_valence"] = next_v
                new_state["mood_arousal"] = next_a
                new_state["mood"] = next_mood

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
        except Exception:
            await self._compensate_pending_story_stock(context)
            tick_mod.ACTION_EXECUTION_TOTAL.labels(action_id=decision.action, status="failed").inc()
            raise

        if lost.is_set():
            await self._compensate_pending_story_stock(context)
            logger.warning("character_tick_aborted_lock_lost", character_id=str(character_id))
            return

        try:
            async with tick_mod.db.session() as session:
                action_repo = tick_mod.ActionRepository(session)
                char_repo = tick_mod.CharacterRepository(session)

                related_ids: list[UUID] = []
                if decision.action == "chat_with":
                    target_id = decision.params.get("target_character_id")
                    if target_id:
                        try:
                            related_ids = [UUID(str(target_id))]
                        except (ValueError, TypeError):
                            related_ids = []

                discrepancy_notes = [
                    str(d.get("detail") or "") for d in (context.get("action_discrepancies") or []) if d.get("detail")
                ]
                action_result_text = chat_dialogue or group_narrative
                if not action_result_text and discrepancy_notes:
                    action_result_text = f"[预期偏差] {'；'.join(dict.fromkeys(discrepancy_notes))}"

                record = ActionRecord(
                    character_id=character_id,
                    action_id=action_def.id,
                    action_name=action_def.name,
                    params=decision.params,
                    reason=decision.reason,
                    result=action_result_text,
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
                tick_mod.OUTBOX_EVENTS_TOTAL.labels(event_type="character.action_executed", status="recorded").inc()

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
                plan_repo = tick_mod.PlanRepository(session)
                if decision.plan_changes:
                    await tick_mod.PlanChangeApplier.apply_changes(
                        plan_repo, character_id, decision.plan_changes, completed_out=completed_plans
                    )

                plan_world_now = self._world_time_from_context(context)

                if settings.plan_auto_progress_enabled and decision.action != "wait":
                    try:
                        await tick_mod.PlanChangeApplier.auto_progress(
                            plan_repo,
                            character_id,
                            decision,
                            world_time=plan_world_now,
                        )
                    except Exception as e:
                        logger.warning("plan_auto_progress_failed", character_id=str(character_id), error=str(e))

                try:
                    if decision.action != "wait" and plan_world_now is not None:
                        await tick_mod.PlanChangeApplier.auto_complete(
                            plan_repo,
                            character_id,
                            decision,
                            location=new_state.get("location"),
                            world_time=plan_world_now,
                            completed_out=completed_plans,
                        )
                except Exception as e:
                    logger.warning("plan_auto_complete_failed", character_id=str(character_id), error=str(e))

                if decision.create_plan_changes:
                    await tick_mod.PlanChangeApplier.create_plans(
                        plan_repo,
                        character_id,
                        decision.create_plan_changes,
                        world_time=plan_world_now,
                    )

                await self._apply_pending_artifacts(session, character_id, context)

            # 主 PG 事务已提交，清除待补偿的限量/常规商品库存记录（后续失败不再回滚已入账的购买）
            context.pop("pending_story_stock_consumptions", None)
            context.pop("pending_market_stock_consumptions", None)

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

            for deferred_graph in context.pop("post_commit_relation_graphs", []):
                try:
                    await deferred_graph.flush_cache()
                except Exception as exc:
                    logger.warning("post_commit_relation_cache_flush_failed", error=str(exc))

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

            if decision.action != "wait" and self.redis is not None:
                from src.core.wakeup import compute_clock_multiplier_from_world, schedule_character_wakeup

                await schedule_character_wakeup(
                    self.redis,
                    character_id,
                    duration_minutes=duration,
                    clock_multiplier=compute_clock_multiplier_from_world(context.get("world")),
                )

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

            context["post_state"] = new_state

            old_location = context["state"].get("location")
            new_location = new_state.get("location")
            scene_loader = tick_mod.get_scene_loader()
            if decision.action == "move" and new_location and old_location != new_location:
                if scene_loader is not None:
                    await scene_loader.record_movement(str(character_id), str(old_location), str(new_location))
                else:
                    if old_location:
                        remaining = await self.redis.hincrby(VISITORS_KEY, str(old_location), -1)
                        if remaining <= 0:
                            await self.redis.hdel(VISITORS_KEY, str(old_location))
                    await self.redis.hincrby(VISITORS_KEY, str(new_location), 1)

            tick_mod.ACTION_EXECUTION_TOTAL.labels(action_id=decision.action, status="success").inc()
            tick_mod.ACTION_EXECUTION_DURATION.labels(action_id=decision.action).observe(
                time.perf_counter() - start_perf
            )
            logger.info("action_executed", character_id=str(character_id), action=decision.action, duration=duration)
        except Exception:
            await self._compensate_pending_story_stock(context)
            tick_mod.ACTION_EXECUTION_TOTAL.labels(action_id=decision.action, status="failed").inc()
            raise

    async def _compensate_pending_story_stock(self, context: dict[str, Any]) -> int:
        """PG 主事务回滚或失锁中止时，归还 ReAct 期已预扣的限量微事件与常规市场商品库存。"""
        pending_story = context.pop("pending_story_stock_consumptions", None) or []
        pending_market = context.pop("pending_market_stock_consumptions", None) or []
        if not pending_story and not pending_market:
            return 0

        restored = 0
        if pending_story and self.redis is not None:
            from src.core.world.story_director import restore_story_stock

            for event_id, qty in pending_story:
                try:
                    if await restore_story_stock(self.redis, str(event_id), int(qty)) is not None:
                        restored += 1
                        logger.info("story_stock_compensated_on_abort", event_id=str(event_id), quantity=int(qty))
                except Exception as exc:
                    logger.warning("story_stock_compensation_failed", event_id=str(event_id), error=str(exc))

        if pending_market:
            from src.tools.shop import restore_market_resource_inventory

            for resource_key, qty in pending_market:
                try:
                    if await restore_market_resource_inventory(str(resource_key), int(qty)) is not None:
                        restored += 1
                        logger.info(
                            "market_stock_compensated_on_abort", resource_key=str(resource_key), quantity=int(qty)
                        )
                except Exception as exc:
                    logger.warning("market_stock_compensation_failed", resource_key=str(resource_key), error=str(exc))
        return restored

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
            logger.warning("redis_state_write_failed_retrying", character_id=str(character_id), error=str(first_error))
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
            logger.warning("redis_state_write_fenced_rejected", character_id=str(character_id))
            lock_lost.set()
            return False
        return True
