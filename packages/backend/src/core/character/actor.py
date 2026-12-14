"""Virtual Actor mailbox serialization and System 1 fast-path decision evaluator."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

from src.actions import Action, DecisionResult

_CRITICAL_STAMINA = 15
_CRITICAL_SATIETY = 20
_CRITICAL_BATTERY = 15


class ActorMailboxManager:
    """Per-character FIFO execution serializer.

    Ensures all events targeting the same character (scheduled wakeups, social
    conversation turns, external interrupts) execute sequentially inside a node
    without racing on state or opening redundant Redis lock contention.
    """

    def __init__(self) -> None:
        self._locks: dict[UUID, asyncio.Lock] = {}

    def lock_for(self, character_id: UUID) -> asyncio.Lock:
        lock = self._locks.get(character_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[character_id] = lock
        return lock

    async def run_serialized(
        self,
        character_id: UUID,
        fn: Callable[[], Awaitable[Any]],
    ) -> Any:
        """Execute `fn` exclusively for `character_id`."""
        async with self.lock_for(character_id):
            return await fn()


class System1Evaluator:
    """Deterministic physiological and schedule fast-path (zero LLM cost).

    Handles clear homeostasis and sleep-window needs directly so System 2 (LLM)
    is reserved for deliberative planning, exploration, and social interaction.
    """

    @staticmethod
    def evaluate(
        state: dict[str, Any],
        candidates: list[Action],
        *,
        is_sleeping_window: bool = False,
        has_nearby_social: bool = False,
    ) -> DecisionResult | None:
        """Return a deterministic decision when a strong routine trigger fires, else None."""
        by_id = {action.id: action for action in candidates}
        stamina = int(state.get("stamina", 50) or 0)
        satiety = int(state.get("satiety", 50) or 0)
        battery = int(state.get("phone_battery", 50) or 0)

        if is_sleeping_window and "sleep" in by_id:
            return DecisionResult(action="sleep", reason="夜深了，该早点休息")

        if stamina <= _CRITICAL_STAMINA:
            if "sleep" in by_id:
                return DecisionResult(action="sleep", reason="实在太困了，先睡一觉恢复精力")
            if "relax" in by_id:
                return DecisionResult(action="relax", reason="有点累了，先歇一会儿")

        if satiety <= _CRITICAL_SATIETY:
            if "eat_at_home" in by_id:
                return DecisionResult(action="eat_at_home", reason="肚子很饿，在家随便做点吃的")
            if "eat" in by_id:
                return DecisionResult(action="eat", reason="饿得不行了，先吃顿饭")

        if battery <= _CRITICAL_BATTERY and "charge_phone" in by_id and not has_nearby_social:
            return DecisionResult(action="charge_phone", reason="手机快没电了，赶紧充上电")

        return None
