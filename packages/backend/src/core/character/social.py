"""Character Tick 社交动作 - SocialMixin

从 tick.py 机械抽取的社交/群体动力学分支（行为保持重构）：
角色间多轮对话（chat_with）、群活动集体叙事、传闻传播与主动分享。
跨角色资源锁、失锁闸口的调用点随方法迁入；锁原语本身仍在 core.locks。

专属模块级助手（chat 常量、_clip_tail、_personality_text、_parse_chat_line）
随其唯一消费者一并迁入，不在原处保留副本。
"""

import asyncio
import json
from typing import Any
from uuid import UUID

from redis.asyncio import Redis
from structlog import get_logger

from src.actions import DecisionResult
from src.config import settings
from src.core.locks import acquire_resource_locks
from src.db.models import Character
from src.db.repositories import CharacterRepository, MemoryRepository
from src.db.session import db
from src.llm import LLMClient, PromptTemplates
from src.memory import EpisodeService
from src.memory.group_activity_service import GroupActivityService, parse_group_narrative
from src.modules.relation.graph import RelationGraph
from src.runtime import get_proactive_share_handler

logger = get_logger(__name__)


# === chat_with 多轮对话常量 ===

# 轮数硬上限：无论配置多大最多 3 轮（每轮双方各一句 = 2 次 LLM 调用），
# 控制单次 chat_with 的调用次数上界
_CHAT_MAX_ROUNDS = 3
# 每轮 prompt 只携带对话记录的末尾窗口：逐轮重发全量记录会让 token 成本随轮数平方增长，
# 且对下一句真正有影响的只是最近的交流
_CHAT_TRANSCRIPT_MAX_CHARS = 800
# 整场对话写入记忆前压缩到该长度以内：记忆条目被长期检索复用，超长原文会稀释向量召回
_CHAT_MEMORY_MAX_CHARS = 300
# LLM 评估的关系增量钳制范围：防止单次对话的异常评分扭曲关系图谱
_CHAT_QUALITY_DELTA_LIMIT = 10
# LLM 评估不可用时的固定回退增量（历史行为）：陌生人破冰小幅加固，其他常规增幅
_CHAT_LEGACY_STRANGER_DELTA = 2
_CHAT_LEGACY_DEFAULT_DELTA = 5


def _clip_tail(text: str, max_chars: int) -> str:
    """只保留文本末尾 max_chars 字符（对话的最新部分比开场更影响下一句）"""
    return text[-max_chars:]


def _personality_text(c: Character) -> str:
    """性格与喜好边界转文本（激活角色卡 dislikes 与 social_boundaries，打破礼貌回音室）"""
    traits = c.traits or {}
    p = traits.get("personality", [])
    base = "、".join(p) if isinstance(p, list) else str(p)
    extras: list[str] = []
    dislikes = traits.get("dislikes")
    if isinstance(dislikes, list) and dislikes:
        extras.append("讨厌：" + "、".join(str(x).strip() for x in dislikes[:4] if str(x).strip()))
    boundaries = traits.get("social_boundaries")
    if isinstance(boundaries, list) and boundaries:
        extras.append("底线：" + "；".join(str(x).strip() for x in boundaries[:3] if str(x).strip()))
    elif isinstance(boundaries, str) and boundaries.strip():
        extras.append(f"底线：{boundaries.strip()}")
    return f"{base}（{'；'.join(extras)}）" if extras else base


def _parse_chat_line(raw: str) -> str | None:
    """解析单轮台词的严格 JSON 输出；失败返回 None（调用方判定整场对话失败）"""
    text = raw.strip()
    if text.startswith("```"):
        text = "\n".join(ln for ln in text.split("\n") if not ln.startswith("```")).strip()
    start, end = text.find("{"), text.rfind("}") + 1
    if start == -1 or end <= start:
        return None
    try:
        parsed = json.loads(text[start:end])
    except json.JSONDecodeError:
        return None
    line = parsed.get("line") if isinstance(parsed, dict) else None
    return line.strip() if isinstance(line, str) and line.strip() else None


class SocialMixin:
    """社交动作 Mixin。

    契约：不定义 __init__，依赖宿主引擎初始化的属性：
    - redis：Redis 客户端（跨角色资源锁、RelationGraph、群活动在场记账）
    - llm：LLM 客户端（对话生成与关系评估）
    - prompts：Prompt 模板管理器（chat_turn / chat_quality / group_activity）
    """

    redis: Redis
    llm: LLMClient
    prompts: PromptTemplates

    async def _handle_character_chat(
        self,
        character_id: UUID,
        decision: DecisionResult,
        context: dict[str, Any],
        *,
        lock_lost: asyncio.Event | None = None,
    ) -> str | None:
        """处理角色间对话（多智能体交互核心）

        当 LLM 选择 chat_with Action 时调用：
        1. 校验 target_character_id 在同场景
        2. 加载双方角色档案与关系
        3. 用 LLM 生成一段简短对话（双方各一句）
        4. 通过 RelationGraph 更新双向关系（+5 强度，陌生人破冰 +2）
        5. 为双方各写入一条 MemoryEpisode（source_type=interaction）
        6. 返回对话文本，供 ActionRecord.result 持久化

        Args:
            character_id: 发起方角色 ID
            decision: 决策结果（params.target_character_id 必填）
            context: 感知环境结果（用于读取 nearby_characters 验证同场景）
            lock_lost: 看门狗失锁信号，透传给 _do_chat_with 的写入闸口

        Returns:
            对话文本（含双方发言），失败返回 None
        """
        target_id_str = decision.params.get("target_character_id")
        if not target_id_str:
            logger.warning("chat_with_no_target", character_id=str(character_id))
            return None

        try:
            target_id = UUID(target_id_str)
        except (ValueError, TypeError):
            logger.warning("chat_with_invalid_target_id", character_id=str(character_id), raw=target_id_str)
            return None

        # 校验目标在 nearby_characters 中（同场景）
        nearby = context.get("nearby_characters") or []
        nearby_ids = {n["id"] for n in nearby}
        if target_id_str not in nearby_ids:
            logger.warning(
                "chat_with_target_not_nearby",
                character_id=str(character_id),
                target_id=target_id_str,
            )
            return None

        # 加载双方档案
        character = context["character"]

        # 跨角色资源锁：防止 A→B 和 B→A 同时执行导致关系更新竞争

        # 跨角色锁的失锁独立于 Tick 锁：两者保护的写入集合不同，
        # 混用同一个事件会让「资源锁丢失」连带掐掉本角色自己的记忆写入
        resource_lost = asyncio.Event()
        async with acquire_resource_locks(self.redis, character_id, target_id, lock_lost=resource_lost) as acquired:
            if not acquired:
                logger.info(
                    "chat_with_lock_busy",
                    character_id=str(character_id),
                    target_id=target_id_str,
                )
                return None
            return await self._do_chat_with(
                character_id,
                target_id,
                target_id_str,
                character,
                decision,
                context,
                lock_lost=lock_lost,
                resource_lost=resource_lost,
            )

    async def _do_chat_with(
        self,
        character_id: UUID,
        target_id: UUID,
        target_id_str: str,
        character: Any,
        decision: DecisionResult,
        context: dict[str, Any],
        *,
        lock_lost: asyncio.Event | None = None,
        resource_lost: asyncio.Event | None = None,
    ) -> str | None:
        """chat_with 实际执行逻辑（在跨角色锁保护下运行）

        多轮对话：每轮发起方先说一句、对方回一句（逐轮小 LLM 调用，
        各自看到不断增长的对话记录）；结束后由 LLM 评估本次交流对
        双方关系的增量，评估不可用时回退固定值。

        失锁闸口：多轮对话的 LLM 往返可能横跨锁 TTL，锁易主后
        关系与记忆写入一律跳过——实现与 _execute_action docstring 的
        「失锁后无任何 PG 写入」承诺保持一致。

        Args:
            lock_lost: 角色 Tick 锁的失锁信号
            resource_lost: 跨角色资源锁的失锁信号，任一锁丢失即中止关系与记忆持久化。
        """
        lost = lock_lost if lock_lost is not None else asyncio.Event()
        resource_locks_lost = resource_lost if resource_lost is not None else asyncio.Event()
        # 合并为单次短会话读取目标角色、关系快照与共同经历（3 次连接池借还 -> 1 次；子查询失败单独回滚防事务中止）
        rel_snapshot = None
        shared_memories: list[str] = []
        async with db.session() as session:
            char_repo = CharacterRepository(session)
            target_data = await char_repo.get_character_with_state(target_id)
            if target_data is not None:
                try:
                    graph = RelationGraph(session, self.redis)
                    rel_snapshot = await graph.get_relation(character_id, target_id)
                except Exception as e:
                    if hasattr(session, "rollback"):
                        await session.rollback()
                    logger.debug("chat_relation_query_failed_continue", error=str(e))
                try:
                    mem_repo = MemoryRepository(session)
                    rows = await mem_repo.search_shared_with(character_id, target_id, limit=3)
                    shared_memories = [r.content[:60] for r in rows if r.content]
                except Exception as e:
                    if hasattr(session, "rollback"):
                        await session.rollback()
                    logger.debug("chat_shared_memory_query_failed_continue", error=str(e))
        if target_data is None:
            logger.warning("chat_with_target_not_found", target_id=target_id_str)
            return None
        target_char, target_state = target_data
        target_mood: str | None = getattr(target_state, "mood", None)

        relationship_desc = "陌生人"
        # 缺省 20 与 RelationGraph.ensure_relation 首次建交写入的默认强度一致
        rel_strength = 20
        if rel_snapshot:
            relationship_desc = rel_snapshot.relationship_type
            rel_strength = rel_snapshot.strength

        state = context["state"]
        world = context["world"]
        shared_memory_block = (
            "你们之间的共同经历：\n" + "\n".join(f"- {m}" for m in shared_memories) if shared_memories else ""
        )

        # 社交会话实体（交互-02 方案）：跨 Tick 延续 + 三层终止防无休止。
        # 会话状态持久化 Redis，轮数硬上限/LLM 软结束/超时死亡任一触发即终止。
        from src.memory.social_conversation import SocialConversationService

        conv_service = SocialConversationService()
        conv = await conv_service.create_or_get(
            str(character_id), str(target_id), str(state.get("location", "某处")), topic=decision.reason
        )
        # 超时检测：会话超过 N 个世界 Tick 无回应即死亡（防悬挂会话）
        if await conv_service.check_timeout(conv):
            # 超时死亡：本轮仍可开始一场新对话（会话已 ended，create_or_get 会新建）
            conv = await conv_service.create_or_get(
                str(character_id), str(target_id), str(state.get("location", "某处")), topic=decision.reason
            )

        # 轮数上限 = 会话硬上限 - 已累计轮数（跨 Tick 延续后剩余配额递减，防无休止）
        rounds = min(settings.chat_with_max_rounds, _CHAT_MAX_ROUNDS)
        remaining_turns = max(1, conv_service.max_turns - conv.turn_count)
        rounds = min(rounds, remaining_turns)
        prior_transcript = list(conv.transcript)
        transcript_lines: list[str] = []
        last_speaker_id = str(character_id)
        conversation_ended = False
        # 对话前一次性读取对方 Redis 实时热态，避免在多轮循环内重复 hgetall
        target_speaker_state = state
        try:
            redis_state = await self.redis.hgetall(f"char:{target_id_str}:state")
            if redis_state:
                from src.core.state_codec import decode_state_value

                target_speaker_state = {str(k): decode_state_value(str(k), v) for k, v in redis_state.items()}
                if target_speaker_state.get("mood"):
                    target_mood = str(target_speaker_state["mood"])
        except Exception as e:
            logger.debug("chat_target_state_load_failed_continue", error=str(e))

        try:
            for round_index in range(rounds):
                for speaker, listener in ((character, target_char), (target_char, character)):
                    # 交互第二步：B 的回复用 B 自己的实时状态生成（而非 A 的上下文）
                    speaker_state = target_speaker_state if speaker is target_char else state
                    line = await self._generate_chat_turn(
                        speaker=speaker,
                        listener=listener,
                        relationship_desc=relationship_desc,
                        rel_strength=rel_strength,
                        topic_hint=decision.reason,
                        state=speaker_state,
                        world=world,
                        transcript="\n".join(prior_transcript + transcript_lines),
                        shared_memory_block=shared_memory_block,
                    )
                    if line is None:
                        logger.error(
                            "chat_dialogue_generation_failed",
                            character_id=str(character_id),
                            target_id=target_id_str,
                            error="turn_parse_failed",
                        )
                        return None
                    transcript_lines.append(f"{speaker.name}: {line}")
                    last_speaker_id = str(character_id if speaker is character else target_id)
                    logger.info(
                        "chat_with_turn_completed",
                        character_id=str(character_id),
                        target_id=target_id_str,
                        round=round_index + 1,
                        speaker=speaker.name,
                        listener=listener.name,
                    )
                    # 三层终止机制（防无休止对话）：
                    # 1. 软结束：任一方 LLM 输出结束意图即终止
                    if await conv_service.soft_end_if_intended(conv, line):
                        conversation_ended = True
                        break
                if conversation_ended:
                    break
            # 推进会话轮数、记录真实最后发言方并持久化本轮新增台词
            if not conversation_ended:
                _conv, _ended = await conv_service.advance_turn(
                    conv,
                    speaker=last_speaker_id,
                    line="\n".join(transcript_lines),
                )
                if _ended:
                    conversation_ended = True
        except Exception as e:
            logger.error(
                "chat_dialogue_generation_failed",
                character_id=str(character_id),
                target_id=target_id_str,
                error=str(e),
                exc_info=True,
            )
            return None

        dialogue = "\n".join(transcript_lines)

        # 关系增量：优先 LLM 按对话质量做非对称评估，不可用时回退固定值
        legacy_delta = _CHAT_LEGACY_STRANGER_DELTA if relationship_desc == "stranger" else _CHAT_LEGACY_DEFAULT_DELTA
        delta_ab = legacy_delta
        delta_ba = legacy_delta
        note_ab: str | None = None
        note_ba: str | None = None
        quality_assessed = False
        if settings.chat_quality_enabled:
            assessed = await self._assess_chat_quality(
                char_a_name=character.name,
                char_b_name=target_char.name,
                relationship_type=relationship_desc,
                strength=rel_strength,
                transcript=dialogue,
            )
            if assessed is not None:
                delta_ab, delta_ba, note_ab, note_ba = assessed
                quality_assessed = True
            else:
                logger.warning(
                    "chat_quality_fallback_legacy_delta",
                    character_id=str(character_id),
                    target_id=target_id_str,
                    strength_delta=legacy_delta,
                )

        # 将本轮关系增量记入 context，供后续连续情绪动力学使用
        context["last_relation_delta"] = delta_ab

        # 持久化前校验锁仍有效，避免多轮 LLM 期间失锁导致跨实例重复写入
        if lost.is_set() or resource_locks_lost.is_set():
            logger.warning(
                "chat_with_writes_skipped_lock_lost",
                character_id=str(character_id),
                target_id=target_id_str,
                tick_lock_lost=lost.is_set(),
                resource_lock_lost=resource_locks_lost.is_set(),
            )
            return dialogue

        # 更新双向关系（PG 事务提交后再刷新 Redis 缓存，防止回滚幽灵缓存；对称无笔记时保持精简调用兼容既有测试替身）
        deferred_rel_graph: Any = None
        try:
            async with db.session() as rel_session:
                try:
                    graph = RelationGraph(rel_session, self.redis, defer_cache=True)
                except TypeError:
                    graph = RelationGraph(rel_session, self.redis)
                if delta_ab == delta_ba and note_ab is None and note_ba is None:
                    await graph.update_on_interaction(
                        char_a=character_id,
                        char_b=target_id,
                        strength_delta=delta_ab,
                    )
                else:
                    try:
                        await graph.update_on_interaction(
                            char_a=character_id,
                            char_b=target_id,
                            strength_delta=delta_ab,
                            delta_ab=delta_ab,
                            delta_ba=delta_ba,
                            notes_ab=note_ab,
                            notes_ba=note_ba,
                        )
                    except TypeError:
                        await graph.update_on_interaction(
                            char_a=character_id,
                            char_b=target_id,
                            strength_delta=delta_ab,
                        )
                if hasattr(graph, "flush_cache") and getattr(graph, "defer_cache", False):
                    deferred_rel_graph = graph
                # 将非对称关系印象同步沉淀至 PG 双时态语义事实账本（新印象自动取代旧印象）
                if note_ab or note_ba:
                    try:
                        from src.memory.fact_ledger_service import CharacterFactService

                        fact_svc = CharacterFactService(rel_session)
                        if note_ab:
                            await fact_svc.upsert_fact(
                                character_id,
                                subject=target_char.name,
                                predicate="关系印象",
                                content=note_ab,
                                source_character_id=target_id,
                            )
                        if note_ba:
                            await fact_svc.upsert_fact(
                                target_id,
                                subject=character.name,
                                predicate="关系印象",
                                content=note_ba,
                                source_character_id=character_id,
                            )
                    except Exception as fact_exc:
                        logger.debug("chat_fact_upsert_skipped", error=str(fact_exc))
            if deferred_rel_graph is not None:
                await deferred_rel_graph.flush_cache()
        except Exception as e:
            logger.warning(
                "chat_relation_update_failed_continue",
                character_id=str(character_id),
                target_id=target_id_str,
                error=str(e),
            )

        # 为双方各写入一条记忆（source_type=conversation）
        # 让两人都记得这次多轮交流，未来检索时可回忆起。
        # 统一经 EpisodeService 落库——近邻去重、LLM 重要性评分与
        # embedding worker 管线对对话记忆与 Action 记忆一致生效，
        # 不再绕过服务层直插 ORM（此前无去重、无评分、importance 硬编码）
        try:
            loc = state.get("location", "某处")
            initiator_mem = f"在{loc}和{target_char.name}聊天。{dialogue[:_CHAT_MEMORY_MAX_CHARS]}"
            target_mem = f"在{loc}和{character.name}聊天。{dialogue[:_CHAT_MEMORY_MAX_CHARS]}"
            init_imp = 6
            tgt_imp = 6
            if settings.memory_llm_scoring_enabled:
                scorer = EpisodeService(self.llm, MemoryRepository(None), prompts=self.prompts)  # type: ignore[arg-type]
                init_imp = await scorer.score_importance_with_llm(
                    character_name=character.name,
                    content=initiator_mem,
                    action_id="chat_with",
                    reason=decision.reason,
                    mood=state.get("mood"),
                    location=state.get("location"),
                    fallback_importance=6,
                )
                tgt_imp = await scorer.score_importance_with_llm(
                    character_name=target_char.name,
                    content=target_mem,
                    action_id="chat_with",
                    reason=decision.reason,
                    mood=target_mood or state.get("mood"),
                    location=state.get("location"),
                    fallback_importance=6,
                )

            async with db.session() as session:
                episode_service = EpisodeService(self.llm, MemoryRepository(session), prompts=self.prompts)

                # 发起方记忆：第一人称视角
                await episode_service.create_episode(
                    character_id=character_id,
                    content=initiator_mem,
                    location=state.get("location"),
                    importance=init_imp,
                    character_name=character.name,
                    reason=decision.reason,
                    mood=state.get("mood"),
                    related_characters=[target_id],
                    source_type="conversation",
                    skip_llm_scoring=True,
                )

                # 对方记忆：第一人称视角（target 视角，使用对方真实情绪而非发起方情绪）
                await episode_service.create_episode(
                    character_id=target_id,
                    content=target_mem,
                    location=state.get("location"),
                    importance=tgt_imp,
                    character_name=target_char.name,
                    reason=decision.reason,
                    mood=target_mood or state.get("mood"),
                    related_characters=[character_id],
                    source_type="conversation",
                    skip_llm_scoring=True,
                )
                await session.commit()
        except Exception as e:
            logger.warning(
                "chat_memory_persist_failed_continue",
                character_id=str(character_id),
                target_id=target_id_str,
                error=str(e),
            )

        logger.info(
            "character_chat_completed",
            character_id=str(character_id),
            target_id=target_id_str,
            character_name=character.name,
            target_name=target_char.name,
            relationship=relationship_desc,
            strength_delta=delta_ab,
            delta_ab=delta_ab,
            delta_ba=delta_ba,
            quality_assessed=quality_assessed,
            rounds=len(transcript_lines),
            dialogue_length=len(dialogue),
        )

        return dialogue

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
        shared_memory_block: str = "",
    ) -> str | None:
        """生成多轮对话中的单句台词；解析失败返回 None，渲染/LLM 异常向上抛"""
        if transcript:
            # 只喂末尾窗口：每轮都重发全量记录会让 token 成本随轮数平方增长
            transcript_block = (
                f"目前为止的对话记录（仅保留最近部分）：\n{_clip_tail(transcript, _CHAT_TRANSCRIPT_MAX_CHARS)}"
            )
        else:
            transcript_block = "这是对话的开场，请由你先开口。"

        # 不暴露工程概念，用自然语言描述场景
        prompt = self.prompts.render(
            "chat_turn",
            location=state.get("location", "某处"),
            world_time=world.get("world_time", "未知"),
            mood=state.get("mood", "calm"),
            speaker_name=speaker.name,
            speaker_personality=_personality_text(speaker),
            listener_name=listener.name,
            relationship=relationship_desc,
            strength=int(rel_strength),
            topic_hint=topic_hint,
            transcript_block=transcript_block,
            shared_memory_block=shared_memory_block,
        )
        raw = await self.llm.chat(prompt, model="chat", system_prompt=self.prompts.render("safety"))
        return _parse_chat_line(raw)

    async def _assess_chat_delta(
        self,
        *,
        char_a_name: str,
        char_b_name: str,
        relationship_type: str,
        strength: int,
        transcript: str,
    ) -> int | None:
        """向后兼容包装：返回 A→B 方向关系增量。"""
        assessed = await self._assess_chat_quality(
            char_a_name=char_a_name,
            char_b_name=char_b_name,
            relationship_type=relationship_type,
            strength=strength,
            transcript=transcript,
        )
        return assessed[0] if assessed is not None else None

    async def _assess_chat_quality(
        self,
        *,
        char_a_name: str,
        char_b_name: str,
        relationship_type: str,
        strength: int,
        transcript: str,
    ) -> tuple[int, int, str | None, str | None] | None:
        """LLM 结构化非对称评估：返回 (delta_ab, delta_ba, note_ab, note_ba)；失败返回 None。"""
        schema = {
            "type": "object",
            "properties": {
                "delta": {"type": "integer"},
                "delta_a": {"type": "integer"},
                "delta_b": {"type": "integer"},
                "note_a": {"type": "string"},
                "note_b": {"type": "string"},
                "reason": {"type": "string"},
            },
            "required": ["delta"],
        }
        try:
            prompt = self.prompts.render(
                "chat_quality",
                char_a_name=char_a_name,
                char_b_name=char_b_name,
                relationship_type=relationship_type,
                strength=int(strength),
                transcript=_clip_tail(transcript, _CHAT_TRANSCRIPT_MAX_CHARS),
            )
            try:
                result = await self.llm.structured_output(prompt, schema, model="utility")
            except TypeError:
                result = await self.llm.structured_output(prompt, schema)

            def _clamp(val: Any) -> int:
                return max(-_CHAT_QUALITY_DELTA_LIMIT, min(_CHAT_QUALITY_DELTA_LIMIT, int(val)))

            base_delta = _clamp(result["delta"])
            delta_ab = _clamp(result["delta_a"]) if result.get("delta_a") is not None else base_delta
            delta_ba = _clamp(result["delta_b"]) if result.get("delta_b") is not None else base_delta
            raw_na = result.get("note_a")
            raw_nb = result.get("note_b")
            note_ab = raw_na.strip()[:200] if isinstance(raw_na, str) and raw_na.strip() else None
            note_ba = raw_nb.strip()[:200] if isinstance(raw_nb, str) and raw_nb.strip() else None
            return delta_ab, delta_ba, note_ab, note_ba
        except Exception as e:
            logger.warning("chat_quality_assessment_failed", error=str(e))
            return None

    async def _propagate_gossip(self, character_id: UUID, session_factory: Any | None = None) -> None:
        """群体动力学·传闻传播 - 好友的显著经历以第二手记忆扩散

        独立 db session：传闻写入与主 Tick 事务解耦，失败仅告警。
        内容取自源记忆原文模板拼接（非 LLM 编造），importance 减半递减；
        每好友每窗口最多一条，经既有检索管线回流后续决策。
        """
        from src.memory.gossip_service import GossipService

        factory = session_factory or db.session
        async with factory() as session:
            mem_repo = MemoryRepository(session)
            episode_service = EpisodeService(self.llm, mem_repo, prompts=self.prompts)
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
        """群体动力学·群活动 - 同场景 >=3 人临时小聚

        单次 LLM 调用生成集体叙事（与 chat_with 同哲学：一次往返保证连贯），
        为每个参与者写共同经历记忆（related_characters 互指）并两两关系 +2。
        失败或 Tick 失锁返回 None，调用方降级为 wait 或中止写库。

        Returns:
            集体叙事文本；失败或失锁 None
        """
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
            narrative = parse_group_narrative(response)
        except Exception as e:
            logger.warning("group_activity_llm_failed", character_id=str(character_id), error=str(e))
        if not narrative:
            # LLM 不可用/解析失败时退化为模板叙事——聚会照常发生，只是没有文采
            narrative = f"{names_text}在{location}不期而遇，闲聊近况后各自散去。"

        # LLM 往返期间若 Tick 锁已过期易主，跳过全部参与者记忆与关系写入
        if lost.is_set():
            logger.warning("group_activity_aborted_lock_lost", character_id=str(character_id))
            return None

        factory = session_factory or db.session
        async with factory() as session:
            episode_service = EpisodeService(self.llm, MemoryRepository(session), prompts=self.prompts)
            service = GroupActivityService(session, episode_service)
            await service.persist(
                initiator_id=character_id,
                participants=participants,
                location=location,
                narrative=narrative,
                redis=self.redis,
                defer_redis=True,
            )
        # PG 事务提交后再刷新 Redis 关系缓存，杜绝回滚幽灵缓存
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

                async with db.session() as session:
                    target_data = await CharacterRepository(session).get_character_with_state(target_id)
                    if target_data is None:
                        continue
                    target_char, _ = target_data
                    rel = await RelationGraph(session, self.redis).get_relation(character_id, target_id)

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

                # 将异步回应沉淀到双方记忆，保证对话连续可追溯
                try:
                    async with db.session() as mem_session:
                        episode_service = EpisodeService(self.llm, MemoryRepository(mem_session), prompts=self.prompts)
                        await episode_service.create_episode(
                            character_id=character_id,
                            content=f"在{conv.scene}回应了{target_char.name}：{line[:_CHAT_MEMORY_MAX_CHARS]}",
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
                                content=f"在{conv.scene}收到{character.name}的回应：{line[:_CHAT_MEMORY_MAX_CHARS]}",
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
        """主动分享 - 委托装配层注册的分享处理器

        core 层不直接依赖 messaging：main.py lifespan 将
        messaging.proactive_sharing.run_tick_proactive_share 注册到 runtime，
        本方法仅经回调触发；分享失败不影响 Tick 主流程（调用方统一捕获）。
        """
        handler = get_proactive_share_handler()
        if handler is None:
            logger.debug("proactive_share_handler_not_registered", character_id=str(character_id))
            return
        await handler(character_id)
