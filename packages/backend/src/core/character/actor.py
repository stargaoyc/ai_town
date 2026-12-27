"""Virtual Actor 模型与分片调度器。

每个角色拥有独立的串行异步邮箱（CharacterActor），由单协程按 FIFO 消费所有事件，
从根源消除同角色并发重入；多 Worker 部署时通过一致性哈希分片划分角色归属。
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from structlog import get_logger

from src.observability.metrics import ACTOR_MAILBOX_DEPTH

logger = get_logger(__name__)

_DEFAULT_MAILBOX_CAPACITY = 32


class ActorEventKind(StrEnum):
    """Actor 事件类型"""

    TICK = "tick"
    SOCIAL_TURN = "social_turn"
    WORLD_INTERRUPT = "world_interrupt"
    FORCE_TICK = "force_tick"


class ActorEvent(BaseModel):
    """投递至角色邮箱的不可变事件"""

    model_config = ConfigDict(frozen=True)

    kind: ActorEventKind
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @property
    def is_interrupt(self) -> bool:
        """是否属于可打断进行中动作的高优先级事件。"""
        return self.kind in (
            ActorEventKind.SOCIAL_TURN,
            ActorEventKind.WORLD_INTERRUPT,
            ActorEventKind.FORCE_TICK,
        )


ActorHandler = Callable[[UUID, ActorEvent], Awaitable[None]]


def owns_character_shard(character_id: UUID, shard_index: int, shard_total: int) -> bool:
    """基于 blake2b 哈希判定角色是否归属当前分片。"""
    if shard_total <= 1:
        return True
    digest = hashlib.blake2b(character_id.bytes, digest_size=8).digest()
    bucket = int.from_bytes(digest, "big") % shard_total
    return bucket == shard_index


class CharacterActor:
    """单角色单写者 Actor：串行消费邮箱事件，支持背压与优雅停止。"""

    def __init__(
        self,
        character_id: UUID,
        handler: ActorHandler,
        *,
        max_queue_size: int = _DEFAULT_MAILBOX_CAPACITY,
    ) -> None:
        self.character_id = character_id
        self._handler = handler
        self._queue: asyncio.Queue[ActorEvent] = asyncio.Queue(maxsize=max_queue_size)
        self._task: asyncio.Task[None] | None = None
        self._running = False
        self.processed_count = 0
        self.dropped_count = 0

    @property
    def mailbox_depth(self) -> int:
        return self._queue.qsize()

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop(), name=f"actor:{self.character_id}")

    async def stop(self, timeout: float = 5.0) -> None:
        self._running = False
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await asyncio.wait_for(self._task, timeout=timeout)
            except asyncio.CancelledError:
                pass
            except TimeoutError:
                logger.warning("actor_stop_timeout", character_id=str(self.character_id), timeout=timeout)
        self._task = None
        ACTOR_MAILBOX_DEPTH.labels(character_id=str(self.character_id)).set(0)

    def enqueue(self, event: ActorEvent) -> bool:
        """非阻塞入队；邮箱满时丢弃普通 TICK，高优先级中断则淘汰队首腾位。"""
        if self._queue.full():
            if event.kind == ActorEventKind.TICK:
                self.dropped_count += 1
                logger.debug("actor_tick_dropped_mailbox_full", character_id=str(self.character_id))
                return False
            try:
                self._queue.get_nowait()
                self._queue.task_done()
                self.dropped_count += 1
            except asyncio.QueueEmpty:
                pass
        try:
            self._queue.put_nowait(event)
            ACTOR_MAILBOX_DEPTH.labels(character_id=str(self.character_id)).set(self._queue.qsize())
            return True
        except asyncio.QueueFull:
            self.dropped_count += 1
            return False

    async def _loop(self) -> None:
        cid_str = str(self.character_id)
        while self._running:
            try:
                event = await self._queue.get()
            except asyncio.CancelledError:
                raise
            try:
                await self._handler(self.character_id, event)
                self.processed_count += 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error(
                    "actor_event_failed",
                    character_id=cid_str,
                    event_kind=event.kind.value,
                    error=str(exc),
                    exc_info=True,
                )
            finally:
                self._queue.task_done()
                ACTOR_MAILBOX_DEPTH.labels(character_id=cid_str).set(self._queue.qsize())


class ActorSupervisor:
    """管理当前分片内所有 CharacterActor 的生命周期与事件路由。"""

    def __init__(
        self,
        handler: ActorHandler,
        *,
        shard_index: int = 0,
        shard_total: int = 1,
        max_queue_size: int = _DEFAULT_MAILBOX_CAPACITY,
    ) -> None:
        if shard_total < 1 or not (0 <= shard_index < shard_total):
            raise ValueError(f"Invalid shard configuration: index={shard_index}, total={shard_total}")
        self._handler = handler
        self.shard_index = shard_index
        self.shard_total = shard_total
        self._max_queue_size = max_queue_size
        self._actors: dict[UUID, CharacterActor] = {}

    def owns(self, character_id: UUID) -> bool:
        return owns_character_shard(character_id, self.shard_index, self.shard_total)

    def ensure_actor(self, character_id: UUID) -> CharacterActor:
        actor = self._actors.get(character_id)
        if actor is None:
            actor = CharacterActor(character_id, self._handler, max_queue_size=self._max_queue_size)
            actor.start()
            self._actors[character_id] = actor
        elif actor._task is None or actor._task.done():
            # 协程异常退出或被意外取消时自动拉起，避免邮箱只进不出静默丢弃后续 Tick
            actor._running = False
            actor.start()
        return actor

    def dispatch(self, character_id: UUID, event: ActorEvent) -> bool:
        """将事件投递至目标角色邮箱；非本分片角色返回 False。"""
        if not self.owns(character_id):
            return False
        actor = self.ensure_actor(character_id)
        return actor.enqueue(event)

    def dispatch_batch(self, character_ids: list[UUID], event: ActorEvent) -> int:
        """批量投递事件给本分片归属的角色，返回成功入队数。"""
        enqueued = 0
        for cid in character_ids:
            if self.dispatch(cid, event):
                enqueued += 1
        return enqueued

    async def prune_inactive(self, active_ids: set[UUID]) -> int:
        """并行停止并回收已下线角色的 Actor。"""
        stale = [cid for cid in self._actors if cid not in active_ids]
        actors = [self._actors.pop(cid) for cid in stale]
        if actors:
            await asyncio.gather(*(actor.stop() for actor in actors))
        return len(stale)

    async def drain(self, timeout: float = 10.0) -> None:
        """等待当前所有邮箱内已入队事件处理完成。"""
        if not self._actors:
            return
        await asyncio.wait_for(
            asyncio.gather(*(actor._queue.join() for actor in self._actors.values())),
            timeout=timeout,
        )

    async def stop_all(self, timeout: float = 5.0) -> None:
        """并行停止所有活跃 Actor，防止多角色超时串行累加阻塞容器优雅停机。"""
        actors = list(self._actors.values())
        self._actors.clear()
        if actors:
            await asyncio.gather(*(actor.stop(timeout=timeout) for actor in actors))

    @property
    def active_count(self) -> int:
        return len(self._actors)
