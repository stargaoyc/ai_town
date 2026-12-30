"""消息服务：处理用户与角色的 1v1 与群聊对话。

职责：
1. 对入站消息执行 Prompt 注入检测与心理危机安全闸门校验；
2. 短事务落库用户消息后释放数据库连接，装配角色上下文与用户记忆；
3. 调用 LLM 生成流式/非流式回复并执行人设防泄漏出站过滤；
4. 落库角色回复、触发增量摘要压缩与防抖 Person Memory 抽取（无痕轮次全链路隔离）。
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from src.db.models import Character, Message
from src.db.repositories import (
    CharacterRepository,
    ConversationRepository,
    MemoryRepository,
    MessageRepository,
)
from src.llm import LLMClient, PromptTemplates
from src.llm.client import bind_cost_scope, clear_cost_scope
from src.messaging.context_loader import (
    _COGNITION_EMPTY_TEXT as _COGNITION_EMPTY_TEXT,
)
from src.messaging.context_loader import (
    _COGNITION_ITEM_MAX_CHARS as _COGNITION_ITEM_MAX_CHARS,
)
from src.messaging.context_loader import (
    COMPRESSED_HISTORY_LIMIT as COMPRESSED_HISTORY_LIMIT,
)
from src.messaging.context_loader import (
    CONTEXT_COMPRESS_THRESHOLD as CONTEXT_COMPRESS_THRESHOLD,
)
from src.messaging.context_loader import (
    DEFAULT_HISTORY_LIMIT as DEFAULT_HISTORY_LIMIT,
)
from src.messaging.context_loader import ChatContextMixin
from src.messaging.group_reply import GroupReplyMixin
from src.messaging.memory_cues import extract_memory_cues
from src.messaging.reply_utils import (
    _GREETING_MATCHERS as _GREETING_MATCHERS,
)
from src.messaging.reply_utils import (
    _OUTBOUND_LEAK_PATTERNS as _OUTBOUND_LEAK_PATTERNS,
)
from src.messaging.reply_utils import (
    DEFAULT_ERROR_REPLY as DEFAULT_ERROR_REPLY,
)
from src.messaging.reply_utils import (
    GREETING_KEYWORDS as GREETING_KEYWORDS,
)
from src.messaging.reply_utils import (
    GROUP_REPLY_EMOTION_PROBABILITY as GROUP_REPLY_EMOTION_PROBABILITY,
)
from src.messaging.reply_utils import (
    GROUP_REPLY_GREETING_PROBABILITY as GROUP_REPLY_GREETING_PROBABILITY,
)
from src.messaging.reply_utils import (
    GROUP_REPLY_LLM_NO_FALLBACK as GROUP_REPLY_LLM_NO_FALLBACK,
)
from src.messaging.reply_utils import (
    GROUP_REPLY_PROBABILITY_CAP as GROUP_REPLY_PROBABILITY_CAP,
)
from src.messaging.reply_utils import (
    REPLY_EXTRACTION_FALLBACK as REPLY_EXTRACTION_FALLBACK,
)
from src.messaging.reply_utils import (
    JsonFieldStreamExtractor as JsonFieldStreamExtractor,
)
from src.messaging.reply_utils import (
    _build_greeting_matchers as _build_greeting_matchers,
)
from src.messaging.reply_utils import (
    _filter_outbound_reply as _filter_outbound_reply,
)
from src.messaging.reply_utils import (
    _match_greeting_keyword as _match_greeting_keyword,
)
from src.messaging.reply_utils import (
    _probability_roll as _probability_roll,
)
from src.messaging.reply_utils import (
    extract_chat_response,
)
from src.observability.langfuse_tracing import bind_chat_context, clear_chat_context
from src.observability.tracing import trace_span
from src.security.crisis_guard import CrisisGuard
from src.security.prompt_guard import PromptGuard

if TYPE_CHECKING:
    from redis.asyncio import Redis

logger = get_logger(__name__)

# Prompt 与危机防护实例（无状态，进程内复用避免重复构造）
_prompt_guard = PromptGuard()
_crisis_guard = CrisisGuard()


class MessageService(ChatContextMixin, GroupReplyMixin):
    """消息服务：用户与角色对话的核心业务层。"""

    def __init__(
        self,
        session: AsyncSession,
        llm: LLMClient,
        prompts: PromptTemplates,
        redis: Redis | None = None,
    ):
        """
        Args:
            session: 异步数据库会话
            llm: LLM 客户端
            prompts: Prompt 模板管理器
            redis: Redis 客户端（可选，用于读取世界状态注入对话上下文）
        """
        self.session = session
        self.llm = llm
        self.prompts = prompts
        self.redis = redis

        # Repository 实例（与 session 绑定）
        self.conversation_repo = ConversationRepository(session)
        self.message_repo = MessageRepository(session)
        self.character_repo = CharacterRepository(session)
        self.memory_repo = MemoryRepository(session)

    @trace_span("message.process")
    async def handle_user_message(
        self,
        character_id: UUID,
        user_id: str,
        platform: str,
        content: str,
        group_context: list[dict[str, str]] | None = None,
        on_delta: Callable[[str], Awaitable[None]] | None = None,
        *,
        incognito: bool = False,
    ) -> dict[str, Any]:
        """处理用户消息的完整流程

        流程：
        1. 获取/创建会话
        2. 写入用户消息
        3. 加载角色档案 + 对话历史
        4. 检索相关记忆（可选，按需启用）
        5. 调用 LLM 生成回复
        6. 写入角色回复
        7. 更新会话 last_message_at 与 context
        8. 返回回复内容与元数据

        Args:
            character_id: 角色 ID
            user_id: 用户标识
            platform: 来源平台（web/qq/lark/internal）
            content: 用户消息内容

        Returns:
            {
                "conversation_id": UUID,
                "message_id": UUID,        # 角色回复消息 ID
                "content": str,             # 回复内容
                "tokens": int,              # 本轮 token 消耗
                "cost": float,              # 本轮费用 USD
                "error": str | None,        # 错误信息（成功为 None）
            }
        """
        # 0. Prompt 注入检测 + 输入消毒
        start_perf = time.perf_counter()
        is_safe, matched_pattern = _prompt_guard.check_injection(content)
        if not is_safe:
            logger.warning(
                "prompt_injection_blocked",
                character_id=str(character_id),
                user_id=user_id,
                pattern=matched_pattern,
            )
            from src.observability.metrics import MESSAGE_PROCESSED_TOTAL

            MESSAGE_PROCESSED_TOTAL.labels(platform=platform, status="failed").inc()
            return {
                "conversation_id": None,
                "message_id": None,
                "content": "（检测到不安全的内容，已拦截）",
                "tokens": 0,
                "cost": 0.0,
                "error": "prompt_injection_blocked",
            }

        # 0.5 心理危机安全闸门：明确自伤/极端危机信号优先于角色扮演，返回权威求助资源且不写入角色长期记忆
        is_crisis, crisis_rule = _crisis_guard.check_crisis(content)
        if is_crisis:
            from src.observability.metrics import MESSAGE_PROCESSED_TOTAL

            MESSAGE_PROCESSED_TOTAL.labels(platform=platform, status="success").inc()
            support_text = CrisisGuard.support_reply()
            # 不经 on_delta 推入虚拟角色气泡，直接交由最终 reply 帧渲染为独立权威求助卡片，避免流式闪现割裂
            logger.warning(
                "crisis_safety_routed",
                character_id=str(character_id),
                user_id=user_id,
                rule=crisis_rule,
            )
            return {
                "conversation_id": None,
                "message_id": None,
                "content": support_text,
                "tokens": 0,
                "cost": 0.0,
                "error": "crisis_safety_routed",
            }

        # 用户主动发来正常消息：重置该角色对本用户的连续未回复主动分享计数
        if self.redis is not None:
            from src.messaging.share_preferences import reset_share_ignored

            await reset_share_ignored(self.redis, user_id, str(character_id))

        # 落库仅做控制/零宽字符清理与长度截断；HTML 转义与引号隔离留到 Prompt 组装期单次执行，防展示污染与二次转义
        content = _prompt_guard.clean_for_storage(content)

        # 1. 获取/创建会话
        conversation = await self.conversation_repo.get_or_create(
            character_id=character_id,
            user_id=user_id,
            platform=platform,
        )

        # 2. 写入用户消息（无痕轮次在 extra_data 显式标记，供后续摘要压缩与纪念册导出跳过）
        user_extra = {"incognito": True} if incognito else None
        if user_extra is not None:
            user_msg = await self.message_repo.add(
                conversation_id=conversation.id,
                sender="user",
                content=content,
                extra_data=user_extra,
            )
        else:
            user_msg = await self.message_repo.add(
                conversation_id=conversation.id,
                sender="user",
                content=content,
            )

        # 3. 加载角色档案
        character_data = await self.character_repo.get_character_with_state(character_id)
        if character_data is None:
            logger.warning(
                "character_not_found_for_conversation",
                character_id=str(character_id),
                conversation_id=str(conversation.id),
            )
            # 写入系统消息提示用户
            await self.message_repo.add(
                conversation_id=conversation.id,
                sender="system",
                content=f"角色 {character_id} 不存在或已下线",
            )
            await self.session.commit()
            from src.observability.metrics import MESSAGE_PROCESSED_TOTAL

            MESSAGE_PROCESSED_TOTAL.labels(platform=platform, status="failed").inc()
            return {
                "conversation_id": conversation.id,
                "message_id": None,
                "content": DEFAULT_ERROR_REPLY,
                "tokens": 0,
                "cost": 0.0,
                "error": "character_not_found",
            }

        character, state = character_data

        # 4. 构造 LLM 上下文（正常轮次适度放宽拉取窗口，避免穿插的无痕轮次挤掉有效普通对话上下文）
        history_fetch_limit = DEFAULT_HISTORY_LIMIT + 1 if incognito else DEFAULT_HISTORY_LIMIT * 2 + 1
        history = await self.message_repo.list_recent(
            conversation_id=conversation.id,
            limit=history_fetch_limit,
        )
        # 在进入多会话上下文读取与长耗时 LLM 流式生成前先提交用户消息并归还数据库连接，
        # 避免高并发下持外层连接再开嵌套 db.session() 触发连接池自死锁或长时间 idle-in-transaction
        await self.session.commit()

        # 排除刚写入的当前用户消息，避免在 [对话历史] 与 [用户消息] 中重复注入浪费 Token
        user_msg_id = getattr(user_msg, "id", None)
        if user_msg_id is not None:
            history = [m for m in history if getattr(m, "id", None) != user_msg_id]
        elif (
            history
            and getattr(history[-1], "sender", None) == "user"
            and getattr(history[-1], "content", None) == content
        ):
            history = history[:-1]
        if not incognito:
            # 正常轮次排除历史无痕对话，防止私密倾诉经上下文回流后续回复并间接写入长期 PersonMemory
            history = [
                m
                for m in history
                if not (isinstance((extra := getattr(m, "extra_data", None)), dict) and extra.get("incognito"))
            ]
        # 若用户执行过「重新认识」重置记忆，排除重置时刻之前的历史消息进入 LLM Prompt（聊天记录本身仍保留在库中）
        conv_ctx = getattr(conversation, "context", None)
        raw_reset_at = conv_ctx.get("reset_at") if isinstance(conv_ctx, dict) else None
        if isinstance(raw_reset_at, str) and raw_reset_at.strip():
            from datetime import UTC, datetime

            try:
                reset_dt = datetime.fromisoformat(raw_reset_at.strip())
                if reset_dt.tzinfo is None:
                    reset_dt = reset_dt.replace(tzinfo=UTC)
                filtered_history = []
                for m in history:
                    msg_ts = getattr(m, "created_at", None)
                    if msg_ts is None:
                        continue
                    cmp_ts = msg_ts.replace(tzinfo=UTC) if msg_ts.tzinfo is None else msg_ts
                    if cmp_ts > reset_dt:
                        filtered_history.append(m)
                history = filtered_history
            except ValueError:
                pass
        history = history[-DEFAULT_HISTORY_LIMIT:]

        context = await self._build_context(
            conversation=conversation,
            character=character,
            state=state,
            history=history,
            group_context=group_context,
            user_message=content,
        )

        # 5. 调用 LLM 生成回复
        # 会话上下文仅覆盖主生成段：Langfuse 靠 session_id 把同一会话的
        # trace 归组，缺失时对话在 UI 中无法按用户回溯
        bind_chat_context(session_id=str(conversation.id), user_id=user_id)
        # 预算归属绑定到用户，避免单用户高频对话挤占全局配额
        bind_cost_scope(character_id=str(character_id), user_id=user_id)
        try:
            if on_delta is not None:
                reply_text, tokens, cost, error = await self._generate_reply(
                    character=character,
                    context=context,
                    history=history,
                    user_message=content,
                    on_delta=on_delta,
                )
            else:
                reply_text, tokens, cost, error = await self._generate_reply(
                    character=character,
                    context=context,
                    history=history,
                    user_message=content,
                )
        finally:
            clear_cost_scope()
            clear_chat_context()

        # 6. 写入角色回复（提取至多 3 条高相关「回忆线索」供前端气泡微标签展示，提升记忆可感知性）
        memory_cues = self._extract_memory_cues(context, reply_text) if not error else []
        extra_data: dict[str, Any] | None = None
        if error:
            extra_data = {"error": error}
        elif memory_cues:
            extra_data = {"memory_cues": memory_cues}
        if incognito:
            extra_data = {**(extra_data or {}), "incognito": True}

        # 生成失败（error 非 None）时 reply_text 为兜底文案，不能以「character」
        # 身份落库：否则会作为角色自己的话混入后续 prompt 的 history，污染人设。
        # history 组装只保留 user/character 两种 sender，system 消息天然被排除
        sender = "system" if error else "character"
        reply_msg = await self.message_repo.add(
            conversation_id=conversation.id,
            sender=sender,
            content=reply_text,
            tokens=tokens,
            cost=cost,
            extra_data=extra_data,
        )
        # 回复落库后立即提交，再执行可能触发 LLM 摘要的上下文压缩，避免持事务等待压缩 HTTP RTT
        await self.session.commit()

        # 7. 更新会话（轻量更新 last_message_at，必要时压缩 context）
        await self._maybe_compress_context(conversation, character)

        await self.session.commit()

        from src.observability.metrics import MESSAGE_PROCESSED_TOTAL, MESSAGE_PROCESSING_DURATION

        duration = time.perf_counter() - start_perf
        if error:
            MESSAGE_PROCESSED_TOTAL.labels(platform=platform, status="failed").inc()
        else:
            MESSAGE_PROCESSED_TOTAL.labels(platform=platform, status="success").inc()
            MESSAGE_PROCESSING_DURATION.observe(duration)

        logger.info(
            "message_handled",
            conversation_id=str(conversation.id),
            character_id=str(character_id),
            user_id=user_id,
            reply_length=len(reply_text),
            tokens=tokens,
            cost=cost,
            error=error,
        )

        # 异步更新角色对用户的记忆（仅在回复成功且非无痕轮次时触发，防止隐私倾诉或报错文案污染长期记忆）
        if not error and not incognito:
            try:
                from src.db.session import db
                from src.memory.person_memory_service import (
                    PersonMemoryService,
                    schedule_debounced_person_memory_update,
                )

                pm_service = PersonMemoryService(
                    session_factory=db.session,  # 使用独立的 session factory
                    llm_client=self.llm,
                    prompts=self.prompts,
                )
                schedule_debounced_person_memory_update(
                    service=pm_service,
                    character_id=character_id,
                    character_name=character.name,
                    user_id=user_id,
                    platform=platform,
                    user_message=content,
                    character_reply=reply_text,
                    source_message_id=user_msg_id if isinstance(user_msg_id, UUID) else None,
                )
            except Exception as e:
                logger.warning("person_memory_spawn_failed", error=str(e))  # 记忆更新失败不影响主流程

        return {
            "conversation_id": conversation.id,
            "message_id": reply_msg.id,
            "content": reply_text,
            "tokens": tokens,
            "cost": cost,
            "error": error,
            "memory_cues": memory_cues,
            "incognito": incognito,
        }

    @staticmethod
    def _extract_memory_cues(context: dict[str, Any], reply_text: str, *, max_cues: int = 2) -> list[str]:
        """从本轮对话上下文提炼轻量回忆线索（委托 `memory_cues.extract_memory_cues`）。"""
        return extract_memory_cues(context, reply_text, max_cues=max_cues)

    async def _generate_reply(
        self,
        character: Character,
        context: dict[str, Any],
        history: list[Message],
        user_message: str,
        on_delta: Callable[[str], Awaitable[None]] | None = None,
    ) -> tuple[str, int, float, str | None]:
        """调用 LLM 生成角色回复（提供 `on_delta` 时启用 Token 级流式输出）。"""
        history_text = "\n".join(
            [
                f"{'用户' if m.sender == 'user' else character.name}: {m.content}"
                for m in history
                if m.sender in ("user", "character")
            ]
        )

        try:
            safe_user_message = _prompt_guard.wrap_user_message(user_message)
            system_prompt: str | None = None
            if self.prompts.has_system("chat"):
                system_prompt = self.prompts.render_system("chat", **context)
            prompt = self.prompts.render(
                "chat",
                **context,
                history=history_text,
                user_message=safe_user_message,
            )

            if on_delta is not None and hasattr(self.llm, "chat_stream_with_usage"):
                extractor = JsonFieldStreamExtractor("response")

                async def _on_raw_chunk(raw_chunk: str) -> None:
                    delta = extractor.feed(raw_chunk)
                    if delta:
                        await on_delta(delta)

                response, usage = await self.llm.chat_stream_with_usage(
                    prompt,
                    system_prompt=system_prompt,
                    on_chunk=_on_raw_chunk,
                )
            else:
                response, usage = await self.llm.chat_with_usage(prompt, system_prompt=system_prompt)

            reply_text = self._extract_chat_response(response)
            reply_text = _filter_outbound_reply(reply_text)
            return reply_text, usage.total_tokens, usage.cost, None

        except Exception as e:
            logger.error(
                "llm_reply_failed",
                character_id=str(character.id),
                error=str(e),
                exc_info=True,
            )
            return DEFAULT_ERROR_REPLY, 0, 0.0, str(e)

    @staticmethod
    def _extract_chat_response(raw: str) -> str:
        """从 LLM 输出中提取回复文本（委托 reply_utils.extract_chat_response）。"""
        return extract_chat_response(raw)
