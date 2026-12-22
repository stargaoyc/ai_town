"""跨进程领域事件订阅器（Redis Pub/Sub）。

连接 Worker 平面与无状态 API / Gateway 平面：
- `aitown:events:share.created`：将 Worker 产生的主动分享扇出至当前 API 进程持有的
  WebSocket 连接与 OneBot 反向连接（同进程事件通过 origin 去重，不重复推送）。
- `aitown:events:config.updated`：将管理员热更新的 RuntimeConfig 同步至所有 API 与 Worker 副本。
- `aitown:events:admin.command`：在 API + Worker 拆分部署下，接收 API 转发的管理指令：
  * `world.tick` / `world.reset_time`：仅由主分片 Leader 执行；
  * `character.tick`：按 `owns_character_shard` 路由至对应 Worker 分片执行。
"""

from __future__ import annotations

import asyncio
import json
from contextlib import suppress
from datetime import datetime
from typing import Any
from uuid import UUID

from redis.asyncio import Redis
from structlog import get_logger

from src.config import settings
from src.config_runtime import load_runtime_config
from src.core.character.actor import owns_character_shard
from src.core.outbox_relay import OUTBOX_PUBSUB_PREFIX
from src.core.world.evolutions.time_evolution import TIME_KEY, compute_day_phase, compute_season
from src.db.repositories import CharacterRepository
from src.db.session import db
from src.runtime import (
    RUNTIME_INSTANCE_ID,
    get_character_engine,
    get_onebot_adapter,
    get_world_engine,
    get_ws_manager,
)

logger = get_logger(__name__)

CHANNEL_SHARE_CREATED = f"{OUTBOX_PUBSUB_PREFIX}share.created"
CHANNEL_CONFIG_UPDATED = f"{OUTBOX_PUBSUB_PREFIX}config.updated"
CHANNEL_ADMIN_COMMAND = f"{OUTBOX_PUBSUB_PREFIX}admin.command"


class DomainEventSubscriber:
    """监听 Redis Pub/Sub 跨进程领域事件并分派至本地连接、配置或 Worker 控制平面。"""

    def __init__(
        self,
        redis: Redis,
        *,
        handle_shares: bool = True,
        handle_admin_commands: bool = False,
    ) -> None:
        self.redis = redis
        self.handle_shares = handle_shares
        self.handle_admin_commands = handle_admin_commands
        self._running = False
        self._pubsub: Any = None

    @property
    def channels(self) -> tuple[str, ...]:
        ch: list[str] = [CHANNEL_CONFIG_UPDATED]
        if self.handle_shares:
            ch.append(CHANNEL_SHARE_CREATED)
        if self.handle_admin_commands:
            ch.append(CHANNEL_ADMIN_COMMAND)
        return tuple(ch)

    async def run(self) -> None:
        self._running = True
        while self._running:
            pubsub = self.redis.pubsub()
            self._pubsub = pubsub
            try:
                await pubsub.subscribe(*self.channels)
                logger.info("domain_event_subscriber_started", channels=list(self.channels))
                while self._running:
                    msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                    if msg is None:
                        await asyncio.sleep(0.05)
                        continue
                    channel = msg.get("channel")
                    raw_data = msg.get("data")
                    if isinstance(channel, bytes):
                        channel = channel.decode("utf-8")
                    if isinstance(raw_data, bytes):
                        raw_data = raw_data.decode("utf-8")
                    if isinstance(channel, str) and isinstance(raw_data, str):
                        await self.handle_message(channel, raw_data)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("domain_event_subscriber_error", error=str(exc))
                await asyncio.sleep(2.0)
            finally:
                with suppress(Exception):
                    await pubsub.unsubscribe(*self.channels)
                with suppress(Exception):
                    await pubsub.close()
                self._pubsub = None

    async def stop(self) -> None:
        self._running = False
        if self._pubsub is not None:
            with suppress(Exception):
                await self._pubsub.close()

    async def handle_message(self, channel: str, raw_data: str) -> bool:
        """解析并处理单条 Pub/Sub 事件；返回 True 表示被本实例消费执行。"""
        try:
            envelope = json.loads(raw_data)
        except (json.JSONDecodeError, TypeError):
            logger.warning("domain_event_invalid_json", channel=channel)
            return False

        if not isinstance(envelope, dict):
            return False

        # Outbox 中继封装在 payload 内，直发广播位于顶层，两种格式统一兼容
        raw_payload = envelope.get("payload")
        payload: dict[str, Any] = raw_payload if isinstance(raw_payload, dict) else envelope
        if payload.get("origin") == RUNTIME_INSTANCE_ID:
            return False

        if channel == CHANNEL_CONFIG_UPDATED:
            if payload.get("scope") == "tools":
                from src.tools.registry import invalidate_enabled_cache

                invalidate_enabled_cache()
                logger.info("tool_enabled_cache_invalidated_from_event", origin=payload.get("origin"))
                return True
            await load_runtime_config(self.redis)
            logger.info("runtime_config_synced_from_event", origin=payload.get("origin"))
            return True

        if channel == CHANNEL_SHARE_CREATED and self.handle_shares:
            await self._deliver_remote_share(payload)
            return True

        if channel == CHANNEL_ADMIN_COMMAND and self.handle_admin_commands:
            return await self._handle_admin_command(payload)

        return False

    async def _handle_admin_command(self, payload: dict[str, Any]) -> bool:
        """在 Worker 分片上执行来自 API 副本的异步管理指令。"""
        command = str(payload.get("command") or "")

        if command == "character.tick":
            return await self._handle_remote_character_tick(payload.get("character_id"))

        world_engine = get_world_engine()
        if world_engine is None or not world_engine.is_leader:
            return False
        if not await world_engine._is_still_leader():
            return False

        if command == "world.tick":
            try:
                await world_engine.execute_tick()
                logger.info("remote_admin_world_tick_executed", tick_id=world_engine.tick_id)
                return True
            except Exception as exc:
                logger.error("remote_admin_world_tick_failed", error=str(exc), exc_info=True)
                return False

        if command == "world.reset_time":
            new_time = payload.get("new_time")
            await self.redis.delete(TIME_KEY)
            await self.redis.hdel("world:state", "world_time")
            if isinstance(new_time, str) and new_time:
                try:
                    parsed = datetime.fromisoformat(new_time)
                except ValueError:
                    logger.warning("remote_admin_reset_time_invalid", new_time=new_time)
                    return False
                preserved_tick_id = str(world_engine.tick_id)
                await self.redis.hset(
                    TIME_KEY,
                    mapping={
                        "world_time": parsed.isoformat(),
                        "tick_id": preserved_tick_id,
                        "day_phase": compute_day_phase(parsed.hour),
                        "season": compute_season(parsed.month),
                    },
                )
                await self.redis.hset(
                    "world:state",
                    mapping={
                        "world_time": parsed.isoformat(),
                        "tick_id": preserved_tick_id,
                    },
                )
            logger.info("remote_admin_world_time_reset", new_time=new_time)
            return True

        return False

    async def _handle_remote_character_tick(self, raw_character_id: Any) -> bool:
        """按分片归属执行单角色或全量活跃角色的远程强制 Tick。"""
        character_engine = get_character_engine()
        if character_engine is None:
            return False

        shard_idx = settings.simulation_shard_index
        shard_total = settings.simulation_shard_total

        if raw_character_id:
            try:
                cid = UUID(str(raw_character_id))
            except ValueError:
                return False
            if not owns_character_shard(cid, shard_idx, shard_total):
                return False
            try:
                await character_engine.tick_character(cid, has_interrupt=True)
                logger.info("remote_admin_character_tick_executed", character_id=str(cid), shard_index=shard_idx)
                return True
            except Exception as exc:
                logger.error("remote_admin_character_tick_failed", character_id=str(cid), error=str(exc), exc_info=True)
                return False

        try:
            async with db.session() as session:
                active = await CharacterRepository(session).get_active_characters()
            owned = [c for c in active if owns_character_shard(c.id, shard_idx, shard_total)]
            if not owned:
                return False
            await character_engine.tick_all_active(owned, has_interrupt=True)
            logger.info("remote_admin_shard_tick_executed", count=len(owned), shard_index=shard_idx)
            return True
        except Exception as exc:
            logger.error("remote_admin_shard_tick_failed", shard_index=shard_idx, error=str(exc), exc_info=True)
            return False

    async def _deliver_remote_share(self, payload: dict[str, Any]) -> None:
        character_id = str(payload.get("character_id") or "")
        character_name = str(payload.get("character_name") or "")
        content = str(payload.get("content") or "")
        sent_at = str(payload.get("sent_at") or "")
        user_ids = payload.get("user_ids") or []
        qq_numbers = payload.get("qq_numbers") or []

        if not character_id or not content:
            return

        ws_manager = get_ws_manager()
        if ws_manager is not None:
            for user_id in user_ids:
                with suppress(Exception):
                    await ws_manager.send_to_user(
                        user_id=str(user_id),
                        character_id=character_id,
                        message={
                            "type": "share",
                            "content": content,
                            "character_name": character_name,
                            "character_id": character_id,
                            "timestamp": sent_at,
                        },
                    )

        onebot = get_onebot_adapter()
        if onebot is not None:
            for qq in qq_numbers:
                qq_str = str(qq)
                if not qq_str.isdigit():
                    continue
                with suppress(Exception):
                    await onebot.push_share(user_id=int(qq_str), group_id=None, message=content)
