"""OneBot v11/v12 适配器 - QQ 机器人接入（反向 WebSocket）

职责：
1. 作为 WebSocket 服务端接收 OneBot 实现（NapCat / Lagrange 等）的反向连接
2. 解析 OneBot 事件（消息 / 元事件 / 心跳），转发消息至 MessageService
3. 通过 OneBot send_private_msg / send_group_msg action 向用户回推角色回复
4. 群聊接入：仅在 被@ 时回复，支持 群-角色 映射
5. 多段回复：长回复按段落拆分为多条消息依次发送（更像真人）
6. 主动分享推送：角色主动发起的分享通过 send_message 推送给有活跃会话的用户

设计要点：
- 反向 WebSocket：OneBot 实现主动连接本服务端（endpoint: /ws/onebot/v12）
- 用户映射：OneBot user_id -> (user_id="qq_{user_id}", platform="qq")
- 角色 ID 路由优先级：
  a. 群-角色映射（onebot_group_character_map）：不同群绑定不同角色
  b. 默认角色（ONEBOT_DEFAULT_CHARACTER_ID）
- 群聊 @ 检测：支持 OneBot 11 的 message 段数组 at 段、raw_message 的 [CQ:at] 码、to_me 字段
- 异步派发：message 事件经会话任务链（同会话 FIFO、跨会话并发）后台执行，
  接收循环不被 LLM 回复阻塞；meta/心跳/action 响应保持内联快速路径
- LLM 客户端通过 `from src.runtime import get_llm, get_prompts, get_redis` 延迟获取，避免循环导入
- 错误处理：捕获异常并记录日志，不中断连接

集成方式（在 main.py lifespan 中接入，本文件不修改 main.py）：
    from src.adapters import OneBotAdapter

    onebot_adapter = OneBotAdapter()

    # 启动阶段（lifespan yield 之前）
    await onebot_adapter.start()
    app.include_router(onebot_adapter.router)

    # 关闭阶段（lifespan yield 之后）
    await onebot_adapter.stop()
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import TYPE_CHECKING, Any
from uuid import UUID

from fastapi import APIRouter, WebSocket
from prometheus_client import Counter
from starlette.websockets import WebSocketState
from structlog import get_logger

if TYPE_CHECKING:
    from redis.asyncio import Redis

    from src.llm import LLMClient, PromptTemplates

from src.adapters.onebot_dispatch import OneBotDispatchMixin
from src.adapters.onebot_outbound import OneBotOutboundMixin
from src.adapters.onebot_protocol import (
    _CQ_AT_PATTERN,
    _CQ_CODE_RE,
    _IMAGE_URL_RE,
    _VIDEO_URL_RE,
    MAX_SEGMENT_LENGTH,
    _dispatch_chat_key,
    _extract_text,
    _is_mentioned_self,
    _parse_action_response,
    _reply_dedup_key,
    _split_message,
    _strip_at_prefix,
    sanitize_outbound_qq_text,
)
from src.db.session import db as db
from src.messaging import MessageService

logger = get_logger(__name__)

# Re-export 协议助手与常量，保持既有导入路径 100% 兼容
__all__ = [
    "MAX_SEGMENT_LENGTH",
    "ONEBOT_ACTION_RESPONSE_TOTAL",
    "ONEBOT_DISPATCH_DROPPED_TOTAL",
    "OneBotAdapter",
    "_CQ_AT_PATTERN",
    "_CQ_CODE_RE",
    "_IMAGE_URL_RE",
    "_VIDEO_URL_RE",
    "_dispatch_chat_key",
    "_extract_text",
    "_is_mentioned_self",
    "_parse_action_response",
    "_reply_dedup_key",
    "_split_message",
    "_strip_at_prefix",
    "db",
    "sanitize_outbound_qq_text",
]

# 多段回复：段落间发送间隔（秒），模拟真人打字
SEGMENT_SEND_INTERVAL = 0.6
# 回复去重键 TTL（秒）：与原实现一致，防止 OneBot 实现重发同一事件导致重复回复
_REPLY_DEDUP_TTL_SECONDS = 600
# 出站帧发送超时（秒），防止半开连接阻塞发送协程
_SEND_TIMEOUT_SECONDS = 10.0

# 群共享上下文环容量与过期
_GROUP_CONTEXT_MAX_MESSAGES = 20
_GROUP_CONTEXT_TTL_SECONDS = 24 * 3600
# 入站限流固定窗口宽度（秒）
_RATE_LIMIT_WINDOW_SECONDS = 60
# 心跳新鲜度阈值（秒）：约 2 倍常见 OneBot 心跳间隔（30s），发送时优先选择新鲜连接
_HEARTBEAT_FRESH_SECONDS = 60.0
# 心跳过期扫描间隔（秒）：驱逐检查的轮询周期，约半个常见心跳间隔
_HEARTBEAT_EVICTION_SCAN_INTERVAL = 15.0

# 异步派发容量：单会话任务链最多排队 16 条，超出的事件丢弃（条目留在
# 流内由恢复循环重放），防止洪泛群把内存与 LLM 并发打爆
_DISPATCH_CHAIN_MAX_PER_CHAT = 16
# 全局同时在途的派发任务上限：限制并发 LLM 调用总数
_DISPATCH_GLOBAL_MAX_INFLIGHT = 8
# stop 排空各会话任务链的超时（秒）：在途回复仍需经连接发出，
# 必须在关闭连接前等待；超时后放弃等待由注册表兜底取消
_DISPATCH_DRAIN_TIMEOUT_SECONDS = 30.0
# echo 挂起表上限：实现从不回显响应帧时防止无限增长
_PENDING_ACTIONS_MAX = 1024
# 出站时间戳表修剪阈值：超过后清理一小时未活跃的会话记录
_OUTBOUND_TS_MAX_ENTRIES = 2048

# QQ 层 action 响应可观测：此前 send-action 的 retcode 响应被当作未知
# 事件吞掉，QQ 侧发送失败（风控 / 禁言 / 目标不存在）完全不可见。
# 按 action 名加标签关联单次动作耗时；标签基数有界——echo 值绝不入标签。
ONEBOT_ACTION_RESPONSE_TOTAL = Counter(
    "ai_town_onebot_action_response_total",
    "OneBot send-action 响应次数",
    ["outcome", "action"],  # outcome: success/failed；action: 动作名 / unknown
)

# 会话任务链满导致事件被丢弃的计数
ONEBOT_DISPATCH_DROPPED_TOTAL = Counter(
    "ai_town_onebot_dispatch_dropped_total",
    "OneBot 消息事件因派发链满被丢弃次数",
    ["reason"],  # reason: chain_overflow
)


def _get_default_character_id() -> UUID | None:
    """从配置读取默认对话角色 ID

    Returns:
        角色 UUID；未配置或格式非法时返回 None
    """
    from src.config import settings

    raw = settings.onebot_default_character_id
    if not raw:
        return None
    try:
        return UUID(raw)
    except ValueError:
        logger.warning(
            "onebot_default_character_id_invalid",
            value=raw,
        )
        return None


# 群-角色映射解析缓存（5s TTL，兼容运行时热更新）
_GROUP_MAP_CACHE_TTL = 5.0
_group_map_cache: tuple[float, dict[str, UUID]] | None = None


def _get_group_character_map() -> dict[str, UUID]:
    """从配置读取群组-角色映射（带 5 秒 TTL 缓存）

    Returns:
        {group_id_str: character_uuid} 字典；解析失败返回空字典
    """
    global _group_map_cache

    import time as _time

    now = _time.monotonic()
    if _group_map_cache is not None and now - _group_map_cache[0] < _GROUP_MAP_CACHE_TTL:
        return _group_map_cache[1]

    from src.config import settings

    raw = settings.onebot_group_character_map or "{}"
    try:
        mapping = json.loads(raw)
    except json.JSONDecodeError:
        logger.warning("onebot_group_character_map_invalid", value=raw)
        result: dict[str, UUID] = {}
    else:
        result = {}
        for gid, cid in mapping.items():
            try:
                result[str(gid)] = UUID(str(cid))
            except (ValueError, TypeError):
                logger.warning(
                    "onebot_group_mapping_invalid",
                    group_id=gid,
                    character_id=cid,
                )

    _group_map_cache = (now, result)
    return result


def _get_configured_self_id() -> str | None:
    """从配置读取机器人自身 QQ 号（用于 @ 检测）"""
    from src.config import settings

    return settings.onebot_self_id


# self_id 全缺失只告警一次——每条消息事件都会走到该分支，逐条告警等于刷屏
_SELF_ID_WARNING_EMITTED = False


def _warn_self_id_missing() -> None:
    """事件与配置均无 self_id 时给出一次性显式信号

    self_id 缺失时回显抑制（user_id == self_id）恒为假，机器人可能对自己的
    回显再次回复形成死循环；此前该失效完全静默。
    """
    global _SELF_ID_WARNING_EMITTED
    if _SELF_ID_WARNING_EMITTED:
        return
    _SELF_ID_WARNING_EMITTED = True
    logger.warning(
        "onebot_self_id_unavailable",
        hint="事件与 ONEBOT_SELF_ID 均未提供 self_id，自身回显抑制已失效，建议设置 ONEBOT_SELF_ID",
    )


def _get_llm_globals() -> tuple[LLMClient | None, PromptTemplates | None, Redis | None]:
    """延迟获取全局 LLM 客户端与 Prompt 模板（避免循环导入）

    Returns:
        (llm, prompts, redis) 元组，启动期可能为 (None, None, None)
    """
    from src.runtime import get_llm, get_prompts, get_redis

    return get_llm(), get_prompts(), get_redis()


class OneBotAdapter(OneBotDispatchMixin, OneBotOutboundMixin):
    """OneBot v11/v12 反向 WebSocket 适配器

    OneBot 实现（NapCat / Lagrange 等）作为客户端主动连接本服务端，
    本适配器在 /ws/onebot/v12 端点接受连接并处理事件。

    功能：
    - 群聊接入：仅在 被@ 时回复（可配置），支持 群-角色 映射
    - 多段回复：长回复按段落拆分为多条消息依次发送
    - 主动分享推送：通过 push_share 推送角色主动消息给指定用户/群
    """

    def __init__(self) -> None:
        # 构造即暴露 /ws/onebot/v12 路由，令牌检查必须在路由可用前完成；
        # 放在 start() 会被 main.py 的降级 try/except 吞掉，生产 fail-fast 失效
        from src.security.startup_checks import check_onebot_access_token

        check_onebot_access_token()

        self.router = APIRouter()
        self.router.websocket("/ws/onebot/v12")(self._ws_endpoint)

        # 活跃连接集合，用于广播和主动回复
        # 注意：OneBot 实现通常只有 1 个连接，这里保留 set 以支持多实例
        self._connections: set[WebSocket] = set()
        # 连接附属元数据（心跳时间与账号归属），与 _connections 同步维护
        self._last_heartbeat: dict[WebSocket, float] = {}
        self._conn_self_id: dict[WebSocket, str] = {}
        self._lock = asyncio.Lock()
        self._running = False
        # 断连兜底：启动时重放队列中未确认的消息事件（后台任务）
        self._recovery_task: asyncio.Task[None] | None = None
        # 心跳过期驱逐扫描
        self._eviction_task: asyncio.Task[None] | None = None

        # 异步派发状态：chat_key -> 链尾任务；chat_key -> 在链上排队/在途数；
        # 全局并发闸门。链尾任务等待其前驱，故排空时只需收集各会话链尾。
        self._chat_chains: dict[str, asyncio.Task[None]] = {}
        self._chat_pending: dict[str, int] = {}
        self._dispatch_semaphore = asyncio.Semaphore(_DISPATCH_GLOBAL_MAX_INFLIGHT)

        # 出站可观测与节拍：echo -> (发起时刻, action 名)；chat_key -> 上次发送时刻
        self._pending_actions: dict[str, tuple[float, str]] = {}
        self._last_outbound_at: dict[str, float] = {}

    async def start(self) -> None:
        """启动适配器（标记运行状态，路由由 FastAPI 自动接管）"""
        self._running = True
        default_cid = _get_default_character_id()
        group_map = _get_group_character_map()
        logger.info(
            "onebot_adapter_started",
            endpoint="/ws/onebot/v12",
            default_character_id=str(default_cid) if default_cid else None,
            group_mappings=len(group_map),
            at_only=_get_at_only(),
        )
        # 重放重启期间未确认的入站事件（消费幂等由回复去重保证）
        self._recovery_task = asyncio.create_task(self._recovery_loop())
        # 心跳过期驱逐：半开连接不再发心跳却占据发送候选位
        self._eviction_task = asyncio.create_task(self._eviction_loop())

    async def stop(self) -> None:
        """停止适配器：排空派发链后关闭所有 OneBot 连接"""
        self._running = False
        if self._recovery_task:
            self._recovery_task.cancel()
            try:
                await self._recovery_task
            except asyncio.CancelledError:
                pass
        if self._eviction_task:
            self._eviction_task.cancel()
            try:
                await self._eviction_task
            except asyncio.CancelledError:
                pass

        # 优雅排空各会话任务链——在途回复仍需经连接发出，必须先于关连接等待；
        # 只收集链尾即可覆盖整条链（每个任务都 await 其前驱）。超时后放弃，由
        # 后台注册表在 lifespan shutdown 统一取消兜底。
        tails = [t for t in list(self._chat_chains.values()) if not t.done()]
        if tails:
            logger.info("onebot_dispatch_draining", chats=len(tails))
            await asyncio.wait(tails, timeout=_DISPATCH_DRAIN_TIMEOUT_SECONDS)
        self._chat_chains.clear()
        self._chat_pending.clear()

        async with self._lock:
            conns = list(self._connections)
            self._connections.clear()

        for ws in conns:
            try:
                if ws.client_state != WebSocketState.DISCONNECTED:
                    await ws.close(code=1001, reason="adapter stopping")
            except Exception as e:
                logger.warning("onebot_conn_close_failed", error=str(e))

        logger.info("onebot_adapter_stopped", closed=len(conns))

    async def handle_event(self, event: dict[str, Any], onebot_ws: WebSocket) -> None:
        """分发 OneBot 事件到对应处理器（兼容 OneBot 11 和 v12）

        OneBot 11 使用 post_type，OneBot v12 使用 type。

        Args:
            event: OneBot 事件字典
            onebot_ws: 该事件来源的 WebSocket 连接（用于回推消息）
        """
        # 兼容 OneBot 11 (post_type) 和 OneBot v12 (type)
        event_type = event.get("type") or event.get("post_type")

        if event_type == "message":
            await self._handle_message_event(event, onebot_ws)
        elif event_type == "meta_event":
            await self._handle_meta_event(event, onebot_ws)
        elif event_type == "notice":
            logger.debug("onebot_notice_event_ignored", detail_type=event.get("detail_type"))
        elif event_type == "request":
            logger.debug("onebot_request_event_ignored", detail_type=event.get("detail_type"))
        else:
            logger.debug("onebot_unknown_event", event_type=event_type)

    async def _handle_message_event(self, event: dict[str, Any], onebot_ws: WebSocket) -> None:
        """处理 OneBot 消息事件（私聊 / 群聊），兼容 OneBot 11 和 v12

        流程：
        1. 提取 user_id / group_id / message_type / raw_message / self_id
        2. 群聊消息：
           a. 若开启 at_only，检测是否 @ 了机器人，未 @ 则跳过
           b. 从 群-角色映射 或默认角色解析 character_id
           c. 移除消息中的 @机器人 前缀
        3. 私聊消息：使用默认角色
        4. 映射到内部用户标识 (qq_{user_id}, platform=qq)
        5. 调用 MessageService.handle_user_message 生成角色回复
        6. 通过 send_message 回推回复（支持多段）
        """
        # 兼容 OneBot v12 (detail_type) 和 OneBot 11 (message_type)
        detail_type = event.get("detail_type") or event.get("message_type")
        user_id = event.get("user_id")
        group_id = event.get("group_id")
        raw_message = _extract_text(event)
        # self_id 优先从事件读取，其次从配置读取
        self_id = str(event.get("self_id") or "") or _get_configured_self_id()
        if not self_id:
            _warn_self_id_missing()

        is_group = detail_type == "group"

        logger.info(
            "onebot_message_received",
            detail_type=detail_type,
            user_id=user_id,
            group_id=group_id,
            raw_message=raw_message[:100],
            is_group=is_group,
        )

        if not raw_message:
            logger.info("onebot_empty_message_skipped", user_id=user_id, group_id=group_id)
            return

        # 忽略机器人自身回显消息，避免与其他机器人形成互答死循环
        if user_id is not None and str(user_id) == self_id:
            logger.debug("onebot_self_message_skipped", self_id=self_id, group_id=group_id)
            return

        # 入站限流在一切 LLM 路径之前——洪泛群每条消息都会触发
        # judge+reply 两次 LLM 调用，超限消息必须静默丢弃（不回复、不入环）
        chat_kind, chat_id = ("g", group_id) if is_group and group_id is not None else ("u", user_id)
        if not await self._check_inbound_rate_limit(chat_kind, chat_id):
            return

        message_id = str(event.get("message_id") or "")

        # 群消息先读共享上下文环、再把当前消息入环（无论是否回复），
        # 使角色回复时能看到其他群成员的近期发言
        group_context: list[dict[str, str]] = []
        if is_group and group_id is not None:
            try:
                from src.runtime import get_redis

                group_redis = get_redis()
                if group_redis is not None:
                    group_context = await self._read_group_context(group_redis, str(group_id))
                    sender_name = str((event.get("sender") or {}).get("nickname") or user_id or "群友")
                    await self._record_group_message(group_redis, str(group_id), sender_name, raw_message)
            except Exception as e:
                logger.warning("onebot_group_context_failed", group_id=group_id, error=str(e))
            group_context = group_context or []

        # 群聊接入：智能回复决策
        if is_group:
            at_only = _get_at_only()
            mentioned = _is_mentioned_self(event, self_id)

            if mentioned:
                # 被 @ 时总是回复，移除 @ 前缀保留实际内容
                raw_message = _strip_at_prefix(event, self_id, raw_message)
                if not raw_message:
                    logger.info(
                        "onebot_group_at_only_no_content",
                        group_id=group_id,
                        user_id=user_id,
                    )
                    return
            elif at_only:
                # at_only 模式下，未 @ 则跳过
                logger.debug(
                    "onebot_group_not_at_skipped",
                    group_id=group_id,
                    user_id=user_id,
                )
                return
            else:
                # 智能回复模式：读取所有群消息，决策是否回复
                should, reason = await self._should_reply_in_group(raw_message, user_id, onebot_ws, group_id=group_id)
                if not should:
                    logger.info(
                        "onebot_group_smart_skip",
                        group_id=group_id,
                        user_id=user_id,
                        reason=reason,
                        message_preview=raw_message[:50],
                    )
                    return
                logger.info(
                    "onebot_group_smart_reply",
                    group_id=group_id,
                    user_id=user_id,
                    reason=reason,
                )

        # 解析角色 ID
        character_id = _resolve_character_id(is_group, group_id)
        if character_id is None:
            logger.warning(
                "onebot_character_not_configured",
                hint="Set ONEBOT_DEFAULT_CHARACTER_ID or onebot_group_character_map",
                is_group=is_group,
                group_id=group_id,
            )
            try:
                await self.send_message(
                    onebot_ws,
                    event_type=detail_type or "private",
                    user_id=user_id,
                    group_id=group_id,
                    message="（机器人尚未配置对话角色，请联系管理员）",
                )
            except Exception as e:
                logger.error("onebot_send_config_error_failed", error=str(e))
            return

        # 获取 LLM 全局实例
        llm_client, prompts_obj, redis_client = _get_llm_globals()
        if llm_client is None or prompts_obj is None:
            logger.warning("onebot_llm_not_ready")
            try:
                await self.send_message(
                    onebot_ws,
                    event_type=detail_type or "private",
                    user_id=user_id,
                    group_id=group_id,
                    message="（服务正在启动中，请稍后再试）",
                )
            except Exception as e:
                logger.error("onebot_send_warmup_error_failed", error=str(e))
            return

        # 映射到内部用户标识
        internal_user_id = f"qq_{user_id}" if user_id is not None else "qq_unknown"

        from src.core.idle_monitor import record_human_activity

        await record_human_activity(redis_client)

        # 调用 MessageService 处理用户消息
        try:
            async with db.session() as session:
                assert llm_client is not None and prompts_obj is not None
                svc = MessageService(
                    session=session,
                    llm=llm_client,
                    prompts=prompts_obj,
                    redis=redis_client,
                )
                result = await svc.handle_user_message(
                    character_id=character_id,
                    user_id=internal_user_id,
                    platform="qq",
                    content=raw_message,
                    group_context=group_context or None,
                )
        except Exception as e:
            logger.error(
                "onebot_message_handle_failed",
                user_id=internal_user_id,
                error=str(e),
                exc_info=True,
            )
            try:
                await self.send_message(
                    onebot_ws,
                    event_type=detail_type or "private",
                    user_id=user_id,
                    group_id=group_id,
                    message="（消息处理失败，请稍后再试）",
                )
            except Exception as send_err:
                logger.error("onebot_send_error_failed", error=str(send_err))
            return

        # 回推角色回复（支持多段）
        reply_text = result.get("content", "")
        if not reply_text:
            logger.warning("onebot_empty_reply", user_id=internal_user_id)
            return

        # 在回复生成完成、即将发送前认领去重槽位，缩小崩溃锁死窗口
        if message_id:
            claimed = await self._claim_reply_slot(self_id, character_id, message_id)
            if not claimed:
                logger.info(
                    "onebot_duplicate_reply_skipped",
                    message_id=message_id,
                    user_id=internal_user_id,
                )
                return

        try:
            await self.send_message(
                onebot_ws,
                event_type=detail_type or "private",
                user_id=user_id,
                group_id=group_id,
                message=reply_text,
            )
        except Exception as e:
            # 发送失败必须释放槽位并向上抛出：
            # 1) 释放槽位避免重放被去重挡住；
            # 2) 向上抛出使 _spawn_dispatch 不执行 XACK+XDEL，交由 _recovery_loop 断连恢复重投。
            if message_id:
                await self._release_reply_slot(self_id, character_id, message_id)
            logger.error(
                "onebot_send_reply_failed",
                user_id=internal_user_id,
                error=str(e),
                exc_info=True,
            )
            raise

    async def _claim_reply_slot(self, self_id: str | None, character_id: UUID, message_id: str) -> bool:
        """认领回复槽位：SETNX 成功者才获得发送资格

        时序约束：必须在回复文本生成成功、即将发送时才认领，
        崩溃丢失窗口从整个处理流程压缩到发送本身。
        键作用域：含 self_id 与角色 ID，多实例/多角色互不压制。

        Redis 不可用时视为无去重层（与原行为一致），直接放行。
        """
        from src.runtime import get_redis

        redis_client = get_redis()
        if redis_client is None:
            return True
        key = _reply_dedup_key(self_id, character_id, message_id)
        return bool(await redis_client.set(key, "1", ex=_REPLY_DEDUP_TTL_SECONDS, nx=True))

    async def _release_reply_slot(self, self_id: str | None, character_id: UUID, message_id: str) -> None:
        """释放回复槽位：发送失败后调用，让重放路径可以重试发送"""
        from src.runtime import get_redis

        redis_client = get_redis()
        if redis_client is None:
            return
        await redis_client.delete(_reply_dedup_key(self_id, character_id, message_id))

    async def _check_inbound_rate_limit(self, chat_kind: str, chat_id: str | int | None) -> bool:
        """每会话入站固定窗口限流，返回 False 表示超限应静默丢弃

        复用 security.RateLimiter 的 INCR+EXPIRE 原子实现；Redis 不可用时与
        回复去重层同理放行（无 Redis 不改变消息语义，只失去保护层）。
        """
        limit = _get_rate_limit_per_minute()
        if limit <= 0 or chat_id is None:
            return True

        from src.runtime import get_redis
        from src.security.rate_limiter import RateLimiter

        redis_client = get_redis()
        if redis_client is None:
            return True
        limiter = RateLimiter(redis_client, key_prefix=f"onebot:rl:{chat_kind}")
        allowed = await limiter.check(str(chat_id), max_requests=limit, window_seconds=_RATE_LIMIT_WINDOW_SECONDS)
        if not allowed:
            logger.warning(
                "onebot_rate_limited",
                chat_kind=chat_kind,
                chat_id=str(chat_id),
                limit=limit,
                window_seconds=_RATE_LIMIT_WINDOW_SECONDS,
            )
        return allowed

    async def _handle_meta_event(self, event: dict[str, Any], onebot_ws: WebSocket) -> None:
        """处理 OneBot 元事件（心跳 / 生命周期），记录连接心跳时间与账号归属。"""
        detail_type = event.get("detail_type") or event.get("meta_event_type")

        # v11/v12 的元事件均携带 self_id：记录连接的账号归属，供按账号路由
        sid = event.get("self_id")
        if sid is not None:
            self._conn_self_id[onebot_ws] = str(sid)

        if detail_type == "heartbeat":
            self._last_heartbeat[onebot_ws] = time.monotonic()
            logger.debug(
                "onebot_heartbeat",
                status=event.get("status"),
                interval=event.get("interval"),
            )
        elif detail_type in ("lifecycle", "enable", "disable"):
            logger.info(
                "onebot_lifecycle",
                sub_type=event.get("sub_type") or detail_type,
            )
        else:
            logger.debug("onebot_meta_event", detail_type=detail_type)

    @staticmethod
    def _group_context_key(group_id: str) -> str:
        return f"onebot:group:{group_id}:recent"

    async def _record_group_message(self, redis: Any, group_id: str, sender: str, text: str) -> None:
        """群消息写入共享上下文环

        LPUSH+LTRIM 保留最近 20 条，24h 过期；单条文本截断 200 字符控制体积。
        """
        entry = json.dumps({"sender": sender[:50], "text": text[:200]}, ensure_ascii=False)
        key = self._group_context_key(group_id)
        await redis.lpush(key, entry)
        await redis.ltrim(key, 0, _GROUP_CONTEXT_MAX_MESSAGES - 1)
        await redis.expire(key, _GROUP_CONTEXT_TTL_SECONDS)

    async def _read_group_context(self, redis: Any, group_id: str) -> list[dict[str, str]]:
        """读取群共享上下文环（旧→新顺序）；坏行跳过

        写入用 LPUSH（列表头=最新），LRANGE 天然最新在前，必须反转才满足
        docstring 契约——LLM 按时间序理解群聊，倒序上下文会让角色误读因果。
        """
        raw_items = await redis.lrange(self._group_context_key(group_id), 0, _GROUP_CONTEXT_MAX_MESSAGES - 1)
        out: list[dict[str, str]] = []
        for item in reversed(raw_items):
            try:
                text = item.decode("utf-8") if isinstance(item, bytes | bytearray) else str(item)
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    out.append({"sender": str(parsed.get("sender", "")), "text": str(parsed.get("text", ""))})
            except Exception:
                continue
        return out

    async def _should_reply_in_group(
        self,
        message: str,
        sender_user_id: str | int | None,
        onebot_ws: WebSocket,
        group_id: str | int | None = None,
    ) -> tuple[bool, str]:
        """群聊智能回复决策 - 调用 MessageService.should_reply_in_group

        流程：
        1. 获取 LLM 全局实例
        2. 解析角色 ID 和角色名（判定与回复必须解析到同一角色）
        3. 调用 MessageService.should_reply_in_group 判断是否回复

        Args:
            message: 群聊消息纯文本
            sender_user_id: 发送者 QQ 号
            onebot_ws: OneBot WebSocket 连接
            group_id: 群 ID（群-角色映射的键；缺省时仅默认角色兜底）

        Returns:
            (should_reply, reason)
        """
        llm_client, prompts_obj, redis_client = _get_llm_globals()
        if llm_client is None or prompts_obj is None:
            return False, "llm_not_ready"

        # 解析角色 ID（群聊场景）：必须带 group_id，否则群-角色映射失效导致判定与回复角色不一致
        character_id = _resolve_character_id(is_group=True, group_id=group_id)
        if character_id is None:
            return False, "character_not_configured"

        # 获取角色名
        character_name = ""
        try:
            async with db.session() as session:
                from src.db.repositories import CharacterRepository

                char_repo = CharacterRepository(session)
                character = await char_repo.get_by_id(character_id)
                if character is not None:
                    character_name = character.name
        except Exception as e:
            logger.warning(
                "group_reply_load_character_failed",
                character_id=str(character_id),
                error=str(e),
            )
            return False, "character_load_error"

        if not character_name:
            return False, "character_name_empty"

        # 调用 MessageService.should_reply_in_group
        try:
            async with db.session() as session:
                assert llm_client is not None and prompts_obj is not None
                svc = MessageService(
                    session=session,
                    llm=llm_client,
                    prompts=prompts_obj,
                    redis=redis_client,
                )
                internal_user_id = f"qq_{sender_user_id}" if sender_user_id is not None else "qq_unknown"
                return await svc.should_reply_in_group(
                    character_id=character_id,
                    character_name=character_name,
                    message=message,
                    sender_user_id=internal_user_id,
                )
        except Exception as e:
            logger.error(
                "group_reply_decision_failed",
                error=str(e),
                exc_info=True,
            )
            return False, f"decision_error:{type(e).__name__}"


def _get_at_only() -> bool:
    """从配置读取群聊是否仅在被 @ 时回复"""
    from src.config import settings

    return settings.onebot_group_at_only


def _get_rate_limit_per_minute() -> int:
    """从配置读取单会话每分钟入站消息上限（0=禁用）"""
    from src.config import settings

    return settings.onebot_rate_limit_per_minute


def _get_send_min_interval_ms() -> int:
    """从配置读取同一会话出站最小发送间隔毫秒（0=禁用）"""
    from src.config import settings

    return settings.onebot_send_min_interval_ms


def _get_heartbeat_stale_seconds() -> float:
    """从配置读取心跳过期阈值秒，超过则主动断开让 OneBot 实现重连"""
    from src.config import settings

    return settings.onebot_heartbeat_stale_seconds


def _resolve_character_id(is_group: bool, group_id: str | int | None) -> UUID | None:
    """解析消息对应的角色 ID

    优先级：
    1. 群聊时：群-角色映射（onebot_group_character_map）
    2. 默认角色（ONEBOT_DEFAULT_CHARACTER_ID）

    Args:
        is_group: 是否为群聊
        group_id: 群 ID

    Returns:
        角色 UUID；未配置返回 None
    """
    if is_group and group_id is not None:
        group_map = _get_group_character_map()
        cid = group_map.get(str(group_id))
        if cid is not None:
            return cid

    return _get_default_character_id()
