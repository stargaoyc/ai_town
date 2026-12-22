"""主动分享链路 - 角色主动向用户推送消息

设计目标（roadmap 6.2）：
- 分享意图评估：角色在 Tick 中产生"想分享"的意图时，LLM 评估是否合适
- 分享文案生成：以角色性格生成自然语言，不暴露工程概念
- 发送调度：通过 WebSocketManager 推送给相关用户，避免刷屏

触发场景：
1. 角色完成重要 Action（如获得新物品、达成里程碑）
2. 角色情绪强烈变化（兴奋/沮丧）
3. 角色与他人发生有趣互动
4. 定时日常分享（早安/晚安/吃饭）

调用方式：
    由 CharacterTickEngine 在 Action 执行完成后调用：
    await sharing_service.evaluate_and_share(character_id, action_record, state)

    或由 WorldEngine 在特定事件触发：
    await sharing_service.send_routine_share(character_id, "morning_greeting")
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from src.config import settings
from src.db.models import ActionRecord, Character, CharacterState, OutboxEvent
from src.db.repositories import (
    ActionRepository,
    CharacterRepository,
    ConversationRepository,
    MessageRepository,
)
from src.db.session import db as db
from src.llm import LLMClient, PromptTemplates
from src.messaging.service import _filter_outbound_reply
from src.observability.metrics import OUTBOX_EVENTS_TOTAL
from src.runtime import RUNTIME_INSTANCE_ID

if TYPE_CHECKING:
    from redis.asyncio import Redis

logger = get_logger(__name__)


# 触发分享的 Action 白名单（与 actions/registry.py 注册 ID 对齐）
SHAREABLE_ACTION_IDS = frozenset(
    {
        "chat_with",
        "group_activity",
        "work_parttime_cafe",
        "work_parttime_store",
        "read_book",
        "study",
        "eat",
    }
)

# 触发分享的情绪状态
SHAREABLE_MOODS = {"excited", "happy", "surprised", "proud"}


class ProactiveSharingService:
    """主动分享服务

    使用方式：
        async with db.session() as session:
            svc = ProactiveSharingService(
                session=session,
                llm=llm,
                prompts=prompts,
                ws_manager=ws_manager,
            )
            await svc.evaluate_and_share(character_id, action_record, state)
    """

    def __init__(
        self,
        session: AsyncSession,
        llm: LLMClient,
        prompts: PromptTemplates,
        ws_manager: Any = None,
        redis: Redis | None = None,
    ):
        """
        Args:
            session: 异步数据库会话
            llm: LLM 客户端
            prompts: Prompt 模板管理器
            ws_manager: WebSocket 管理器（可选，无则不推送实时消息）
            redis: Redis 客户端（可选，用于读取世界状态）
        """
        self.session = session
        self.llm = llm
        self.prompts = prompts
        self.ws_manager = ws_manager
        self.redis = redis

        self.character_repo = CharacterRepository(session)
        self.conversation_repo = ConversationRepository(session)
        self.message_repo = MessageRepository(session)
        self._last_delivered_qq_numbers: list[str] = []

    async def prepare_share_candidate(
        self,
        character_id: UUID,
        action: ActionRecord | None = None,
        state: CharacterState | None = None,
    ) -> tuple[Character | None, CharacterState | None, str]:
        """阶段一（短会话）：完成角色检查、分享意图判定与冷却/日限额门控，不执行 LLM 调用。"""
        character_data = await self.character_repo.get_character_with_state(character_id)
        if character_data is None:
            return None, None, "character_not_found"

        character, current_state = character_data
        if state is None:
            state = current_state
        if not character.is_active:
            return None, None, "character_inactive"

        should_share, intent_reason = self._evaluate_intent(action, state)
        if not should_share:
            return None, None, intent_reason

        if not await self._check_cooldown(character_id):
            return None, None, "cooldown_active"

        if await self._get_today_share_count(character_id) >= settings.share_daily_limit:
            return None, None, "daily_limit_reached"

        return character, state, "ok"

    async def deliver_prepared_share(
        self,
        character_id: UUID,
        character: Character,
        state: CharacterState,
        content: str,
        action: ActionRecord | None = None,
    ) -> dict[str, Any]:
        """阶段三（短会话）：将事务外生成好的文案落库并扇出至在线用户。"""
        recipients = await self._deliver_share(character_id, character, content)
        logger.info(
            "proactive_share_sent",
            character_id=str(character_id),
            character_name=character.name,
            content_length=len(content),
            recipients=recipients,
            trigger_action=action.action_id if action else None,
            mood=state.mood,
        )
        return {
            "shared": True,
            "reason": "ok",
            "content": content,
            "recipients": recipients,
            "qq_numbers": list(self._last_delivered_qq_numbers),
        }

    async def evaluate_and_share(
        self,
        character_id: UUID,
        action: ActionRecord | None = None,
        state: CharacterState | None = None,
    ) -> dict[str, Any]:
        """评估并执行主动分享

        流程：
        1. 加载角色与状态
        2. 检查分享频率限制（冷却 + 日限额）
        3. 评估分享意图（基于 action 类型与情绪）
        4. 若决定分享，生成文案
        5. 推送给所有与该角色有活跃会话的用户

        Args:
            character_id: 角色 ID
            action: 触发分享的 Action（可选）
            state: 角色当前状态（可选，未提供则从 DB 加载）

        Returns:
            {
                "shared": bool,
                "reason": str,           # 未分享的原因
                "content": str | None,   # 分享文案（shared=True 时）
                "recipients": int,       # 推送用户数
            }
        """
        # 1. 加载角色与状态
        character_data = await self.character_repo.get_character_with_state(character_id)
        if character_data is None:
            return {"shared": False, "reason": "character_not_found", "content": None, "recipients": 0}

        character, current_state = character_data
        if state is None:
            state = current_state

        # 不活跃角色不分享
        if not character.is_active:
            return {"shared": False, "reason": "character_inactive", "content": None, "recipients": 0}

        # 2. 评估分享意图
        should_share, intent_reason = self._evaluate_intent(action, state)
        if not should_share:
            return {"shared": False, "reason": intent_reason, "content": None, "recipients": 0}

        # 3. 检查频率限制
        cooldown_ok = await self._check_cooldown(character_id)
        if not cooldown_ok:
            return {"shared": False, "reason": "cooldown_active", "content": None, "recipients": 0}

        daily_count = await self._get_today_share_count(character_id)
        if daily_count >= settings.share_daily_limit:
            return {"shared": False, "reason": "daily_limit_reached", "content": None, "recipients": 0}

        # 4. 生成分享文案
        content = await self._generate_share_content(character, action, state)
        if not content:
            return {"shared": False, "reason": "content_generation_failed", "content": None, "recipients": 0}

        # 5. 推送给所有活跃会话用户
        recipients = await self._deliver_share(character_id, character, content)

        logger.info(
            "proactive_share_sent",
            character_id=str(character_id),
            character_name=character.name,
            content_length=len(content),
            recipients=recipients,
            trigger_action=action.action_id if action else None,
            mood=state.mood,
        )

        return {
            "shared": True,
            "reason": "ok",
            "content": content,
            "recipients": recipients,
            "qq_numbers": list(self._last_delivered_qq_numbers),
        }

    async def send_routine_share(
        self,
        character_id: UUID,
        routine_type: str,
    ) -> dict[str, Any]:
        """发送日常分享（早安/晚安/吃饭等定时分享）

        Args:
            character_id: 角色 ID
            routine_type: 日常类型（morning_greeting/evening_greeting/meal_time/etc）

        Returns:
            同 evaluate_and_share 返回结构
        """
        character_data = await self.character_repo.get_character_with_state(character_id)
        if character_data is None:
            return {"shared": False, "reason": "character_not_found", "content": None, "recipients": 0}

        character, state = character_data
        if not character.is_active:
            return {"shared": False, "reason": "character_inactive", "content": None, "recipients": 0}

        # 日常分享也检查日限额（但不检查 action 触发冷却）
        daily_count = await self._get_today_share_count(character_id)
        if daily_count >= settings.share_daily_limit:
            return {"shared": False, "reason": "daily_limit_reached", "content": None, "recipients": 0}

        content = await self._generate_routine_content(character, state, routine_type)
        if not content:
            return {"shared": False, "reason": "content_generation_failed", "content": None, "recipients": 0}

        recipients = await self._deliver_share(character_id, character, content)

        logger.info(
            "routine_share_sent",
            character_id=str(character_id),
            character_name=character.name,
            routine_type=routine_type,
            recipients=recipients,
        )

        return {
            "shared": True,
            "reason": "ok",
            "content": content,
            "recipients": recipients,
            "qq_numbers": list(self._last_delivered_qq_numbers),
        }

    def _evaluate_intent(
        self,
        action: ActionRecord | None,
        state: CharacterState,
    ) -> tuple[bool, str]:
        """评估分享意图（本地规则 + 概率控制）

        基于 action 类型、情绪状态、随机概率的综合判断。
        概率值从配置读取，可通过环境变量或前端动态调整。

        Returns:
            (should_share, reason)
        """
        import random

        # 规则 1：特定 Action 完成时分享（概率从配置读取）
        if action and action.action_id in SHAREABLE_ACTION_IDS:
            if random.random() < settings.share_probability_action:
                return True, f"action_{action.action_id}"
            return False, f"action_{action.action_id}_skip"

        # 规则 2：强烈情绪时分享（概率从配置读取）
        if state.mood and state.mood in SHAREABLE_MOODS:
            if random.random() < settings.share_probability_mood:
                return True, f"mood_{state.mood}"
            return False, f"mood_{state.mood}_skip"

        # 规则 3：位置变化时偶尔分享（概率从配置读取）
        if action and action.action_id == "move":
            if random.random() < settings.share_probability_location:
                return True, "location_change"
            return False, "location_change_skip"

        # 规则 4：日常行为偶尔分享
        if action and action.action_id in ("relax", "use_phone", "eat_at_home"):
            if random.random() < settings.share_probability_routine:
                return True, f"routine_{action.action_id}"
            return False, f"routine_{action.action_id}_skip"

        # 规则 5：无触发条件
        return False, "no_trigger"

    async def _check_cooldown(self, character_id: UUID) -> bool:
        """检查分享冷却（基于最近一次分享的 share_id 时间）

        按 share_id 去重，避免一次分享投递给多个用户导致冷却误判。
        若距现在不足 SHARE_COOLDOWN_SECONDS 则冷却中。
        """
        from datetime import timedelta

        from src.db.models import Conversation, Message

        cutoff = datetime.now(UTC) - timedelta(seconds=settings.share_cooldown_seconds)

        # 按 share_id 去重查询最近一次分享时间
        stmt = (
            select(func.max(Message.created_at))
            .join(Conversation, Conversation.id == Message.conversation_id)
            .where(
                Conversation.character_id == character_id,
                Message.sender == "character",
                Message.created_at >= cutoff,
                Message.extra_data["share_type"].astext.isnot(None),
            )
        )
        result = await self.session.execute(stmt)
        last_share = result.scalar_one_or_none()

        # 若冷却期内有分享记录，则冷却中
        return last_share is None

    async def _get_today_share_count(self, character_id: UUID) -> int:
        """获取今日该角色的主动分享次数（按 share_id 去重）"""
        from datetime import datetime

        from src.db.models import Conversation, Message

        # 今日 UTC 0 点
        today_start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)

        # 按 share_id 去重计数（一次分享投递给多个用户只算一次）
        stmt = (
            select(func.count(func.distinct(Message.extra_data["share_id"].astext)))
            .select_from(Message)
            .join(Conversation, Conversation.id == Message.conversation_id)
            .where(
                Conversation.character_id == character_id,
                Message.sender == "character",
                Message.created_at >= today_start,
                Message.extra_data["share_type"].astext.isnot(None),
            )
        )
        result = await self.session.execute(stmt)
        return int(result.scalar_one())

    async def _generate_share_content(
        self,
        character: Character,
        action: ActionRecord | None,
        state: CharacterState,
    ) -> str | None:
        """调用 LLM 生成分享文案

        Prompt 设计：
        - 以角色第一人称
        - 自然口语化，不暴露"系统消息"特征
        - 结合 action 结果与当前情绪
        - 注入世界状态约束时间/天气
        - 控制长度（50-100 字）
        """
        personality = (character.traits or {}).get("personality", [])
        personality_text = "、".join(personality) if isinstance(personality, list) else str(personality)

        action_desc = "刚做了一件事"
        if action:
            action_desc = f"刚{action.action_name or '做了一件事'}"
            if action.result:
                action_desc += f"，{action.result}"

        mood_desc = state.mood or "calm"

        # 读取世界状态
        world_section = ""
        if self.redis:
            try:
                world_state = await self.redis.hgetall("world:state")
                if world_state:
                    import json

                    world_time_raw = str(world_state.get("world_time", ""))
                    try:
                        world_time = json.loads(world_time_raw)
                        if not isinstance(world_time, str):
                            world_time = world_time_raw
                    except (json.JSONDecodeError, TypeError):
                        world_time = world_time_raw
                    weather = str(world_state.get("weather", "sunny"))
                    world_section = f"当前虚拟时间: {world_time}，天气: {weather}\n"
            except Exception:
                pass

        prompt = self.prompts.render(
            "share_event",
            character_name=character.name,
            personality=personality_text,
            world_section=world_section,
            action_desc=action_desc,
            mood_desc=mood_desc,
        )

        try:
            content = await self.llm.chat(prompt, system_prompt=self.prompts.render("safety"))
            # 清理可能的引号包裹
            content = content.strip().strip('"').strip("'")
            if len(content) < 5:
                return None
            return _filter_outbound_reply(content[:500])  # 截断超长内容 + 出站过滤
        except Exception as e:
            logger.error(
                "share_content_generation_failed",
                character_id=str(character.id),
                error=str(e),
                exc_info=True,
            )
            return None

    async def _generate_routine_content(
        self,
        character: Character,
        state: CharacterState,
        routine_type: str,
    ) -> str | None:
        """生成日常分享文案（早安/晚安等）"""
        personality = (character.traits or {}).get("personality", [])
        personality_text = "、".join(personality) if isinstance(personality, list) else str(personality)

        routine_prompts = {
            "morning_greeting": "清晨醒来，向朋友问好，分享新的一天的期待",
            "evening_greeting": "夜深了，向朋友道晚安，分享今天的小感悟",
            "meal_time": "正在吃饭，分享当下的美食与心情",
            "weekend": "周末到了，分享轻松愉快的心情",
        }

        routine_desc = routine_prompts.get(routine_type, "想跟朋友聊聊天")

        prompt = self.prompts.render(
            "share_routine",
            character_name=character.name,
            personality=personality_text,
            mood=state.mood or "calm",
            location=state.location or "家中",
            routine_desc=routine_desc,
        )

        try:
            content = await self.llm.chat(prompt, system_prompt=self.prompts.render("safety"))
            content = content.strip().strip('"').strip("'")
            if len(content) < 5:
                return None
            return _filter_outbound_reply(content[:500])
        except Exception as e:
            logger.error(
                "routine_content_generation_failed",
                character_id=str(character.id),
                routine_type=routine_type,
                error=str(e),
                exc_info=True,
            )
            return None

    async def _deliver_share(
        self,
        character_id: UUID,
        character: Character,
        content: str,
    ) -> int:
        """将分享消息推送给所有与该角色有活跃会话的用户

        - 写入 messages 表（sender=character, extra_data.share_type 标记）
        - 通过 WebSocketManager 实时推送（若可用）
        - 同一次分享的所有投递共享同一个 share_id，便于去重展示

        Returns:
            推送的用户数
        """
        # 查询所有活跃会话
        conversations = await self.conversation_repo.list_by_character(
            character_id=character_id,
            limit=100,
        )

        self._last_delivered_qq_numbers = []
        if not conversations:
            return 0

        from uuid import uuid4

        share_id = str(uuid4())  # 同一次分享的唯一 ID，所有投递共享
        now = datetime.now(UTC)

        from src.messaging.share_preferences import record_share_sent_to_user, should_suppress_share

        seen_users: set[str] = set()
        qq_numbers: set[str] = set()
        suppressed_users: dict[str, str] = {}
        char_id_str = str(character_id)
        char_name = character.name
        for conv in conversations:
            # 用户侧免打扰时段 / 角色静音 / 连续忽略自适应退避
            if self.redis is not None and conv.user_id not in suppressed_users:
                suppress, suppress_reason = await should_suppress_share(self.redis, conv.user_id, char_id_str)
                if suppress:
                    suppressed_users[conv.user_id] = suppress_reason or "suppressed"
                    logger.info(
                        "proactive_share_suppressed_by_user_pref",
                        character_id=char_id_str,
                        user_id=conv.user_id,
                        reason=suppress_reason,
                    )
                    continue
            elif conv.user_id in suppressed_users:
                continue

            try:
                # 单条会话使用 SAVEPOINT，避免某条失败回滚前面已成功写入的会话消息
                if hasattr(self.session, "begin_nested"):
                    async with self.session.begin_nested():
                        await self.message_repo.add(
                            conversation_id=conv.id,
                            sender="character",
                            content=content,
                            extra_data={
                                "share_type": "proactive",
                                "share_id": share_id,
                                "character_id": char_id_str,
                                "character_name": char_name,
                                "sent_at": now.isoformat(),
                            },
                        )
                else:
                    try:
                        await self.message_repo.add(
                            conversation_id=conv.id,
                            sender="character",
                            content=content,
                            extra_data={
                                "share_type": "proactive",
                                "share_id": share_id,
                                "character_id": char_id_str,
                                "character_name": char_name,
                                "sent_at": now.isoformat(),
                            },
                        )
                    except Exception:
                        await self.session.rollback()
                        raise
                seen_users.add(conv.user_id)
                if getattr(conv, "platform", None) == "qq":
                    uid_str = str(conv.user_id or "")
                    if uid_str.startswith("qq_") and uid_str[3:].isdigit():
                        qq_numbers.add(uid_str[3:])
            except Exception as e:
                logger.error(
                    "share_delivery_failed",
                    conversation_id=str(conv.id),
                    user_id=conv.user_id,
                    error=str(e),
                    exc_info=True,
                )

        self._last_delivered_qq_numbers = sorted(qq_numbers)
        if not seen_users:
            return 0

        # 同事务记录 share.created Outbox 事件，供拆分部署下的 API/Gateway 副本跨进程推送 WS 与 QQ
        if seen_users:
            self.session.add(
                OutboxEvent(
                    event_type="share.created",
                    aggregate_type="character",
                    aggregate_id=char_id_str,
                    payload={
                        "share_id": share_id,
                        "character_id": char_id_str,
                        "character_name": char_name,
                        "content": content,
                        "user_ids": sorted(seen_users),
                        "qq_numbers": sorted(qq_numbers),
                        "sent_at": now.isoformat(),
                        "origin": RUNTIME_INSTANCE_ID,
                    },
                )
            )
            OUTBOX_EVENTS_TOTAL.labels(event_type="share.created", status="recorded").inc()

        # 先 commit 落库，再触发本进程推送，避免消息回滚导致幽灵投递
        await self.session.commit()

        # 受管后台任务：传递纯字符串值，避免跨会话持有 ORM 实体引用
        from src.core.background import spawn_background

        for user_id in seen_users:
            if self.redis is not None:
                await record_share_sent_to_user(self.redis, user_id, char_id_str)
            spawn_background(
                self._push_ws_share(user_id, char_id_str, char_name, content, now),
                name=f"share_ws:{char_id_str}:{user_id}",
            )
            spawn_background(
                self._push_share_notification(user_id, char_name, content),
                name=f"share_notif:{char_id_str}:{user_id}",
            )

        return len(seen_users)

    async def _push_ws_share(
        self,
        user_id: str,
        character_id: str,
        character_name: str,
        content: str,
        now: datetime,
    ) -> None:
        """后台推送 WebSocket 分享消息。"""
        if self.ws_manager is None:
            return
        try:
            await self.ws_manager.send_to_user(
                user_id=user_id,
                character_id=character_id,
                message={
                    "type": "share",
                    "content": content,
                    "character_name": character_name,
                    "character_id": character_id,
                    "timestamp": now.isoformat(),
                },
            )
        except Exception as e:
            logger.debug("ws_push_failed", user_id=user_id, error=str(e))

    async def _push_share_notification(self, user_id: str, character_name: str, content: str) -> None:
        """后台创建通知中心记录"""
        try:
            from src.runtime import create_notification

            await create_notification(
                user_id=user_id,
                notif_type="share",
                title=f"{character_name} 向你分享了动态",
                content=content[:200],
            )
        except Exception as e:
            logger.debug("notification_create_failed", user_id=user_id, error=str(e))


async def run_tick_proactive_share(character_id: UUID) -> None:
    """Character Tick 的主动分享入口

    由 main.py 装配层注册到 runtime，core 层经 runtime 回调解耦对 messaging 的依赖。
    逻辑自 CharacterTickEngine._maybe_proactive_share / _push_share_to_qq 平移。
    """
    from src.runtime import get_llm, get_prompts, get_redis, get_ws_manager

    redis = get_redis()
    llm = get_llm()
    prompts = get_prompts()
    if redis is None or llm is None or prompts is None:
        logger.debug("proactive_share_runtime_unavailable", character_id=str(character_id))
        return

    # 阶段一（短会话）：读取最近动作并完成分享资格与冷却/日限额门控，立即归还 DB 连接
    action_record = None
    character_obj: Character | None = None
    state_obj: CharacterState | None = None
    skip_reason = "ok"
    try:
        async with db.session() as session:
            action_repo = ActionRepository(session)
            recent_actions = await action_repo.get_by_character(character_id, limit=1)
            if recent_actions:
                action_record = recent_actions[0]
            pre_svc = ProactiveSharingService(
                session=session,
                llm=llm,
                prompts=prompts,
                ws_manager=get_ws_manager(),
                redis=redis,
            )
            character_obj, state_obj, skip_reason = await pre_svc.prepare_share_candidate(
                character_id=character_id,
                action=action_record,
                state=None,
            )
    except Exception as e:
        logger.warning("proactive_share_prepare_failed", character_id=str(character_id), error=str(e))
        return

    if character_obj is None or state_obj is None:
        logger.debug("proactive_share_skipped", character_id=str(character_id), reason=skip_reason)
        return

    # 阶段二（事务外）：调用 LLM 生成分享文案，绝不持数据库连接等待外部 HTTP RTT
    content = await pre_svc._generate_share_content(character_obj, action_record, state_obj)
    if not content:
        logger.debug("proactive_share_skipped", character_id=str(character_id), reason="content_generation_failed")
        return

    # 阶段三（短会话）：写入消息与 Outbox 并扇出投递
    async with db.session() as session:
        sharing_svc = ProactiveSharingService(
            session=session,
            llm=llm,
            prompts=prompts,
            ws_manager=get_ws_manager(),
            redis=redis,
        )
        result = await sharing_svc.deliver_prepared_share(
            character_id=character_id,
            character=character_obj,
            state=state_obj,
            content=content,
            action=action_record,
        )

    if not result.get("shared"):
        logger.debug(
            "proactive_share_skipped",
            character_id=str(character_id),
            reason=result.get("reason"),
        )
        return

    content = result.get("content", "")
    recipients = result.get("recipients", 0)
    logger.info(
        "proactive_share_delivered",
        character_id=str(character_id),
        recipients=recipients,
        content_length=len(content),
    )

    if content and recipients > 0:
        await _push_share_to_qq(character_id, content, qq_numbers=result.get("qq_numbers"))


async def _push_share_to_qq(
    character_id: UUID,
    content: str,
    *,
    qq_numbers: list[str] | None = None,
) -> None:
    """将主动分享推送到 QQ 平台未触发防打扰规则的活跃用户。"""
    from src.messaging.share_preferences import should_suppress_share
    from src.runtime import get_onebot_adapter, get_redis

    try:
        onebot_adapter = get_onebot_adapter()
    except (ImportError, AttributeError):
        logger.debug("onebot_adapter_not_available_for_share")
        return

    if onebot_adapter is None:
        return

    target_qq_numbers: list[str]
    if qq_numbers is not None:
        target_qq_numbers = [str(q) for q in qq_numbers if str(q).isdigit()]
    else:
        try:
            async with db.session() as session:
                conv_repo = ConversationRepository(session)
                conversations = await conv_repo.list_by_character(
                    character_id=character_id,
                    limit=100,
                )
        except Exception as e:
            logger.warning("qq_share_list_conversations_failed", character_id=str(character_id), error=str(e))
            return

        redis = get_redis()
        char_id_str = str(character_id)
        seen_qq: set[str] = set()
        target_qq_numbers = []
        for conv in conversations:
            if conv.platform != "qq":
                continue
            user_id_str = conv.user_id or ""
            if not user_id_str.startswith("qq_"):
                continue
            qq_number = user_id_str[3:]
            if not qq_number or not qq_number.isdigit() or qq_number in seen_qq:
                continue
            if redis is not None:
                suppressed, _reason = await should_suppress_share(redis, user_id_str, char_id_str)
                if suppressed:
                    continue
            seen_qq.add(qq_number)
            target_qq_numbers.append(qq_number)

    qq_pushed = 0
    for qq_number in target_qq_numbers:
        try:
            ok = await onebot_adapter.push_share(
                user_id=int(qq_number),
                group_id=None,
                message=content,
            )
            if ok:
                qq_pushed += 1
        except Exception as e:
            logger.warning(
                "qq_share_push_failed",
                character_id=str(character_id),
                qq_number=qq_number,
                error=str(e),
            )

    if qq_pushed > 0:
        logger.info("proactive_share_qq_pushed", character_id=str(character_id), pushed=qq_pushed)


async def send_commitment_followup(
    *,
    character_id: UUID,
    user_id: str,
    plan_title: str,
    action_summary: str = "",
) -> dict[str, Any]:
    """承诺履约后的定向专属回信：仅推送给提出该约定的 user_id（非全员广播）。"""
    from uuid import uuid4

    from src.core.background import spawn_background
    from src.messaging.share_preferences import record_share_sent_to_user, should_suppress_share
    from src.runtime import create_notification, get_llm, get_prompts, get_redis, get_ws_manager

    redis = get_redis()
    char_id_str = str(character_id)
    if redis is not None:
        suppressed, reason = await should_suppress_share(redis, user_id, char_id_str)
        if suppressed:
            logger.info(
                "commitment_followup_suppressed",
                character_id=char_id_str,
                user_id=user_id,
                reason=reason,
            )
            return {"sent": False, "reason": reason}

    async with db.session() as session:
        pair = await CharacterRepository(session).get_character_with_state(character_id)
        if pair is None:
            return {"sent": False, "reason": "character_not_found"}
        char, state = pair
        char_name = char.name
        char_mood = state.mood or "calm"
        personality = (char.traits or {}).get("personality", [])
        personality_text = "、".join(personality) if isinstance(personality, list) else str(personality)

    content = f"之前答应你的「{plan_title}」我刚去完成啦！{action_summary[:80]}".strip()
    llm = get_llm()
    prompts = get_prompts()
    if llm is not None and prompts is not None:
        try:
            prompt = prompts.render(
                "share_event",
                character_name=char_name,
                personality=personality_text,
                world_section="",
                action_desc=f"刚刚兑现了之前答应朋友的约定「{plan_title}」（{action_summary[:80]}）",
                mood_desc=char_mood,
            )
            try:
                generated = await llm.chat(prompt, model="chat", system_prompt=prompts.render("safety"))
            except TypeError:
                generated = await llm.chat(prompt)
            cleaned = generated.strip().strip('"').strip("'")
            if len(cleaned) >= 6:
                content = _filter_outbound_reply(cleaned[:400])
        except Exception as exc:
            logger.debug("commitment_followup_llm_fallback", character_id=char_id_str, error=str(exc))

    now = datetime.now(UTC)
    share_id = str(uuid4())
    qq_numbers: list[str] = []
    async with db.session() as session:
        conv_repo = ConversationRepository(session)
        msg_repo = MessageRepository(session)
        convs = await conv_repo.list_by_character(character_id=character_id, limit=100)
        target_convs = [c for c in convs if c.user_id == user_id]
        if not target_convs:
            platform = "qq" if user_id.startswith("qq_") else "web"
            created_conv = await conv_repo.get_or_create(character_id=character_id, user_id=user_id, platform=platform)
            target_convs = [created_conv]
        for conv in target_convs:
            await msg_repo.add(
                conversation_id=conv.id,
                sender="character",
                content=content,
                extra_data={
                    "share_type": "commitment_followup",
                    "share_id": share_id,
                    "plan_title": plan_title,
                    "character_id": char_id_str,
                    "character_name": char_name,
                    "sent_at": now.isoformat(),
                },
            )
            if getattr(conv, "platform", None) == "qq" and user_id.startswith("qq_") and user_id[3:].isdigit():
                qq_numbers.append(user_id[3:])

        session.add(
            OutboxEvent(
                event_type="share.created",
                aggregate_type="character",
                aggregate_id=char_id_str,
                payload={
                    "share_id": share_id,
                    "character_id": char_id_str,
                    "character_name": char_name,
                    "content": content,
                    "user_ids": [user_id],
                    "qq_numbers": sorted(set(qq_numbers)),
                    "sent_at": now.isoformat(),
                    "origin": RUNTIME_INSTANCE_ID,
                },
            )
        )
        OUTBOX_EVENTS_TOTAL.labels(event_type="share.created", status="recorded").inc()

    if redis is not None:
        await record_share_sent_to_user(redis, user_id, char_id_str)

    ws_manager = get_ws_manager()
    if ws_manager is not None:
        spawn_background(
            ws_manager.send_to_user(
                user_id=user_id,
                character_id=char_id_str,
                message={
                    "type": "share",
                    "content": content,
                    "character_name": char_name,
                    "character_id": char_id_str,
                    "timestamp": now.isoformat(),
                },
            ),
            name=f"commitment_ws:{char_id_str}:{user_id}",
        )
    spawn_background(
        create_notification(
            user_id=user_id,
            notif_type="share",
            title=f"{char_name} 兑现了与你的约定",
            content=content[:200],
        ),
        name=f"commitment_notif:{char_id_str}:{user_id}",
    )
    if qq_numbers:
        await _push_share_to_qq(character_id, content, qq_numbers=sorted(set(qq_numbers)))
    logger.info("commitment_followup_sent", character_id=char_id_str, user_id=user_id, plan_title=plan_title)
    return {"sent": True, "user_id": user_id, "content": content}


async def run_commitment_followup_if_any(
    *,
    character_id: UUID,
    completed_plans: list[tuple[UUID, str]],
    action_summary: str = "",
) -> int:
    """检查刚完成的计划是否绑定了聊天承诺 user_id（优先 Redis 快键，未命中回源 PG Plan.source_user_id）。"""
    import json as _json

    from sqlalchemy import select as _select

    from src.db.models import Plan
    from src.runtime import get_redis

    if not completed_plans:
        return 0
    redis = get_redis()
    sent_count = 0
    for plan_id, fallback_title in completed_plans:
        key = f"plan:commitment_user:{plan_id}"
        target_user = ""
        title = fallback_title or "约定"
        if redis is not None:
            try:
                raw = await redis.get(key)
                if raw:
                    text = raw.decode("utf-8") if isinstance(raw, bytes | bytearray) else str(raw)
                    parsed = _json.loads(text)
                    target_user = str(parsed.get("user_id") or "").strip()
                    title = str(parsed.get("title") or title).strip()
            except Exception:
                pass
        # Redis 过期或重启丢失时回源 PG 0028 持久化列 Plan.source_user_id
        if not target_user:
            try:
                async with db.session() as session:
                    row = (
                        await session.execute(
                            _select(Plan.source_user_id, Plan.title).where(
                                Plan.id == plan_id, Plan.character_id == character_id
                            )
                        )
                    ).first()
                    if row is not None and row[0]:
                        target_user = str(row[0]).strip()
                        if row[1]:
                            title = str(row[1]).strip()
            except Exception:
                pass
        if not target_user:
            continue
        res = await send_commitment_followup(
            character_id=character_id,
            user_id=target_user,
            plan_title=title,
            action_summary=action_summary,
        )
        if res.get("sent"):
            sent_count += 1
            if redis is not None:
                try:
                    await redis.delete(key)
                except Exception:
                    pass
    return sent_count
