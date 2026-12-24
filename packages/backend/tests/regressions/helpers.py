"""审计回归测试公共夹具与测试替身。"""

from __future__ import annotations

from typing import Any, cast
from uuid import UUID

from redis.asyncio import Redis

from src.actions import ActionRegistry
from src.actions.base import Action, ActionCategory
from src.core.character.tick import CharacterTickEngine
from src.llm import LLMClient, PromptTemplates

CHAR_ID = UUID("01964000-0000-7000-8000-0000000000aa")


class StubRedis:
    """轻量 Redis 替身：记录 hset 写入。"""

    def __init__(self) -> None:
        self.hset_calls: list[tuple[str, dict[str, Any]]] = []

    async def hset(self, key: str, mapping: dict[str, Any] | None = None, **kwargs: Any) -> int:
        del kwargs
        self.hset_calls.append((key, dict(mapping or {})))
        return len(mapping or {})


def make_tick_engine(redis: StubRedis) -> CharacterTickEngine:
    """构造带最小 wait 动作的 CharacterTickEngine。"""
    registry = ActionRegistry()
    registry.register(Action(id="wait", name="等待", category=ActionCategory.SOCIAL))
    return CharacterTickEngine(
        redis=cast(Redis, redis),
        registry=registry,
        llm=cast(LLMClient, None),
        prompts=PromptTemplates(),
    )


async def async_val(val: Any) -> Any:
    """将同步值包装为协程返回，简化轻量桩方法定义。"""
    return val
