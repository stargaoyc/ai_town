"""Character Tick 群体动力学与异步社交响应 Mixin（自 social.py 拆分）。

承载传闻传播（_propagate_gossip）、群活动（_handle_group_activity）、
待回复会话响应（_handle_pending_conversations）与主动分享钩子（_maybe_proactive_share）。
外部仓储/服务均经 `src.core.character.social` 动态解析，100% 兼容既有单测 monkeypatch 目标。
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from uuid import UUID

from redis.asyncio import Redis
from structlog import get_logger

from src.actions import DecisionResult
from src.config import settings
from src.llm import LLMClient, PromptTemplates

logger = get_logger(__name__)


class SocialGroupMixin:
    """群体动力学与异步社交响应 Mixin（由 SocialMixin 继承并统一挂载至 CharacterTickEngine）。"""

    redis: Redis
    llm: LLMClient
    prompts: PromptTemplates

    if TYPE_CHECKING:

        async def _generate_chat_turn(
            self,
            *,
            speaker: Any,
            listener: Any,
            relationship_desc: str,
            rel_strength: int,
            topic_hint: str,
            state: dict[str, Any],
            world: dict[str, Any],
            transcript: str,
            shared_memory_block: str,
        ) -> str | None: ...

    async def _propagate_gossip(self, character_id: UUID, session_factory: Any | None = None) -> None:
        """群体动力学·传闻传播 - 好友的显著经历以第二手记忆扩散。"""
        import src.core.character.social as social_mod
        from src.memory.gossip_service import GossipService

        factory = session_factory or social_mod.db.session
        async with factory() as session:
            mem_repo = social_mod.MemoryRepository(session)
            episode_service = social_mod.EpisodeService(self.llm, mem_repo, prompts=self.prompts)
            gossip = GossipService(session, episode_service)
            await gossip.propagate_from_friends(character_id)

    async def _handle_group_activity(
        self,
        character_id: UUID,
        decision: DecisionResult,
        context: dict[str, Any],
        session_factory: Any | None = None,
        *,
        lock_lost: asyncio.Event | None = None,
    ) -> str | None:
        """群体动力学·群活动 - 同场景 >=3 人临时小聚（PG 提交后再刷新 Redis 关系缓存）。"""
        import src.core.character.social as social_mod

        del decision
        lost = lock_lost if lock_lost is not None else asyncio.Event()
        if lost.is_set():
            logger.warning("group_activity_aborted_lock_lost", character_id=str(character_id))
            return None
        nearby = context.get("nearby_characters") or []
        if len(nearby) < 2:
            return None
        character = context["character"]
        location = str(context["state"].get("location") or "未知")
        participants = [{"id": str(character_id), "name": character.name}] + [
            {"id": n["id"], "name": n["name"]} for n in nearby[: settings.group_activity_participant_max - 1]
        ]
        names_text = "、".join(p["name"] for p in participants)

        narrative: str | None = None
        try:
            prompt = self.prompts.render("group_activity", scene=location, participants_text=names_text)
            response = await self.llm.chat(prompt, model="chat")
            narrative = social_mod.parse_group_narrative(response)
        except Exception as e:
            logger.warning("group_activity_llm_failed", character_id=str(character_id), error=str(e))
        if not narrative:
            narrative = f"{names_text}在{location}不期而遇，闲聊近况后各自散去。"

        if lost.is_set():
            logger.warning("group_activity_aborted_lock_lost", character_id=str(character_id))
            return None

        factory = session_factory or social_mod.db.session
        async with factory() as session:
            episode_service = social_mod.EpisodeService(
                self.llm, social_mod.MemoryRepository(session), prompts=self.prompts
            )
            service = social_mod.GroupActivityService(session, episode_service)
            await service.persist(
                initiator_id=character_id,
                participants=participants,
                location=location,
                narrative=narrative,
                redis=self.redis,
                defer_redis=True,
            )
        await service.flush_pending_redis(self.redis)

        logger.info(
            "group_activity_completed",
            character_id=str(character_id),
            participants=len(participants),
            location=location,
        )
        return f"{names_text}在{location}聚会：{narrative}"

    async def _handle_pending_conversations(
        self,
        character_id: UUID,
        context: dict[str, Any],
        *,
        lock_lost: asyncio.Event | None = None,
    ) -> int:
        """处理其他角色发起且等待本角色回应的活跃会话，返回已回应会话数。"""
        import src.core.character.social as social_mod

        lost = lock_lost if lock_lost is not None else asyncio.Event()
        replied = 0
        try:
            from src.memory.social_conversation import SocialConversationService

            svc = SocialConversationService()
            pending = await svc.pending_for(str(character_id))
            if not pending:
                return 0
            character = context["character"]
            world = context["world"]
            state = context["state"]

            for conv in pending:
                if lost.is_set():
                    logger.warning("pending_conversation_aborted_lock_lost", character_id=str(character_id))
                    break
                target_id_str = conv.char_b if conv.char_a == str(character_id) else conv.char_a
                try:
                    target_id = UUID(target_id_str)
                except (ValueError, TypeError):
                    continue

                async with social_mod.db.session() as session:
                    target_data = await social_mod.CharacterRepository(session).get_character_with_state(target_id)
                    if target_data is None:
                        continue
                    target_char, _ = target_data
                    rel = await social_mod.RelationGraph(session, self.redis).get_relation(character_id, target_id)

                relationship_desc = rel.relationship_type if rel else "stranger"
                rel_strength = rel.strength if rel else 20
                existing_transcript = "\n".join(conv.transcript)

                line = await self._generate_chat_turn(
                    speaker=character,
                    listener=target_char,
                    relationship_desc=relationship_desc,
                    rel_strength=rel_strength,
                    topic_hint=conv.topic,
                    state=state,
                    world=world,
                    transcript=existing_transcript,
                    shared_memory_block="",
                )
                if line is None:
                    continue
                if lost.is_set():
                    logger.warning("pending_conversation_aborted_lock_lost", character_id=str(character_id))
                    break

                formatted_line = f"{character.name}: {line}"
                soft_ended = await svc.soft_end_if_intended(conv, line)
                ended = soft_ended
                if soft_ended:
                    conv.transcript.append(formatted_line)
                    conv.last_speaker = str(character_id)
                    await svc._save(conv)
                else:
                    _conv, ended = await svc.advance_turn(conv, speaker=str(character_id), line=formatted_line)

                try:
                    max_chars = social_mod._CHAT_MEMORY_MAX_CHARS
                    async with social_mod.db.session() as mem_session:
                        episode_service = social_mod.EpisodeService(
                            self.llm, social_mod.MemoryRepository(mem_session), prompts=self.prompts
                        )
                        await episode_service.create_episode(
                            character_id=character_id,
                            content=f"在{conv.scene}回应了{target_char.name}：{line[:max_chars]}",
                            location=conv.scene,
                            importance=5,
                            character_name=character.name,
                            reason=conv.topic,
                            mood=state.get("mood"),
                            related_characters=[target_id],
                            source_type="conversation",
                            skip_llm_scoring=True,
                        )
                        if target_id != character_id:
                            await episode_service.create_episode(
                                character_id=target_id,
                                content=f"在{conv.scene}收到{character.name}的回应：{line[:max_chars]}",
                                location=conv.scene,
                                importance=5,
                                character_name=target_char.name,
                                reason=conv.topic,
                                mood=None,
                                related_characters=[character_id],
                                source_type="conversation",
                                skip_llm_scoring=True,
                            )
                except Exception as mem_exc:
                    logger.warning("pending_conversation_memory_failed", error=str(mem_exc))

                if not ended and self.redis is not None:
                    from src.core.wakeup import trigger_immediate_wakeup

                    await trigger_immediate_wakeup(self.redis, target_id)

                replied += 1
                logger.info(
                    "pending_conversation_replied",
                    character_id=str(character_id),
                    target_id=target_id_str,
                    conv_id=conv.id,
                    turn_count=conv.turn_count,
                )
        except Exception as e:
            logger.warning("pending_conversation_handle_failed", character_id=str(character_id), error=str(e))
        return replied

    async def _maybe_proactive_share(
        self, character_id: UUID, decision: DecisionResult, context: dict[str, Any]
    ) -> None:
        """主动分享 - 委托装配层注册的分享处理器。"""
        import src.core.character.social as social_mod

        del decision, context
        handler = social_mod.get_proactive_share_handler()
        if handler is None:
            logger.debug("proactive_share_handler_not_registered", character_id=str(character_id))
            return
        await handler(character_id)
