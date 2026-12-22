"""Transactional Outbox 中继器。

将同一数据库事务提交的 outbox_events 异步投递至 Redis Streams（持久消费）
与 Redis Pub/Sub（跨副本实时扇出），随后回写 published_at。
使用 FOR UPDATE SKIP LOCKED 支持多 Worker 安全竞争消费。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from src.db.models.outbox_event import OutboxEvent
from src.observability.metrics import OUTBOX_EVENTS_TOTAL

logger = get_logger(__name__)

OUTBOX_STREAM = "aitown:domain_events"
OUTBOX_PUBSUB_PREFIX = "aitown:events:"
_STREAM_MAXLEN = 50_000

SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]


class OutboxRelay:
    """后台 Outbox 轮询与扇出中继器。"""

    def __init__(
        self,
        session_factory: SessionFactory,
        redis: Redis,
        *,
        batch_size: int = 50,
        poll_interval: float = 1.0,
    ) -> None:
        self.session_factory = session_factory
        self.redis = redis
        self.batch_size = batch_size
        self.poll_interval = poll_interval
        self._running = False

    async def run(self) -> None:
        self._running = True
        logger.info("outbox_relay_started", batch_size=self.batch_size, poll_interval=self.poll_interval)
        while self._running:
            try:
                published = await self.publish_batch()
                if published < self.batch_size:
                    await asyncio.sleep(self.poll_interval)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error("outbox_relay_error", error=str(exc), exc_info=True)
                await asyncio.sleep(self.poll_interval)

    async def stop(self) -> None:
        self._running = False
        logger.info("outbox_relay_stopped")

    async def publish_batch(self) -> int:
        """拉取并投递一批未发布的领域事件，返回成功投递条数。"""
        async with self.session_factory() as session:
            stmt = (
                select(OutboxEvent)
                .where(OutboxEvent.published_at.is_(None))
                .order_by(OutboxEvent.created_at.asc())
                .limit(self.batch_size)
                .with_for_update(skip_locked=True)
            )
            events = list((await session.execute(stmt)).scalars())
            if not events:
                return 0

            published_ids: list[Any] = []
            use_pipeline = hasattr(self.redis, "pipeline")
            pipe = self.redis.pipeline(transaction=False) if use_pipeline else None
            for ev in events:
                envelope = {
                    "id": str(ev.id),
                    "event_type": ev.event_type,
                    "aggregate_type": ev.aggregate_type,
                    "aggregate_id": ev.aggregate_id,
                    "payload": ev.payload,
                    "created_at": ev.created_at.isoformat() if ev.created_at else datetime.now(UTC).isoformat(),
                }
                serialized = json.dumps(envelope, ensure_ascii=False)
                stream_fields = {
                    "event_type": ev.event_type,
                    "aggregate_id": ev.aggregate_id,
                    "data": serialized,
                }
                channel = f"{OUTBOX_PUBSUB_PREFIX}{ev.event_type}"
                if pipe is not None:
                    pipe.xadd(OUTBOX_STREAM, stream_fields, maxlen=_STREAM_MAXLEN, approximate=True)  # type: ignore[arg-type]
                    pipe.publish(channel, serialized)
                else:
                    await self.redis.xadd(OUTBOX_STREAM, stream_fields, maxlen=_STREAM_MAXLEN, approximate=True)
                    await self.redis.publish(channel, serialized)
                published_ids.append(ev.id)

            if pipe is not None and published_ids:
                await pipe.execute()

            for ev in events:
                OUTBOX_EVENTS_TOTAL.labels(event_type=ev.event_type, status="published").inc()

            if published_ids:
                await session.execute(
                    update(OutboxEvent).where(OutboxEvent.id.in_(published_ids)).values(published_at=datetime.now(UTC))
                )
            return len(published_ids)
