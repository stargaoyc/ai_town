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
from collections import OrderedDict
from contextlib import suppress
from typing import Any, cast
from uuid import UUID, uuid4

from redis.asyncio import Redis
from structlog import get_logger

from src.config import settings
from src.config_runtime import load_runtime_config
from src.core.character.actor import owns_character_shard
from src.core.outbox_relay import OUTBOX_PUBSUB_PREFIX, OUTBOX_STREAM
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
OUTBOX_DLQ_STREAM = "aitown:events:dlq"
_EVENT_DEDUP_MAX = 2048
_STREAM_MAXLEN = 50_000
_STREAM_CLAIM_IDLE_MS = 60_000
_STREAM_MAX_RETRIES = 5
_STREAM_RECLAIM_EVERY_LOOPS = 30


async def publish_admin_command(redis: Any, payload: dict[str, Any]) -> str:
    """持久化并广播跨进程管理指令：同时写入 Redis Stream（断线续传）与 Pub/Sub（低延迟）。"""
    event_id = str(payload.get("id") or uuid4().hex)
    envelope = {
        "id": event_id,
        "event_type": "admin.command",
        "payload": {**payload, "origin": payload.get("origin") or RUNTIME_INSTANCE_ID},
    }
    serialized = json.dumps(envelope, ensure_ascii=False)
    if hasattr(redis, "xadd"):
        try:
            stream_fields: dict[Any, Any] = {
                "event_type": "admin.command",
                "aggregate_id": str(payload.get("character_id") or payload.get("command") or "admin"),
                "data": serialized,
            }
            await redis.xadd(OUTBOX_STREAM, stream_fields, maxlen=_STREAM_MAXLEN, approximate=True)
        except Exception as exc:
            logger.debug("admin_command_stream_xadd_failed", error=str(exc))
    await redis.publish(CHANNEL_ADMIN_COMMAND, serialized)
    return event_id


class DomainEventSubscriber:
    """监听 Redis Pub/Sub + Stream Consumer Group 跨进程领域事件并分派至本地连接、配置或 Worker 控制平面。"""

    def __init__(
        self,
        redis: Redis,
        *,
        handle_shares: bool = True,
        handle_admin_commands: bool = False,
        consumer_group: str | None = None,
    ) -> None:
        self.redis = redis
        self.handle_shares = handle_shares
        self.handle_admin_commands = handle_admin_commands
        self.consumer_group = consumer_group or (
            f"aitown:cg:worker:shard:{settings.simulation_shard_index}"
            if handle_admin_commands
            else "aitown:cg:gateway:shares"
        )
        self.consumer_name = f"{RUNTIME_INSTANCE_ID}"
        self._running = False
        self._pubsub: Any = None
        self._stream_group_ready = False
        self._seen_event_ids: OrderedDict[str, None] = OrderedDict()
        self._stream_fail_counts: OrderedDict[str, int] = OrderedDict()

    @property
    def channels(self) -> tuple[str, ...]:
        ch: list[str] = [CHANNEL_CONFIG_UPDATED]
        if self.handle_shares:
            ch.append(CHANNEL_SHARE_CREATED)
        if self.handle_admin_commands:
            ch.append(CHANNEL_ADMIN_COMMAND)
        return tuple(ch)

    def _mark_seen(self, event_id: str | None) -> bool:
        """基于有界 LRU 集合去重（Pub/Sub 与 Stream 双通道送达时保证至多执行一次）。"""
        if not event_id:
            return False
        if event_id in self._seen_event_ids:
            self._seen_event_ids.move_to_end(event_id)
            return True
        self._seen_event_ids[event_id] = None
        while len(self._seen_event_ids) > _EVENT_DEDUP_MAX:
            self._seen_event_ids.popitem(last=False)
        return False

    async def _ensure_stream_group(self) -> bool:
        """幂等创建 Redis Stream Consumer Group（mkstream=True，起始位置 '$' 仅消费建组后事件）。"""
        if self._stream_group_ready:
            return True
        if not hasattr(self.redis, "xgroup_create"):
            return False
        try:
            await self.redis.xgroup_create(OUTBOX_STREAM, self.consumer_group, id="$", mkstream=True)
            self._stream_group_ready = True
            return True
        except Exception as exc:
            if "BUSYGROUP" in str(exc):
                self._stream_group_ready = True
                return True
            logger.debug("domain_event_stream_group_init_failed", group=self.consumer_group, error=str(exc))
            return False

    async def _process_stream_messages(self, messages: list[tuple[Any, dict[Any, Any]]]) -> int:
        """统一处理一批 Stream 消息：成功或毒丸转入死信流后统一 XACK，防止 PEL 永久积压。"""
        processed = 0
        ack_ids: list[str] = []
        for msg_id, fields in messages:
            msg_id_str = msg_id.decode("utf-8") if isinstance(msg_id, bytes | bytearray) else str(msg_id)
            decoded_fields = {
                (k.decode("utf-8") if isinstance(k, bytes | bytearray) else str(k)): (
                    v.decode("utf-8") if isinstance(v, bytes | bytearray) else str(v)
                )
                for k, v in (fields or {}).items()
            }
            event_type = decoded_fields.get("event_type", "")
            raw_data = decoded_fields.get("data", "")
            defer_ack = False
            if event_type and raw_data:
                channel = f"{OUTBOX_PUBSUB_PREFIX}{event_type}"
                try:
                    handled = await self.handle_message(channel, raw_data)
                    self._stream_fail_counts.pop(msg_id_str, None)
                    if handled:
                        processed += 1
                    elif (
                        event_type == "admin.command"
                        and self.handle_admin_commands
                        and self._is_standby_for_world_command(raw_data)
                    ):
                        # HA 同分片备节点不消费也不 XACK world.* 领导者指令，留给 Leader 经 XAUTOCLAIM 认领
                        defer_ack = True
                except Exception as exc:
                    attempts = self._stream_fail_counts.get(msg_id_str, 0) + 1
                    self._stream_fail_counts[msg_id_str] = attempts
                    self._stream_fail_counts.move_to_end(msg_id_str)
                    while len(self._stream_fail_counts) > _EVENT_DEDUP_MAX:
                        self._stream_fail_counts.popitem(last=False)
                    logger.warning(
                        "domain_event_stream_entry_failed",
                        msg_id=msg_id_str,
                        event_type=event_type,
                        attempts=attempts,
                        error=str(exc),
                    )
                    if attempts < _STREAM_MAX_RETRIES:
                        continue
                    # 超过重试上限：转入死信流并 XACK，避免毒丸消息永久卡死 PEL
                    self._stream_fail_counts.pop(msg_id_str, None)
                    if hasattr(self.redis, "xadd"):
                        try:
                            await self.redis.xadd(
                                OUTBOX_DLQ_STREAM,
                                {
                                    "source_msg_id": msg_id_str,
                                    "consumer_group": self.consumer_group,
                                    "event_type": event_type,
                                    "data": raw_data,
                                    "error": str(exc)[:300],
                                },
                                maxlen=10_000,
                                approximate=True,
                            )
                        except Exception as dlq_exc:
                            logger.error(
                                "domain_event_stream_dlq_write_failed",
                                msg_id=msg_id_str,
                                event_type=event_type,
                                error=str(dlq_exc),
                            )
                    logger.error(
                        "domain_event_stream_entry_dead_lettered",
                        msg_id=msg_id_str,
                        event_type=event_type,
                        attempts=attempts,
                    )
            if not defer_ack:
                ack_ids.append(msg_id_str)

        if ack_ids and hasattr(self.redis, "xack"):
            await self.redis.xack(OUTBOX_STREAM, self.consumer_group, *ack_ids)
        return processed

    async def reclaim_pending_once(
        self,
        *,
        min_idle_ms: int = _STREAM_CLAIM_IDLE_MS,
        count: int = 20,
    ) -> int:
        """经 XAUTOCLAIM 认领因进程崩溃滞留在 PEL 中的超时未确认消息，补齐断点续传闭环。"""
        if not (self.handle_shares or self.handle_admin_commands):
            return 0
        if not hasattr(self.redis, "xautoclaim") or not await self._ensure_stream_group():
            return 0
        try:
            claimed: Any = await self.redis.xautoclaim(
                name=OUTBOX_STREAM,
                groupname=self.consumer_group,
                consumername=self.consumer_name,
                min_idle_time=min_idle_ms,
                start_id="0-0",
                count=count,
            )
        except Exception as exc:
            if "NOGROUP" in str(exc):
                self._stream_group_ready = False
            logger.debug("domain_event_stream_reclaim_failed", group=self.consumer_group, error=str(exc))
            return 0
        # redis-py xautoclaim 返回 (next_start_id, [(msg_id, fields), ...], deleted_ids)
        if not claimed or not isinstance(claimed, list | tuple) or len(claimed) < 2:
            return 0
        messages = cast(list[tuple[Any, dict[Any, Any]]], claimed[1] or [])
        if not messages:
            return 0
        return await self._process_stream_messages(messages)

    async def consume_stream_once(self, *, count: int = 20, block_ms: int = 1000) -> int:
        """从 Redis Stream Consumer Group 拉取并确认一批持久事件，支持 Worker 重启断点续传。"""
        if not (self.handle_shares or self.handle_admin_commands):
            return 0
        if not hasattr(self.redis, "xreadgroup") or not await self._ensure_stream_group():
            return 0

        try:
            raw_entries: Any = await self.redis.xreadgroup(
                groupname=self.consumer_group,
                consumername=self.consumer_name,
                streams={OUTBOX_STREAM: ">"},
                count=count,
                block=block_ms,
            )
        except Exception as exc:
            if "NOGROUP" in str(exc):
                self._stream_group_ready = False
            raise
        if not raw_entries or not isinstance(raw_entries, list):
            return 0

        entries = cast(list[tuple[Any, list[tuple[Any, dict[Any, Any]]]]], raw_entries)
        processed = 0
        for _stream_name, messages in entries:
            processed += await self._process_stream_messages(messages)
        return processed

    async def _run_pubsub_loop(self) -> None:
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
                    if isinstance(channel, bytes | bytearray):
                        channel = channel.decode("utf-8")
                    if isinstance(raw_data, bytes | bytearray):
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

    async def _run_stream_loop(self) -> None:
        loop_count = 0
        while self._running:
            try:
                if loop_count % _STREAM_RECLAIM_EVERY_LOOPS == 0:
                    await self.reclaim_pending_once(count=20)
                loop_count += 1
                processed = await self.consume_stream_once(count=20, block_ms=1000)
                if processed == 0:
                    await asyncio.sleep(0.2)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("domain_event_stream_error", group=self.consumer_group, error=str(exc))
                self._stream_group_ready = False
                await asyncio.sleep(2.0)

    async def run(self) -> None:
        self._running = True
        tasks = [asyncio.create_task(self._run_pubsub_loop(), name="domain_event_pubsub")]
        if (self.handle_shares or self.handle_admin_commands) and hasattr(self.redis, "xreadgroup"):
            tasks.append(asyncio.create_task(self._run_stream_loop(), name="domain_event_stream"))
        try:
            await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            for t in tasks:
                t.cancel()
            with suppress(Exception):
                await asyncio.gather(*tasks, return_exceptions=True)
            raise

    async def stop(self) -> None:
        self._running = False
        if self._pubsub is not None:
            with suppress(Exception):
                await self._pubsub.close()

    @staticmethod
    def _is_standby_for_world_command(raw_data: str) -> bool:
        """判断当前实例是否为 world.* 管理指令的非 Leader 备节点（仅此时应暂缓 Stream XACK）。"""
        try:
            envelope = json.loads(raw_data)
        except (json.JSONDecodeError, TypeError):
            return False
        if not isinstance(envelope, dict):
            return False
        raw_payload = envelope.get("payload")
        payload = raw_payload if isinstance(raw_payload, dict) else envelope
        cmd = str(payload.get("command") or "")
        if not cmd.startswith("world."):
            return False
        world_engine = get_world_engine()
        return world_engine is not None and not world_engine.is_leader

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

        event_id = str(envelope.get("id") or payload.get("id") or "")
        if event_id and self._mark_seen(event_id):
            return False

        try:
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
                handled = await self._handle_admin_command(payload)
                if not handled and event_id:
                    # 备节点未执行该指令时不留在去重集合中，防晋升 Leader 后认领被误判为重复
                    self._seen_event_ids.pop(event_id, None)
                return handled
        except Exception:
            # 消费抛错时回滚本地去重记录，确保 Stream XAUTOCLAIM 重试不会被误判为重复消息而静默吞掉
            if event_id:
                self._seen_event_ids.pop(event_id, None)
            raise

        if event_id:
            self._seen_event_ids.pop(event_id, None)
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
            # 失锁瞬间同步刷新本地 is_leader=False，确保外层 Stream 消费者暂缓 XACK 留给新 Leader 认领
            world_engine.is_leader = False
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
            from src.core.clock import parse_world_time
            from src.core.wakeup import clear_wakeup_schedule
            from src.core.world.evolutions.time_evolution import current_clock_pace

            new_time = payload.get("new_time")
            parsed = None
            if isinstance(new_time, str) and new_time:
                parsed = parse_world_time(new_time)
                if parsed is None:
                    logger.warning("remote_admin_reset_time_invalid", new_time=new_time)
                    return False
            clock_mult, clock_mode = current_clock_pace()
            await self.redis.delete(TIME_KEY)
            await self.redis.hdel("world:state", "world_time", "day_phase", "season")
            await clear_wakeup_schedule(self.redis)
            if parsed is not None:
                preserved_tick_id = str(world_engine.tick_id)
                new_day_phase = compute_day_phase(parsed.hour)
                new_season = compute_season(parsed.month)
                reset_mapping: dict[Any, Any] = {
                    "world_time": parsed.isoformat(),
                    "tick_id": preserved_tick_id,
                    "day_phase": new_day_phase,
                    "season": new_season,
                    "clock_multiplier": str(clock_mult),
                    "clock_mode": clock_mode,
                }
                await self.redis.hset(TIME_KEY, mapping=reset_mapping)
                await self.redis.hset("world:state", mapping=reset_mapping)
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
                try:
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
                except Exception as exc:
                    logger.warning(
                        "remote_share_ws_deliver_failed",
                        character_id=character_id,
                        user_id=str(user_id),
                        error=str(exc),
                    )

        onebot = get_onebot_adapter()
        if onebot is not None:
            for qq in qq_numbers:
                qq_str = str(qq)
                if not qq_str.isdigit():
                    continue
                try:
                    await onebot.push_share(user_id=int(qq_str), group_id=None, message=content)
                except Exception as exc:
                    logger.warning(
                        "remote_share_onebot_deliver_failed",
                        character_id=character_id,
                        qq=qq_str,
                        error=str(exc),
                    )
