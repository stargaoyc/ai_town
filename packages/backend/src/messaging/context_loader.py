"""对话上下文装配与会话摘要压缩 Mixin。

职责：
1. `_build_context`: 批量读取 Redis 角色实时状态与世界状态，装配人设、用户记忆、认知与近期经历；
2. `_load_cognition_texts`: 按 `chat_inject_cognition` 开关加载 top-3 反思与最新日报；
3. `_load_recent_context`: 事务外 Embedding + 单短会话加载近期经历、传闻、世界事件与当前计划；
4. `_maybe_compress_context`: 按增量消息数阈值在事务外执行 LLM 摘要压缩。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from structlog import get_logger

from src.core.clock import world_time_from_state as _parse_world_time_from_state
from src.db.models import Character, CharacterState, Conversation, Message
from src.db.repositories import ConversationRepository, MemoryRepository, MessageRepository

if TYPE_CHECKING:
    from redis.asyncio import Redis
    from sqlalchemy.ext.asyncio import AsyncSession

    from src.llm import LLMClient, PromptTemplates

logger = get_logger(__name__)

# 上下文管理常量
DEFAULT_HISTORY_LIMIT = 20  # 默认拉取最近 20 条消息构造 history
CONTEXT_COMPRESS_THRESHOLD = 50  # 会话累计消息超过 50 条时触发压缩
COMPRESSED_HISTORY_LIMIT = 10  # 压缩后保留最近 10 条原文

# 认知注入（反思/日报）单条截断上限与占位文本
_COGNITION_ITEM_MAX_CHARS = 300
_COGNITION_EMPTY_TEXT = "暂无"


class ChatContextMixin:
    """为 MessageService 提供上下文装配与增量摘要压缩能力。"""

    session: AsyncSession
    llm: LLMClient
    prompts: PromptTemplates
    redis: Redis | None
    conversation_repo: ConversationRepository
    message_repo: MessageRepository

    async def _build_context(
        self,
        conversation: Conversation,
        character: Character,
        state: CharacterState,
        history: list[Message],
        group_context: list[dict[str, str]] | None = None,
        user_message: str | None = None,
    ) -> dict[str, Any]:
        """构造 LLM 上下文字段（供 chat.yaml 模板渲染使用）。"""
        del history
        from src.core.character.decision_builder import format_personality_with_growth

        personality_text = format_personality_with_growth(getattr(character, "traits", None), sep="、")

        # 优先使用已压缩的 context 摘要
        context_summary = ""
        if conversation.context:
            context_summary = conversation.context.get("summary", "")

        # 优先叠加 Redis 实时状态缓存 + 世界状态（单次 pipeline 替代 2 次串行 RTT）
        live_location = state.location or "未知"
        live_stamina = state.stamina
        live_mood = state.mood or "calm"
        live_valence: float | None = (
            float(state.mood_valence) if getattr(state, "mood_valence", None) is not None else None
        )
        live_arousal: float | None = (
            float(state.mood_arousal) if getattr(state, "mood_arousal", None) is not None else None
        )
        world_time = "未知"
        weather = "sunny"
        world_state_map: dict[str, Any] = {}
        cached_char: dict[Any, Any] = {}
        raw_world_state: dict[Any, Any] = {}

        if self.redis:
            try:
                if hasattr(self.redis, "pipeline"):
                    pipe = self.redis.pipeline(transaction=False)
                    pipe.hgetall(f"char:{character.id}:state")
                    pipe.hgetall("world:state")
                    cached_char, raw_world_state = await pipe.execute()
                else:
                    cached_char = await self.redis.hgetall(f"char:{character.id}:state")
                    raw_world_state = await self.redis.hgetall("world:state")
            except Exception:
                cached_char = {}
                raw_world_state = {}

        if cached_char:
            from src.core.state_codec import decode_state_value

            char_map = {
                (k.decode("utf-8") if isinstance(k, bytes | bytearray) else str(k)): v for k, v in cached_char.items()
            }
            raw_loc = char_map.get("location")
            if raw_loc is not None:
                decoded_loc = decode_state_value("location", raw_loc)
                if isinstance(decoded_loc, str) and decoded_loc.strip():
                    live_location = decoded_loc
            raw_stamina = char_map.get("stamina")
            if raw_stamina is not None:
                stamina_text = (
                    (raw_stamina.decode("utf-8") if isinstance(raw_stamina, bytes | bytearray) else str(raw_stamina))
                    .strip()
                    .strip('"')
                )
                if stamina_text:
                    try:
                        live_stamina = int(float(stamina_text))
                    except (ValueError, TypeError):
                        logger.warning("state_decode_numeric_failed", key="stamina", raw=stamina_text[:200])
            raw_mood = char_map.get("mood")
            if raw_mood is not None:
                decoded_mood = decode_state_value("mood", raw_mood)
                if isinstance(decoded_mood, str) and decoded_mood.strip():
                    live_mood = decoded_mood
            raw_val = char_map.get("mood_valence")
            if raw_val is not None:
                val_text = (
                    (raw_val.decode("utf-8") if isinstance(raw_val, bytes | bytearray) else str(raw_val))
                    .strip()
                    .strip('"')
                )
                if val_text:
                    try:
                        live_valence = float(val_text)
                    except (ValueError, TypeError):
                        logger.warning("state_decode_float_failed", key="mood_valence", raw=val_text[:200])
            raw_aro = char_map.get("mood_arousal")
            if raw_aro is not None:
                aro_text = (
                    (raw_aro.decode("utf-8") if isinstance(raw_aro, bytes | bytearray) else str(raw_aro))
                    .strip()
                    .strip('"')
                )
                if aro_text:
                    try:
                        live_arousal = float(aro_text)
                    except (ValueError, TypeError):
                        logger.warning("state_decode_float_failed", key="mood_arousal", raw=aro_text[:200])

        mood_prompt_value = live_mood
        if live_valence is not None and live_arousal is not None:
            from src.config import settings as _cfg
            from src.core.character.emotion import describe_emotion

            if _cfg.continuous_emotion_enabled:
                mood_prompt_value = f"{live_mood}（{describe_emotion(live_valence, live_arousal)}）"

        if raw_world_state:
            world_state_map = {
                (k.decode("utf-8") if isinstance(k, bytes | bytearray) else str(k)): (
                    v.decode("utf-8") if isinstance(v, bytes | bytearray) else v
                )
                for k, v in raw_world_state.items()
            }
            world_time_raw = str(world_state_map.get("world_time", ""))
            try:
                parsed = json.loads(world_time_raw)
                world_time = parsed if isinstance(parsed, str) else world_time_raw
            except (json.JSONDecodeError, TypeError):
                world_time = world_time_raw
            weather = str(world_state_map.get("weather", "sunny")).strip().strip('"') or "sunny"

        # 角色对该用户的长期认知回流对话上下文
        person_memory_text = "（初次与该用户交流）"
        try:
            from src.db.session import db
            from src.memory.person_memory_service import PersonMemoryService

            pm_service = PersonMemoryService(session_factory=db.session)
            person_memory_text = await pm_service.get_relevant_context(
                character.id, conversation.user_id, query_hint=user_message
            )
        except Exception as e:
            logger.warning("person_memory_context_load_failed", error=str(e))

        from src.config import settings

        if settings.chat_inject_cognition:
            reflections_text, diary_text = await self._load_cognition_texts(character.id)
        else:
            reflections_text, diary_text = _COGNITION_EMPTY_TEXT, _COGNITION_EMPTY_TEXT

        (
            recent_experiences_text,
            recent_gossip_text,
            world_events_text,
            current_plans_text,
        ) = await self._load_recent_context(
            character.id,
            character_name=character.name,
            location=live_location,
            mood=live_mood,
            user_message=user_message,
            world_state=world_state_map or None,
        )

        if group_context:
            group_lines = [
                f"- {item.get('sender', '群友')}：{item.get('text', '')[:100]}"
                for item in group_context
                if isinstance(item, dict)
            ]
            group_context_text = "\n".join(group_lines) if group_lines else _COGNITION_EMPTY_TEXT
        else:
            group_context_text = "（非群聊场景）"

        return {
            "name": character.name,
            "personality": personality_text,
            "backstory": character.backstory or "（无）",
            "world_time": world_time,
            "weather": weather,
            "location": live_location,
            "energy": live_stamina,
            "mood": mood_prompt_value,
            "context_summary": context_summary or "（新对话，暂无摘要）",
            "group_context": group_context_text,
            "person_memory": person_memory_text,
            "reflections": reflections_text,
            "diary": diary_text,
            "recent_experiences": recent_experiences_text,
            "recent_gossip": recent_gossip_text,
            "world_events": world_events_text,
            "current_plans": current_plans_text,
        }

    async def _load_cognition_texts(self, character_id: UUID) -> tuple[str, str]:
        """加载角色近期认知（top-3 反思 + 最新日报）供对话注入，单块失败独立降级。"""
        reflections_text = _COGNITION_EMPTY_TEXT
        diary_text = _COGNITION_EMPTY_TEXT

        try:
            from src.db.repositories import DiaryRepository, ReflectionRepository
            from src.db.session import db

            async with db.session() as session:
                try:
                    refs = await ReflectionRepository(session).get_by_character(character_id, limit=3)
                    if refs:
                        reflections_text = "\n".join(f"- {r.content[:_COGNITION_ITEM_MAX_CHARS]}" for r in refs)
                except Exception as e:
                    await session.rollback()
                    logger.warning(
                        "chat_reflections_load_failed_continue",
                        character_id=str(character_id),
                        error=str(e),
                    )

                try:
                    latest_diary = await DiaryRepository(session).get_latest(character_id, period="day")
                    if latest_diary and latest_diary.content:
                        diary_text = latest_diary.content[:_COGNITION_ITEM_MAX_CHARS]
                except Exception as e:
                    await session.rollback()
                    logger.warning(
                        "chat_diary_load_failed_continue",
                        character_id=str(character_id),
                        error=str(e),
                    )
        except Exception as e:
            logger.warning(
                "chat_cognition_session_failed_continue",
                character_id=str(character_id),
                error=str(e),
            )

        return reflections_text, diary_text

    async def _load_recent_context(
        self,
        character_id: UUID,
        *,
        character_name: str,
        location: str,
        mood: str,
        user_message: str | None,
        world_state: dict[str, Any] | None = None,
    ) -> tuple[str, str, str, str]:
        """加载角色近期经历上下文（事务外 Embedding + 单短会话多表查询，单块失败独立降级）。"""
        experiences_text = "（暂无近期经历）"
        gossip_text = _COGNITION_EMPTY_TEXT
        world_events_text = _COGNITION_EMPTY_TEXT
        plans_text = _COGNITION_EMPTY_TEXT

        from src.db.repositories import PlanRepository, WorldEventRepository
        from src.db.session import db

        query_hint = (user_message or "").strip()[:80]
        query = f"{character_name}最近在{location}的经历，{mood}，{query_hint}，相关往事与最近发生的事"
        query_vec: list[float] | None = None
        try:
            query_vec = await self.llm.embed(query)
        except Exception as e:
            logger.warning(
                "chat_recent_memory_semantic_failed_continue",
                character_id=str(character_id),
                error=str(e),
            )

        world: dict[str, Any] = world_state if world_state is not None else await self._read_world_state()

        from src.config import settings
        from src.memory.retrieval_service import get_cached_retrieval_results, set_cached_retrieval_results
        from src.observability.metrics import MEMORY_RETRIEVE_CACHE_TOTAL

        cached_memories: list[dict[str, Any]] | None = None
        cache_enabled = query_vec is not None and int(settings.memory_retrieval_cache_ttl_seconds) > 0
        if cache_enabled and query_vec is not None:
            cached_memories = await get_cached_retrieval_results(
                self.redis, character_id, query_vec, 12, query_text=query
            )
            if cached_memories is None:
                MEMORY_RETRIEVE_CACHE_TOTAL.labels(outcome="miss").inc()
        fetched_memories: list[dict[str, Any]] = []

        try:
            async with db.session() as session:
                try:
                    mem_repo = MemoryRepository(session)
                    memories: list[Any] = []
                    if cached_memories is not None:
                        memories = cached_memories
                    elif query_vec is not None:
                        try:
                            memories = await mem_repo.search_hybrid(
                                character_id=character_id,
                                query_vec=query_vec,
                                top_k=12,
                                query_text=query,
                            )
                            fetched_memories = memories
                        except Exception as e:
                            await session.rollback()
                            logger.warning(
                                "chat_recent_memory_semantic_failed_continue",
                                character_id=str(character_id),
                                error=str(e),
                            )
                    if not memories:
                        episodes = await mem_repo.recent(character_id, limit=12)
                        memories = [
                            {
                                "content": e.content,
                                "importance": e.importance,
                                "timestamp": e.timestamp,
                            }
                            for e in episodes
                        ]

                    if memories:
                        from src.core.clock import format_memory_time_tag

                        lines = []
                        for mem in memories[:12]:
                            content = str(mem.get("content", "")).strip()
                            if not content or content.startswith("[工具调用]"):
                                continue
                            ts_tag = format_memory_time_tag(mem.get("timestamp"), include_time=True)
                            entry_text = f"{ts_tag}{content}"[:_COGNITION_ITEM_MAX_CHARS]
                            lines.append(f"- {entry_text}")
                        if lines:
                            experiences_text = "\n".join(lines)
                except Exception as e:
                    await session.rollback()
                    logger.warning(
                        "chat_recent_context_load_failed_continue",
                        character_id=str(character_id),
                        error=str(e),
                    )

                try:
                    gossips = await MemoryRepository(session).fetch_recent_gossip(character_id, hours=24, limit=2)
                    if gossips:
                        gossip_text = "\n".join(f"- <hearsay>{g}</hearsay>" for g in gossips)
                except Exception as e:
                    await session.rollback()
                    logger.warning(
                        "chat_gossip_load_failed_continue",
                        character_id=str(character_id),
                        error=str(e),
                    )

                try:
                    raw_tick_str = str(world.get("tick_id", "0") or "0").strip().strip('"')
                    try:
                        current_tick = int(raw_tick_str) if raw_tick_str else 0
                    except ValueError:
                        current_tick = 0
                    world_lines: list[str] = []
                    if current_tick > 0:
                        notable = await WorldEventRepository(session).get_recent_notable(current_tick)
                        if notable:
                            world_lines.extend(f"- {e.event_type}: {str(e.payload)[:120]}" for e in notable)
                    # 接入双时态语义事实与 Pre-Storage EDU 预分解三元组（SAVEPOINT 隔离防 SQL 异常污染后续 plans 查询）
                    try:
                        from src.memory.fact_ledger_service import CharacterFactService

                        if hasattr(session, "begin_nested"):
                            async with session.begin_nested():
                                fact_lines = await CharacterFactService(session).build_graph_context(
                                    character_id,
                                    limit=4,
                                )
                        else:
                            fact_lines = await CharacterFactService(session).build_graph_context(
                                character_id,
                                limit=4,
                            )
                        if fact_lines:
                            world_lines.extend(fact_lines)
                    except Exception as exc:
                        logger.debug(
                            "chat_graph_facts_load_skipped",
                            character_id=str(character_id),
                            error=str(exc),
                        )
                    if world_lines:
                        world_events_text = "\n".join(world_lines[:8])
                except Exception as e:
                    await session.rollback()
                    logger.warning(
                        "chat_world_events_load_failed_continue",
                        character_id=str(character_id),
                        error=str(e),
                    )

                try:
                    world_now = _parse_world_time_from_state(world)
                    plans = await PlanRepository(session).get_active_plans(character_id, world_time=world_now)
                    if plans:
                        plans_text = "\n".join(f"- {p.title}" for p in plans[:5])
                except Exception as e:
                    await session.rollback()
                    logger.warning(
                        "chat_plans_load_failed_continue",
                        character_id=str(character_id),
                        error=str(e),
                    )
        except Exception as e:
            logger.warning(
                "chat_recent_context_load_failed_continue",
                character_id=str(character_id),
                error=str(e),
            )

        if fetched_memories and query_vec is not None and cache_enabled:
            await set_cached_retrieval_results(
                self.redis, character_id, query_vec, 12, fetched_memories, query_text=query
            )

        return experiences_text, gossip_text, world_events_text, plans_text

    async def _read_world_state(self) -> dict[str, Any]:
        """读取 Redis 世界状态（失败返回空 dict，不阻断）。"""
        if not self.redis:
            return {}
        try:
            raw = await self.redis.hgetall("world:state")
            if not raw:
                return {}
            return {
                (k.decode("utf-8") if isinstance(k, bytes | bytearray) else str(k)): (
                    v.decode("utf-8") if isinstance(v, bytes | bytearray) else v
                )
                for k, v in raw.items()
            }
        except Exception as e:
            logger.warning("chat_world_state_read_failed_continue", error=str(e))
            return {}

    async def _maybe_compress_context(
        self,
        conversation: Conversation,
        character: Character,
    ) -> None:
        """按增量阈值压缩会话上下文（压缩前先提交只读事务，避免持连接等待 LLM RTT）。"""
        existing_context = dict(conversation.context or {})
        last_compressed_at: datetime | None = None
        raw_compressed_at = existing_context.get("compressed_at")
        if isinstance(raw_compressed_at, str) and raw_compressed_at:
            try:
                last_compressed_at = datetime.fromisoformat(raw_compressed_at)
            except ValueError:
                last_compressed_at = None

        all_recent = await self.message_repo.list_by_conversation(
            conversation_id=conversation.id,
            limit=CONTEXT_COMPRESS_THRESHOLD + 1,
            order_desc=True,
        )
        if not all_recent:
            return

        if last_compressed_at is not None:
            last_cmp_filter = (
                last_compressed_at if last_compressed_at.tzinfo is not None else last_compressed_at.replace(tzinfo=UTC)
            )
            uncompressed = [
                m
                for m in all_recent
                if m.created_at
                and (m.created_at if m.created_at.tzinfo is not None else m.created_at.replace(tzinfo=UTC))
                > last_cmp_filter
            ]
        else:
            uncompressed = list(all_recent)

        if len(uncompressed) <= CONTEXT_COMPRESS_THRESHOLD:
            await self.conversation_repo.touch_last_message(conversation.id)
            return

        to_compress = uncompressed[COMPRESSED_HISTORY_LIMIT:]
        if not to_compress:
            await self.conversation_repo.touch_last_message(conversation.id)
            return

        await self.session.commit()

        prior_summary = str(existing_context.get("summary") or "").strip()
        lines = [
            f"{'用户' if m.sender == 'user' else character.name}: {m.content}"
            for m in reversed(to_compress)
            if m.sender in ("user", "character")
            and not (isinstance((extra := getattr(m, "extra_data", None)), dict) and extra.get("incognito"))
        ]
        if not lines:
            # 待压缩段全为无痕或系统消息：仅推进水位线跳过，不把无痕内容写入长期摘要（同时守卫并发重置）
            compressed_times = [m.created_at for m in to_compress if getattr(m, "created_at", None) is not None]
            if compressed_times:
                skip_wm = max(compressed_times)
                skip_wm_cmp = skip_wm if skip_wm.tzinfo is not None else skip_wm.replace(tzinfo=UTC)
                if hasattr(self.conversation_repo, "get_by_id"):
                    fresh_conv = await self.conversation_repo.get_by_id(conversation.id)
                    fresh_ctx = getattr(fresh_conv, "context", None) if fresh_conv is not None else None
                    raw_fresh_ts = fresh_ctx.get("compressed_at") if isinstance(fresh_ctx, dict) else None
                    if isinstance(raw_fresh_ts, str) and raw_fresh_ts:
                        try:
                            fresh_dt = datetime.fromisoformat(raw_fresh_ts)
                            fresh_cmp = fresh_dt if fresh_dt.tzinfo is not None else fresh_dt.replace(tzinfo=UTC)
                            if fresh_cmp >= skip_wm_cmp:
                                await self.conversation_repo.touch_last_message(conversation.id)
                                return
                        except ValueError:
                            pass
                existing_context["compressed_at"] = skip_wm.isoformat()
                await self.conversation_repo.update_context(
                    conversation_id=conversation.id,
                    context=existing_context,
                )
            else:
                await self.conversation_repo.touch_last_message(conversation.id)
            return
        if prior_summary:
            lines.insert(0, f"[已有历史摘要] {prior_summary}")
        history_text = "\n".join(lines)

        try:
            compress_prompt = self.prompts.render(
                "context_compress",
                character_name=character.name,
                history_text=history_text,
            )
            try:
                summary = await self.llm.chat(compress_prompt, model="utility")
            except TypeError:
                summary = await self.llm.chat(compress_prompt)

            # 水位线必须锚定到「实际被压缩的最晚一条消息」时间，而非 datetime.now(UTC)：
            # 否则保留未压缩的近期 COMPRESSED_HISTORY_LIMIT 条消息会永远小于水位线，滑出历史窗后丢失摘要
            compressed_times = [m.created_at for m in to_compress if getattr(m, "created_at", None) is not None]
            watermark = max(compressed_times) if compressed_times else datetime.now(UTC)
            watermark_cmp = watermark if watermark.tzinfo is not None else watermark.replace(tzinfo=UTC)

            # 并发防复活守卫：若 LLM 压缩期间用户执行了「重新认识」重置（compressed_at 推进至 >= watermark），
            # 放弃写回陈旧摘要，避免已清空的历史记忆摘要死灰复燃
            if hasattr(self.conversation_repo, "get_by_id"):
                fresh_conv = await self.conversation_repo.get_by_id(conversation.id)
                fresh_ctx = getattr(fresh_conv, "context", None) if fresh_conv is not None else None
                raw_fresh_ts = fresh_ctx.get("compressed_at") if isinstance(fresh_ctx, dict) else None
                if isinstance(raw_fresh_ts, str) and raw_fresh_ts:
                    try:
                        fresh_dt = datetime.fromisoformat(raw_fresh_ts)
                        fresh_cmp = fresh_dt if fresh_dt.tzinfo is not None else fresh_dt.replace(tzinfo=UTC)
                        last_cmp = (
                            (
                                last_compressed_at
                                if last_compressed_at.tzinfo is not None
                                else last_compressed_at.replace(tzinfo=UTC)
                            )
                            if last_compressed_at is not None
                            else None
                        )
                        if fresh_cmp >= watermark_cmp and (last_cmp is None or fresh_cmp > last_cmp):
                            logger.info(
                                "context_compress_skipped_concurrent_reset",
                                conversation_id=str(conversation.id),
                            )
                            return
                    except ValueError:
                        pass

            existing_context["summary"] = summary
            existing_context["compressed_at"] = watermark.isoformat()
            existing_context["compressed_count"] = len(to_compress)

            await self.conversation_repo.update_context(
                conversation_id=conversation.id,
                context=existing_context,
            )
            logger.info(
                "context_compressed",
                conversation_id=str(conversation.id),
                compressed_count=len(to_compress),
                summary_length=len(summary),
            )
        except Exception as e:
            logger.warning(
                "context_compress_failed",
                conversation_id=str(conversation.id),
                error=str(e),
            )
            await self.conversation_repo.touch_last_message(conversation.id)
