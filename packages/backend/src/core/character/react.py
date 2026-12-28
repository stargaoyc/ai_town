"""Character Tick ReAct 工具循环与产物事务应用模块（ReactMixin，从 tick.py 职责拆解）。"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from uuid import UUID

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from src.actions import Action, DecisionResult
from src.llm import LLMClient, PromptTemplates
from src.observability.tracing import set_agent_handoff_span_attributes, trace_span

logger = get_logger(__name__)

# 工具调用记忆默认重要度低于永久保留阈值（7），避免高频工具调用永久占满索引
_TOOL_MEMORY_IMPORTANCE = 6


class ReactMixin:
    """ReAct 工具执行循环、状态增量暂存与主事务产物落库 Mixin。"""

    redis: Redis
    llm: LLMClient
    prompts: PromptTemplates

    if TYPE_CHECKING:

        async def _decide(
            self,
            character_id: UUID,
            context: dict[str, Any],
            candidates: list[Action],
            tool_observations: list[dict[str, Any]] | None = None,
        ) -> DecisionResult: ...

    async def _run_react_loop(
        self,
        character_id: UUID,
        context: dict[str, Any],
        candidates: list[Action],
        decision: DecisionResult,
        *,
        lock_lost: asyncio.Event | None = None,
    ) -> DecisionResult:
        """ReAct 循环：工具调用 → 观察结果 → 再次决策（最多 3 轮，防止无限循环）。"""
        lost = lock_lost if lock_lost is not None else asyncio.Event()
        tool_observations: list[dict[str, Any]] = []

        for _react_iter in range(3):
            if decision.action != "use_tool" or lost.is_set():
                break

            tool_result = await self._execute_tool(character_id, decision, context, lock_lost=lost)
            if lost.is_set():
                logger.warning("react_loop_aborted_lock_lost", character_id=str(character_id))
                break
            effective_success = False
            if tool_result:
                inner = tool_result.get("result", tool_result)
                inner_failed = isinstance(inner, dict) and inner.get("success") is False
                effective_success = bool(tool_result.get("success", False)) and not inner_failed
                effective_error = inner.get("error") if inner_failed else tool_result.get("error")
                tool_observations.append(
                    {
                        "tool_name": decision.params.get("tool_name", ""),
                        "tool_args": decision.params.get("tool_args", {}),
                        "result": inner,
                        "success": effective_success,
                        "error": effective_error,
                    }
                )
            else:
                tool_observations.append(
                    {
                        "tool_name": decision.params.get("tool_name", ""),
                        "tool_args": decision.params.get("tool_args", {}),
                        "success": False,
                        "error": "missing tool_name",
                    }
                )

            if tool_result and effective_success and tool_result.get("state_mutating"):
                await self._apply_tool_deltas(character_id, tool_result.get("result", {}), context)

            decision = await self._decide(character_id, context, candidates, tool_observations)

        if decision.action == "use_tool":
            logger.warning(
                "react_max_iterations_reached",
                character_id=str(character_id),
                tool_observations=tool_observations,
            )
            decision.action = "wait"

        return decision

    @trace_span("tool.call")
    async def _execute_tool(
        self,
        character_id: UUID,
        decision: DecisionResult,
        context: dict[str, Any],
        *,
        lock_lost: asyncio.Event | None = None,
    ) -> dict[str, Any] | None:
        """通过本地 ToolRegistry 执行工具并将工具记忆暂存至主事务上下文。"""
        import src.core.character.tick as tick_mod

        lost = lock_lost if lock_lost is not None else asyncio.Event()
        tool_name = decision.params.get("tool_name", "")
        tool_args = decision.params.get("tool_args", {})

        if not tool_name:
            logger.warning("tool_call_no_tool_name", character_id=str(character_id))
            return None

        character = context["character"]
        logger.info(
            "tool_call_start",
            character_id=str(character_id),
            character_name=character.name,
            tool_name=tool_name,
            tool_args=tool_args,
        )

        tool_context = {
            "character_id": str(character_id),
            "state": context["state"],
            "relations": context.get("relations", {}),
        }

        registry = tick_mod.ToolRegistry()
        result = await registry.call_tool_with_context(tool_name, tool_args, tool_context)
        inner_result = result.get("result", {})
        inner_failed = isinstance(inner_result, dict) and inner_result.get("success") is False
        effective_ok = bool(result.get("success")) and not inner_failed
        set_agent_handoff_span_attributes(
            agent_id=str(character_id),
            agent_name=getattr(character, "name", None),
            tool_name=tool_name,
            outcome="success" if effective_ok else "failed",
        )

        if effective_ok:
            tool_result = inner_result
            logger.info(
                "tool_call_success",
                character_id=str(character_id),
                tool_name=tool_name,
                result_preview=str(tool_result)[:200],
            )
            if lost.is_set():
                logger.warning(
                    "tool_memory_staging_skipped_lock_lost",
                    character_id=str(character_id),
                    tool_name=tool_name,
                )
            else:
                context.setdefault("pending_tool_memories", []).append(
                    {
                        "content": f"[工具调用] {tool_name}({tool_args}) → {str(tool_result)[:500]}",
                        "location": context["state"].get("location"),
                        "reason": f"使用工具 {tool_name}",
                        "mood": context["state"].get("mood"),
                    }
                )
        else:
            error_text = str((inner_result.get("error") if inner_failed else result.get("error")) or "执行失败")
            logger.warning(
                "tool_call_failed",
                character_id=str(character_id),
                tool_name=tool_name,
                error=error_text,
            )
            # PIANO Action Awareness：捕捉工具扑空/受阻（含限量售罄、库存不足、余额不足、送礼被拒）反馈至情绪与记忆
            from src.config import settings as _cfg

            if _cfg.action_awareness_enabled and not lost.is_set():
                err_lower = error_text.lower()
                is_scarcity_miss = any(k in err_lower for k in ("售罄", "库存不足", "不足", "insufficient", "sold out"))
                context.setdefault("action_discrepancies", []).append(
                    {
                        "kind": "tool_failed",
                        "intended_action": f"tool:{tool_name}",
                        "detail": f"尝试调用 {tool_name} 失败（{error_text[:60]}）",
                        "severity": 0.55 if is_scarcity_miss else 0.35,
                    }
                )
                from src.observability.metrics import ACTION_DISCREPANCY_TOTAL

                ACTION_DISCREPANCY_TOTAL.labels(kind="tool_failed").inc()

        return result

    async def _apply_tool_deltas(
        self,
        character_id: UUID,
        tool_result: dict[str, Any],
        context: dict[str, Any],
    ) -> None:
        """将工具返回的状态 deltas 暂存至角色内存 state（不直写 Redis，统一由主事务落库）。"""
        state = context["state"]

        money_delta = tool_result.get("money_delta")
        if money_delta and isinstance(money_delta, int | float):
            current_money = int(state.get("money", 0) or 0)
            new_money = max(0, current_money + int(money_delta))
            state["money"] = new_money
            logger.info("tool_delta_money", character_id=str(character_id), delta=money_delta, new_money=new_money)

        inventory_delta = tool_result.get("inventory_delta")
        if inventory_delta and isinstance(inventory_delta, dict):
            current_inventory: dict[str, int] = dict(state.get("inventory") or {})
            for item_id, qty_change in inventory_delta.items():
                current_qty = int(current_inventory.get(item_id, 0) or 0)
                new_qty = max(0, current_qty + int(qty_change))
                if new_qty > 0:
                    current_inventory[item_id] = new_qty
                elif item_id in current_inventory:
                    del current_inventory[item_id]
            state["inventory"] = current_inventory
            logger.info(
                "tool_delta_inventory",
                character_id=str(character_id),
                delta=inventory_delta,
                new_inventory=current_inventory,
            )

        story_event_id = tool_result.get("story_event_id")
        market_resource_key = tool_result.get("market_resource_key")
        bought_qty = tool_result.get("quantity")
        valid_qty = isinstance(bought_qty, int) and not isinstance(bought_qty, bool) and bought_qty > 0
        if isinstance(story_event_id, str) and story_event_id and valid_qty:
            context.setdefault("pending_story_stock_consumptions", []).append((story_event_id, bought_qty))
        if isinstance(market_resource_key, str) and market_resource_key and valid_qty:
            context.setdefault("pending_market_stock_consumptions", []).append((market_resource_key, bought_qty))

        mood_delta = tool_result.get("mood_delta")
        if mood_delta and isinstance(mood_delta, str):
            state["mood"] = mood_delta
            context["tool_mood_override"] = mood_delta
            logger.info("tool_delta_mood", character_id=str(character_id), new_mood=mood_delta)

        relation_delta = tool_result.get("relation_strength_delta")
        target_id = tool_result.get("target_id")
        if relation_delta and target_id:
            delta_int = int(relation_delta)
            pending = context.setdefault("pending_relation_deltas", [])
            pending.append({"target_id": str(target_id), "delta": delta_int})
            context["last_relation_delta"] = int(context.get("last_relation_delta", 0) or 0) + delta_int
            logger.info(
                "tool_delta_relation_pending",
                character_id=str(character_id),
                target_id=str(target_id),
                delta=relation_delta,
            )

        recipient_inv = tool_result.get("recipient_inventory_delta")
        if recipient_inv and isinstance(recipient_inv, dict) and target_id:
            gifts = context.setdefault("pending_recipient_gifts", [])
            gifts.append(
                {
                    "target_id": str(target_id),
                    "inventory_delta": dict(recipient_inv),
                    "item_id": str(tool_result.get("item_id") or ""),
                    "item_name": str(tool_result.get("item_name") or tool_result.get("item_id") or "礼物"),
                    "location": str(state.get("location") or "unknown"),
                }
            )

    async def _apply_pending_artifacts(
        self,
        session: AsyncSession,
        character_id: UUID,
        context: dict[str, Any],
    ) -> None:
        """将 ReAct 阶段暂存的关系增量、双向送礼与工具记忆落入主事务（任一失败整体回滚）。"""
        import src.core.character.tick as tick_mod

        try:
            graph = tick_mod.RelationGraph(session, self.redis, defer_cache=True)
        except TypeError:
            graph = tick_mod.RelationGraph(session, self.redis)
        for item in context.get("pending_relation_deltas") or []:
            try:
                rel_target = UUID(str(item["target_id"]))
            except (ValueError, TypeError):
                continue
            delta = int(item["delta"])
            snap_ab, _snap_ba = await graph.update_on_interaction(character_id, rel_target, strength_delta=delta)
            context.setdefault("relations", {})[str(rel_target)] = snap_ab.strength
            logger.info(
                "tool_delta_relation_applied",
                character_id=str(character_id),
                target_id=str(rel_target),
                delta=delta,
                new_strength=snap_ab.strength,
            )
        if hasattr(graph, "flush_cache") and getattr(graph, "defer_cache", False):
            context.setdefault("post_commit_relation_graphs", []).append(graph)

        pending_gifts = context.get("pending_recipient_gifts") or []
        if pending_gifts:
            char_repo = tick_mod.CharacterRepository(session)
            gift_mem_repo = tick_mod.MemoryRepository(session)
            gift_episode_svc = tick_mod.EpisodeService(self.llm, gift_mem_repo, prompts=self.prompts)
            giver_name = getattr(context.get("character"), "name", None) or str(character_id)
            for gift in pending_gifts:
                try:
                    recipient_id = UUID(str(gift["target_id"]))
                except (ValueError, TypeError):
                    continue
                target_pair = await char_repo.get_character_with_state(recipient_id)
                if target_pair is None:
                    continue
                target_char, target_state = target_pair
                target_inv = dict(target_state.inventory or {}) if target_state else {}
                for gid, qty in (gift.get("inventory_delta") or {}).items():
                    new_qty = max(0, int(target_inv.get(gid, 0) or 0) + int(qty))
                    if new_qty > 0:
                        target_inv[gid] = new_qty
                    elif gid in target_inv:
                        del target_inv[gid]
                await char_repo.update_state(recipient_id, inventory=target_inv)
                # 暂存收礼方 Redis 缓存刷新，待主 PG 事务 commit 后统一落盘，杜绝回滚产生幽灵缓存
                context.setdefault("post_commit_recipient_inventories", []).append((recipient_id, target_inv))
                await gift_episode_svc.create_episode(
                    recipient_id,
                    f"收到了{giver_name}送的{gift['item_name']}，觉得很开心。",
                    action_id="receive_gift",
                    location=gift.get("location"),
                    importance=_TOOL_MEMORY_IMPORTANCE,
                    character_name=target_char.name,
                    reason=f"收到{giver_name}的礼物",
                    mood="happy",
                    related_characters=[character_id],
                    skip_llm_scoring=True,
                )

        pending_memories = context.get("pending_tool_memories") or []
        if not pending_memories:
            return
        mem_repo = tick_mod.MemoryRepository(session)
        episode_service = tick_mod.EpisodeService(self.llm, mem_repo, prompts=self.prompts)
        for item in pending_memories:
            await episode_service.create_episode(
                character_id,
                item["content"],
                action_id="use_tool",
                location=item["location"],
                importance=_TOOL_MEMORY_IMPORTANCE,
                character_name=context["character"].name,
                reason=item["reason"],
                mood=item["mood"],
                skip_llm_scoring=True,
            )
