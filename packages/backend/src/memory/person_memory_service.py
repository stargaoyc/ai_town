"""角色对用户的记忆服务

管理角色对每个用户的独立记忆，每次用户交互后更新记忆。
更新为增量合并语义（由 person_memory.yaml 约束 LLM 保留旧事实），
并落库结构化 preferences；热度由后台任务周期衰减。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import cast, func, select, text, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from structlog import get_logger

from src.config import settings
from src.db.models import PersonMemory, PersonMemoryEntry
from src.memory.admission import TrustLevel, admit_memory_text, classify_user_fact_trust
from src.memory.person_memory_helpers import (
    bigram_select,
    build_source_quote,
    char_bigrams,
    cosine_similarity,
    invalidate_derived_summaries_in_db,
    materialize_commitments_in_db,
    parse_memory_response_v3,
    resolve_commitment_deadline,
    resolve_invalidate_ids,
)
from src.runtime import get_llm

logger = get_logger(__name__)


# 会话轮次防抖缓冲：按 (character_id, user_id) 合并短时间连发的多轮消息，降低重复 LLM 抽取与写竞争
_debounce_buffers: dict[tuple[UUID, str], list[tuple[str, str, UUID | None]]] = {}
_debounce_tasks: dict[tuple[UUID, str], asyncio.Task[Any]] = {}


def cancel_pending_person_memory_debounce(character_id: UUID, user_id: str) -> bool:
    """取消并清空指定 (character_id, user_id) 尚未落盘的防抖缓冲，防重置记忆后旧对话延迟回写复活。"""
    key = (character_id, user_id)
    had_pending = bool(_debounce_buffers.pop(key, None))
    prev_task = _debounce_tasks.pop(key, None)
    if prev_task is not None and not prev_task.done():
        prev_task.cancel()
        had_pending = True
    return had_pending


def schedule_debounced_person_memory_update(
    *,
    service: PersonMemoryService,
    character_id: UUID,
    character_name: str,
    user_id: str,
    platform: str,
    user_message: str,
    character_reply: str,
    source_message_id: UUID | None = None,
    debounce_seconds: float | None = None,
) -> asyncio.Task[Any]:
    """按配置窗口防抖合并同一用户的连续对话后统一抽取 Person Memory（0 秒时退化为立即异步执行）。"""
    from src.core.background import spawn_background

    delay = settings.person_memory_debounce_seconds if debounce_seconds is None else debounce_seconds
    if delay <= 0:
        return spawn_background(
            service.update_memory(
                character_id=character_id,
                character_name=character_name,
                user_id=user_id,
                platform=platform,
                user_message=user_message,
                character_reply=character_reply,
                source_message_id=source_message_id,
            ),
            name=f"person_memory_update:{character_id}",
        )

    key = (character_id, user_id)
    _debounce_buffers.setdefault(key, []).append((user_message, character_reply, source_message_id))
    prev_task = _debounce_tasks.get(key)
    if prev_task is not None and not prev_task.done():
        prev_task.cancel()

    async def _flush_after_delay() -> None:
        await asyncio.sleep(delay)
        turns = _debounce_buffers.pop(key, [])
        _debounce_tasks.pop(key, None)
        if not turns:
            return
        merged_user = "\n".join(u for u, _r, _mid in turns)[-800:]
        merged_reply = "\n".join(r for _u, r, _mid in turns)[-800:]
        latest_msg_id = next((mid for _u, _r, mid in reversed(turns) if mid is not None), None)
        await service.update_memory(
            character_id=character_id,
            character_name=character_name,
            user_id=user_id,
            platform=platform,
            user_message=merged_user,
            character_reply=merged_reply,
            source_message_id=latest_msg_id,
        )

    task = spawn_background(_flush_after_delay(), name=f"person_memory_debounce:{character_id}:{user_id}")
    _debounce_tasks[key] = task
    return task


_char_bigrams = char_bigrams


class PersonMemoryService:
    """管理角色对每个用户的独立记忆

    每次用户交互后更新记忆，包含：
    - 用户偏好（preferences JSONB，结构化）
    - 关系进展与共同话题（content 自然语言）
    - 热度机制：交互越频繁热度越高，后台任务周期衰减
    """

    def __init__(self, session_factory: Any, llm_client: Any = None, prompts: Any = None):
        """
        Args:
            session_factory: 异步会话工厂（async context manager），
                             如 db.session 或 db.session_factory
            llm_client: LLM 客户端实例（可选，默认从 runtime 获取）
            prompts: Prompt 模板管理器（可选，默认从 runtime 获取）
        """
        self.session_factory = session_factory
        self._llm = llm_client
        self._prompts = prompts

    async def get_memory(self, character_id: UUID, user_id: str) -> dict[str, Any] | None:
        """获取角色对某用户的记忆"""
        async with self.session_factory() as session:
            stmt = select(PersonMemory).where(
                PersonMemory.character_id == character_id,
                PersonMemory.user_id == user_id,
            )
            row = await session.execute(stmt)
            memory = row.scalars().first()
            if memory is None:
                return None
            return {
                "id": str(memory.id),
                "character_id": str(memory.character_id),
                "user_id": memory.user_id,
                "platform": memory.platform,
                "content": memory.content,
                "summary": memory.summary,
                "heat": memory.heat,
                "preferences": memory.preferences,
                "last_interaction_at": memory.last_interaction_at.isoformat() if memory.last_interaction_at else None,
            }

    async def list_active_entries(
        self,
        character_id: UUID,
        user_id: str,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """列出角色对某用户当前仍生效的未压缩事实条目（供用户查看与自主管理）。"""
        limit = min(max(limit, 1), 200)
        async with self.session_factory() as session:
            stmt = (
                select(PersonMemoryEntry)
                .where(
                    PersonMemoryEntry.character_id == character_id,
                    PersonMemoryEntry.user_id == user_id,
                    PersonMemoryEntry.compacted.is_(False),
                    PersonMemoryEntry.invalidated_at.is_(None),
                )
                .order_by(PersonMemoryEntry.created_at.desc())
                .limit(limit)
            )
            entries = list((await session.execute(stmt)).scalars())
        return [
            {
                "id": str(entry.id),
                "content": entry.content,
                "platform": entry.platform,
                "trust_level": getattr(entry, "trust_level", "user_claimed"),
                "valid_from": entry.valid_from.isoformat() if getattr(entry, "valid_from", None) else None,
                "created_at": entry.created_at.isoformat() if entry.created_at else None,
                "source_message_id": (
                    str(entry.source_message_id) if getattr(entry, "source_message_id", None) else None
                ),
                "source_quote": getattr(entry, "source_quote", None),
            }
            for entry in entries
        ]

    async def invalidate_entry_returning_content(
        self,
        character_id: UUID,
        user_id: str,
        entry_id: UUID,
    ) -> tuple[bool, str | None]:
        """原子将单条事实标记为已失效并返回原正文（单次 SQL 往返，消除先查后改竞态）。"""
        now = datetime.now(UTC)
        async with self.session_factory() as session:
            stmt = (
                update(PersonMemoryEntry)
                .where(
                    PersonMemoryEntry.id == entry_id,
                    PersonMemoryEntry.character_id == character_id,
                    PersonMemoryEntry.user_id == user_id,
                    PersonMemoryEntry.invalidated_at.is_(None),
                )
                .values(invalidated_at=now)
                .returning(PersonMemoryEntry.content)
            )
            stale_content = (await session.execute(stmt)).scalar_one_or_none()
            await session.commit()
        if stale_content is not None:
            logger.info(
                "person_memory_entry_forgotten_by_user",
                character_id=str(character_id),
                user_id=user_id,
                entry_id=str(entry_id),
            )
            return True, str(stale_content)
        return False, None

    async def invalidate_entry(
        self,
        character_id: UUID,
        user_id: str,
        entry_id: UUID,
    ) -> bool:
        """用户主动将某条事实标记为已失效（双时态软遗忘，严格校验归属防越权）。"""
        ok, _content = await self.invalidate_entry_returning_content(character_id, user_id, entry_id)
        return ok

    async def reset_all_memory(
        self,
        character_id: UUID,
        user_id: str,
    ) -> dict[str, int]:
        """「重新认识」三层记忆一键清空：软失效全部条目 + 清空长期印象主档 + 清除会话压缩摘要（保留聊天记录）。"""
        from src.db.models import Conversation

        cancel_pending_person_memory_debounce(character_id, user_id)
        now = datetime.now(UTC)
        entries_invalidated = 0
        profiles_cleared = 0
        summaries_cleared = 0

        async with self.session_factory() as session:
            # 1. 双时态软失效该用户与该角色的全部有效事实条目
            entry_stmt = (
                update(PersonMemoryEntry)
                .where(
                    PersonMemoryEntry.character_id == character_id,
                    PersonMemoryEntry.user_id == user_id,
                    PersonMemoryEntry.invalidated_at.is_(None),
                )
                .values(invalidated_at=now)
                .returning(PersonMemoryEntry.id)
            )
            entries_invalidated = len(list((await session.execute(entry_stmt)).scalars()))

            # 2. 清空长期印象主档（保留行主键结构，归零热度/偏好/印象）
            prof_stmt = (
                update(PersonMemory)
                .where(
                    PersonMemory.character_id == character_id,
                    PersonMemory.user_id == user_id,
                )
                .values(content="", summary=None, preferences=None, heat=0)
                .returning(PersonMemory.id)
            )
            profiles_cleared = len(list((await session.execute(prof_stmt)).scalars()))

            # 3. 清除会话上下文中的压缩摘要（保留原始 messages 表聊天记录不丢失）
            conv_stmt = select(Conversation).where(
                Conversation.character_id == character_id,
                Conversation.user_id == user_id,
            )
            convs = list((await session.execute(conv_stmt)).scalars())
            for conv in convs:
                if isinstance(conv.context, dict) and any(
                    k in conv.context for k in ("summary", "compressed_at", "compressed_count")
                ):
                    cleaned_ctx = {
                        k: v
                        for k, v in conv.context.items()
                        if k not in ("summary", "compressed_at", "compressed_count")
                    }
                    conv.context = cleaned_ctx or None
                    summaries_cleared += 1

            await session.commit()

        logger.info(
            "person_memory_reset_by_user",
            character_id=str(character_id),
            user_id=user_id,
            entries_invalidated=entries_invalidated,
            profiles_cleared=profiles_cleared,
            summaries_cleared=summaries_cleared,
        )
        return {
            "entries_invalidated": entries_invalidated,
            "profiles_cleared": profiles_cleared,
            "summaries_cleared": summaries_cleared,
        }

    async def confirm_entry(
        self,
        character_id: UUID,
        user_id: str,
        entry_id: UUID,
    ) -> bool:
        """用户主动确认某条事实为高可信长期事实（trust_level -> user_confirmed）。"""
        async with self.session_factory() as session:
            stmt = (
                update(PersonMemoryEntry)
                .where(
                    PersonMemoryEntry.id == entry_id,
                    PersonMemoryEntry.character_id == character_id,
                    PersonMemoryEntry.user_id == user_id,
                    PersonMemoryEntry.invalidated_at.is_(None),
                )
                .values(trust_level=TrustLevel.USER_CONFIRMED.value)
                .returning(PersonMemoryEntry.id)
            )
            updated_id = (await session.execute(stmt)).scalar_one_or_none()
            await session.commit()
        if updated_id is not None:
            logger.info(
                "person_memory_entry_confirmed_by_user",
                character_id=str(character_id),
                user_id=user_id,
                entry_id=str(entry_id),
            )
            return True
        return False

    async def correct_entry(
        self,
        character_id: UUID,
        user_id: str,
        entry_id: UUID,
        new_content: str,
    ) -> dict[str, Any] | None:
        """用户原位纠正某条记忆事实：新建 user_confirmed 条目并使旧条目双时态失效（superseded_by）。"""
        admitted, cleaned_content, _reason = admit_memory_text(
            new_content,
            trust_level=TrustLevel.USER_CONFIRMED.value,
        )
        if not admitted or not cleaned_content:
            raise ValueError("修正后的记忆内容不合规或为空")

        # 先在事务外生成向量，避免持数据库连接等待 Embedding HTTP RTT
        vec = await self._embed_fact(cleaned_content)
        now = datetime.now(UTC)

        async with self.session_factory() as session:
            existing_stmt = select(PersonMemoryEntry).where(
                PersonMemoryEntry.id == entry_id,
                PersonMemoryEntry.character_id == character_id,
                PersonMemoryEntry.user_id == user_id,
                PersonMemoryEntry.invalidated_at.is_(None),
            )
            old_entry = (await session.execute(existing_stmt)).scalar_one_or_none()
            if old_entry is None:
                return None

            new_entry = PersonMemoryEntry(
                character_id=character_id,
                user_id=user_id,
                platform=old_entry.platform or "web",
                content=cleaned_content,
                embedding=vec,
                valid_from=now,
                trust_level=TrustLevel.USER_CONFIRMED.value,
                source_message_id=getattr(old_entry, "source_message_id", None),
                source_quote=getattr(old_entry, "source_quote", None),
            )
            session.add(new_entry)
            await session.flush()

            await session.execute(
                update(PersonMemoryEntry)
                .where(
                    PersonMemoryEntry.id == entry_id,
                    PersonMemoryEntry.character_id == character_id,
                    PersonMemoryEntry.user_id == user_id,
                    PersonMemoryEntry.invalidated_at.is_(None),
                )
                .values(invalidated_at=now, superseded_by=new_entry.id)
            )
            await session.commit()

            result = {
                "id": str(new_entry.id),
                "content": new_entry.content,
                "platform": new_entry.platform,
                "trust_level": new_entry.trust_level,
                "valid_from": new_entry.valid_from.isoformat() if new_entry.valid_from else now.isoformat(),
                "created_at": new_entry.created_at.isoformat() if new_entry.created_at else now.isoformat(),
                "source_message_id": (
                    str(new_entry.source_message_id) if getattr(new_entry, "source_message_id", None) else None
                ),
                "source_quote": getattr(new_entry, "source_quote", None),
                "superseded_entry_id": str(entry_id),
                "_old_content": str(old_entry.content or ""),
            }

        logger.info(
            "person_memory_entry_corrected_by_user",
            character_id=str(character_id),
            user_id=user_id,
            old_entry_id=str(entry_id),
            new_entry_id=result["id"],
        )
        return result

    async def invalidate_derived_summaries(
        self,
        character_id: UUID,
        user_id: str,
        *,
        stale_text: str | None = None,
    ) -> dict[str, int]:
        """记忆遗忘/纠正后的衍生状态连带清理（长期印象主档 + 对话压缩摘要）。"""
        return await invalidate_derived_summaries_in_db(
            self.session_factory,
            character_id,
            user_id,
            stale_text=stale_text,
        )

    async def update_memory(
        self,
        character_id: UUID,
        character_name: str,
        user_id: str,
        platform: str,
        user_message: str,
        character_reply: str,
        *,
        source_message_id: UUID | None = None,
    ) -> dict[str, Any] | None:
        """交互后更新角色对用户的记忆（两层结构·抽取式）

        LLM 按 person_memory.yaml 从对话中抽取**新事实**（不做全文重写）：
        {"facts": [...], "preferences": {...}}；
        事实逐条追加到 person_memory_entries（append-only），
        主档 content 由后台压缩任务定期合并生成。
        解析失败时回退将用户消息截断作为单条事实，不丢交互痕迹。

        Returns:
            {"appended": 追加条数}，或 None（LLM 不可用/失败）
        """
        llm = self._llm or get_llm()
        if not llm:
            return None

        existing = await self.get_memory(character_id, user_id)
        existing_content = existing.get("content", "") if existing else "（初次交流）"

        # 拉取当前有效未压缩条目用于双时态冲突检测（最多 12 条，控制 Prompt 长度）
        active_entries: list[tuple[UUID, str]] = []
        try:
            async with self.session_factory() as session:
                entry_rows = (
                    await session.execute(
                        select(PersonMemoryEntry.id, PersonMemoryEntry.content)
                        .where(
                            PersonMemoryEntry.character_id == character_id,
                            PersonMemoryEntry.user_id == user_id,
                            PersonMemoryEntry.compacted.is_(False),
                            PersonMemoryEntry.invalidated_at.is_(None),
                        )
                        .order_by(PersonMemoryEntry.created_at.desc())
                        .limit(12)
                    )
                ).all()
                active_entries = [(row[0], str(row[1])) for row in entry_rows]
        except Exception as exc:
            logger.debug("person_memory_active_entries_load_failed", error=str(exc))

        existing_entries_text = (
            "\n".join(f"{idx}. {fact}" for idx, (_eid, fact) in enumerate(active_entries, start=1))
            if active_entries
            else "（暂无）"
        )

        from src.runtime import get_prompts

        prompts = self._prompts or get_prompts()
        if not prompts:
            logger.warning("person_memory_prompts_unavailable", character_id=str(character_id))
            return None
        prompt = prompts.render(
            "person_memory",
            character_name=character_name,
            user_id=user_id,
            existing_content=existing_content,
            existing_entries=existing_entries_text,
            user_message=user_message,
            character_reply=character_reply,
        )

        try:
            try:
                response = await llm.chat(prompt, model="utility")
            except TypeError:
                response = await llm.chat(prompt)
            facts, preferences, raw_invalidate, commitments = self._parse_memory_response_v3(response)

            if not facts:
                # 抽取为空也要留下交互痕迹：回退单条事实（截断防膨胀）
                facts = [f"用户提到：{user_message[:120]}"]

            # 写前记忆准入控制 + 置信度分级（情绪化/气话标为 user_tentative，防单次气话误覆写稳定偏好）
            admitted_facts: list[str] = []
            fact_trust_levels: list[str] = []
            for fact in facts:
                trust = classify_user_fact_trust(fact, raw_user_message=user_message)
                ok, cleaned, _reason = admit_memory_text(fact, trust_level=trust)
                if ok and cleaned:
                    admitted_facts.append(cleaned)
                    fact_trust_levels.append(trust)

            if not admitted_facts:
                logger.info("person_memory_all_facts_rejected", character_id=str(character_id), user_id=user_id)
                return {"appended": 0, "invalidated": 0, "commitments": 0}

            all_tentative = all(t == TrustLevel.USER_TENTATIVE.value for t in fact_trust_levels)
            invalidate_uuids = [] if all_tentative else self._resolve_invalidate_ids(raw_invalidate, active_entries)
            source_quote = build_source_quote(user_message)
            try:
                created_ids = await self._append_entries(
                    character_id,
                    user_id,
                    platform,
                    admitted_facts,
                    invalidate_ids=invalidate_uuids,
                    trust_levels=fact_trust_levels,
                    source_message_id=source_message_id,
                    source_quote=source_quote,
                )
            except TypeError:
                created_ids = await self._append_entries(
                    character_id,
                    user_id,
                    platform,
                    admitted_facts,
                    invalidate_ids=invalidate_uuids,
                    trust_levels=fact_trust_levels,
                )
            # 若本轮全为情绪化待确认事实，仅累加互动热度，不覆盖既有结构化 preferences
            await self._upsert_memory(
                character_id,
                user_id,
                platform,
                None if all_tentative else preferences,
            )
            # 当 LLM 识别出显式/隐式冲突并使旧条目失效时，连带从长期主档与会话摘要剥离被推翻的旧句
            if invalidate_uuids:
                entry_text_by_id = dict(active_entries)
                for inv_id in invalidate_uuids:
                    stale_fact = entry_text_by_id.get(inv_id)
                    if not stale_fact:
                        continue
                    try:
                        await self.invalidate_derived_summaries(character_id, user_id, stale_text=stale_fact)
                    except Exception as inv_exc:
                        logger.debug(
                            "person_memory_conflict_derived_cleanup_skipped",
                            character_id=str(character_id),
                            entry_id=str(inv_id),
                            error=str(inv_exc),
                        )
            created_commitments = 0
            if commitments and not all_tentative:
                created_commitments = await self._materialize_commitments(character_id, user_id, commitments)
            logger.info(
                "person_memory_updated",
                character_id=str(character_id),
                user_id=user_id,
                appended=len(created_ids),
                invalidated=len(invalidate_uuids),
                commitments=created_commitments,
                has_preferences=bool(preferences),
            )
            return {
                "appended": len(created_ids),
                "invalidated": len(invalidate_uuids),
                "commitments": created_commitments,
            }

        except Exception as e:
            logger.error(
                "person_memory_update_failed",
                error=str(e),
                exc_info=True,
            )
            return None

    @staticmethod
    def _parse_memory_response(raw: str) -> tuple[list[str], dict[str, Any]]:
        """解析 LLM 抽取输出（向后兼容接口）。"""
        facts, preferences, _invalidate = PersonMemoryService._parse_memory_response_v2(raw)
        return facts, preferences

    @staticmethod
    def _parse_memory_response_v2(raw: str) -> tuple[list[str], dict[str, Any], list[Any]]:
        """解析双时态抽取输出（三元组向后兼容接口）。"""
        facts, prefs, invalidate, _commitments = PersonMemoryService._parse_memory_response_v3(raw)
        return facts, prefs, invalidate

    @staticmethod
    def _parse_memory_response_v3(raw: str) -> tuple[list[str], dict[str, Any], list[Any], list[dict[str, str]]]:
        """解析双时态抽取与行动承诺输出：facts / preferences / invalidate_ids / commitments。"""
        return parse_memory_response_v3(raw)

    @staticmethod
    def _resolve_commitment_deadline(hint: str, world_now: datetime | None) -> str | None:
        """将口语时间提示（今晚/今天/明天）映射为虚拟世界 ISO 截止时间。"""
        return resolve_commitment_deadline(hint, world_now)

    async def _materialize_commitments(
        self,
        character_id: UUID,
        user_id: str,
        commitments: list[dict[str, str]],
    ) -> int:
        """对话承诺 → 真实短期计划桥接（委托 person_memory_helpers.materialize_commitments_in_db）。"""
        return await materialize_commitments_in_db(self.session_factory, character_id, user_id, commitments)

    @staticmethod
    def _resolve_invalidate_ids(raw_ids: list[Any], active_entries: list[tuple[UUID, str]]) -> list[UUID]:
        """将 LLM 返回的 1-based 短编号或 UUID 字符串解析为本会话内的真实条目 UUID（防越权）。"""
        return resolve_invalidate_ids(raw_ids, active_entries)

    async def _append_entries(
        self,
        character_id: UUID,
        user_id: str,
        platform: str,
        facts: list[str],
        *,
        invalidate_ids: list[UUID] | None = None,
        trust_levels: list[str] | None = None,
        source_message_id: UUID | None = None,
        source_quote: str | None = None,
    ) -> list[UUID]:
        """追加事实条目并在同事务内将冲突旧条目标记失效（附带不可变原文锚定 source_message_id / source_quote）。"""
        embedded: list[tuple[str, list[float] | None]] = [(fact, await self._embed_fact(fact)) for fact in facts]
        now = datetime.now(UTC)
        created_entries: list[PersonMemoryEntry] = []
        async with self.session_factory() as session:
            for idx, (fact, vec) in enumerate(embedded):
                entry_trust = (
                    trust_levels[idx]
                    if trust_levels is not None and idx < len(trust_levels)
                    else TrustLevel.USER_CLAIMED.value
                )
                entry = PersonMemoryEntry(
                    character_id=character_id,
                    user_id=user_id,
                    platform=platform,
                    content=fact,
                    embedding=vec,
                    valid_from=now,
                    trust_level=entry_trust,
                    source_message_id=source_message_id,
                    source_quote=source_quote,
                )
                session.add(entry)
                created_entries.append(entry)
            if invalidate_ids:
                await session.flush()
                superseded_by = created_entries[0].id if created_entries else None
                await session.execute(
                    update(PersonMemoryEntry)
                    .where(
                        PersonMemoryEntry.id.in_(invalidate_ids),
                        PersonMemoryEntry.character_id == character_id,
                        PersonMemoryEntry.user_id == user_id,
                        PersonMemoryEntry.invalidated_at.is_(None),
                    )
                    .values(invalidated_at=now, superseded_by=superseded_by)
                )
            await session.commit()
        return [e.id for e in created_entries if e.id is not None]

    async def _embed_fact(self, fact: str) -> list[float] | None:
        """为单条事实生成语义向量；失败返回 None 不阻断写入，检索侧回退二元组重叠。"""
        try:
            llm = self._llm or get_llm()
            if llm is None:
                return None
            return await llm.embed(fact)
        except Exception as e:
            logger.warning("person_memory_entry_embed_failed", error=str(e))
            return None

    async def _upsert_memory(
        self,
        character_id: UUID,
        user_id: str,
        platform: str,
        preferences: dict[str, Any] | None = None,
    ) -> None:
        """单语句 upsert 主档行并累积热度（content 由压缩任务维护，此处不写）

        此前 UPDATE-then-INSERT 在并发首聊时双双看到 rowcount=0，
        败者撞 idx_pmem_char_user 唯一索引抛异常被 update_memory 兜底吞掉，
        丢失该次交互的主档更新；改为 INSERT..ON CONFLICT 后并发路径
        在数据库侧原子收敛，不再依赖应用层行数判断。
        preferences 为顶层合并语义：jsonb || 新偏好覆盖同键、
        保留旧键，避免 LLM 只返回增量偏好时把既有偏好整表清空；
        合并下推到 SQL 内完成，并发更新不会互相整表覆盖。
        """
        async with self.session_factory() as session:
            values: dict[str, Any] = {
                "character_id": character_id,
                "user_id": user_id,
                "platform": platform,
                "content": "",
                "heat": 1,
                "last_interaction_at": func.now(),
            }
            if preferences:
                values["preferences"] = preferences
            stmt = (
                pg_insert(PersonMemory)
                .values(**values)
                .on_conflict_do_update(
                    index_elements=[PersonMemory.character_id, PersonMemory.user_id],
                    set_={
                        # 热度钳制上限——高频用户无界增长会与低频用户拉开
                        # 数千倍差距，使 heat 排序失去区分度
                        "heat": func.least(PersonMemory.heat + 1, settings.person_memory_heat_cap),
                        "last_interaction_at": func.now(),
                        "updated_at": func.now(),
                        **(
                            {
                                "preferences": func.coalesce(PersonMemory.preferences, text("'{}'::jsonb")).op("||")(
                                    cast(preferences, JSONB)
                                )
                            }
                            if preferences
                            else {}
                        ),
                    },
                )
            )
            await session.execute(stmt)
            await session.commit()

    async def get_relevant_context(self, character_id: UUID, user_id: str, query_hint: str | None = None) -> str:
        """获取角色对用户的记忆上下文，注入对话 system prompt（两层组装）

        = 主档 content（后台压缩合并的稳定认知）
          + 事实条目选取：提供 query_hint 时按与当前消息的字符二元组
            重叠度从近 50 条未压缩条目中选最相关的 8 条——此前固定取最新 8 条，
            用户多话题交错时无法召回「关于这个用户我记过的相关事」；
            无 hint 时退化为时间倒序最新 8 条。
        """
        memory = await self.get_memory(character_id, user_id)
        profile = str(memory.get("content") or "").strip() if memory else ""

        from src.core.clock import format_memory_time_tag

        async with self.session_factory() as session:
            stmt = (
                select(
                    PersonMemoryEntry.content,
                    PersonMemoryEntry.embedding,
                    PersonMemoryEntry.trust_level,
                    PersonMemoryEntry.created_at,
                )
                .where(
                    PersonMemoryEntry.character_id == character_id,
                    PersonMemoryEntry.user_id == user_id,
                    PersonMemoryEntry.compacted.is_(False),
                    PersonMemoryEntry.invalidated_at.is_(None),
                )
                .order_by(PersonMemoryEntry.created_at.desc())
                .limit(50)
            )
            raw_rows = (await session.execute(stmt)).all()
            rows: list[tuple[str, Any]] = []
            for row in raw_rows:
                text_val = str(row[0])
                emb_val = row[1]
                trust_val = str(row[2]) if len(row) > 2 and row[2] else TrustLevel.USER_CLAIMED.value
                ts_prefix = format_memory_time_tag(row[3]) if len(row) > 3 else ""
                display_fact = (
                    f"{ts_prefix}{text_val}（近期情绪推测，待确认）"
                    if trust_val == TrustLevel.USER_TENTATIVE.value
                    else f"{ts_prefix}{text_val}"
                )
                rows.append((display_fact, emb_val))

        # 有 query_hint 且候选中存在已向量化条目时才发起 Embedding 请求，避免空记忆/无向量时浪费网络 RTT
        recent: list[str]
        has_embeddings = any(emb is not None for _c, emb in rows)
        if rows and query_hint and query_hint.strip():
            vec = await self._embed_fact(query_hint) if has_embeddings else None
            if vec is not None:
                scored = []
                for content, emb in rows:
                    if emb is None:
                        continue
                    # 候选池已限定 50 条，应用层余弦计算开销可忽略
                    try:
                        sim = self._cosine(vec, emb)
                    except Exception:
                        sim = 0.0
                    scored.append((sim, content))
                if scored:
                    scored.sort(key=lambda pair: pair[0], reverse=True)
                    recent = [c for sim, c in scored[:8]]
                else:
                    recent = self._bigram_select(rows, query_hint)
            else:
                recent = self._bigram_select(rows, query_hint)
        else:
            recent = [c for c, _ in rows[:8]]

        parts = []
        if profile:
            parts.append(profile)
        if recent:
            parts.append("最近了解到的：\n" + "\n".join(f"- {fact}" for fact in recent))
        return "\n".join(parts) if parts else "（初次与该用户交流）"

    @staticmethod
    def _bigram_select(rows: list[tuple[str, Any]], query_hint: str, limit: int = 8) -> list[str]:
        """字符二元组重叠回退选择（无语义，仅供向量缺失时兜底）。"""
        return bigram_select(rows, query_hint, limit=limit)

    @staticmethod
    def _cosine(a: list[float], b: list[float]) -> float:
        """两个向量的余弦相似度（候选池内轻量计算）。"""
        return cosine_similarity(a, b)

    async def get_top_users_context(self, character_id: UUID, limit: int = 3) -> str:
        """按热度取最熟悉的用户摘要，注入小镇决策上下文。"""
        async with self.session_factory() as session:
            stmt = (
                select(
                    PersonMemory.user_id,
                    PersonMemory.summary,
                    PersonMemory.content,
                    PersonMemory.heat,
                )
                .where(PersonMemory.character_id == character_id)
                .order_by(PersonMemory.heat.desc())
                .limit(limit)
            )
            rows = (await session.execute(stmt)).all()

        lines = []
        for user_id, summary, content, heat in rows:
            text = str(summary or content or "").strip().replace("\n", " ")[:80]
            if not text:
                continue
            # 剥离平台前缀（qq_123456 -> 123456），避免工程标识符进入 LLM 上下文
            display_id = str(user_id).split("_", 1)[-1]
            lines.append(f"- 用户 {display_id}（亲密度 {heat}）：{text}")
        return "\n".join(lines)
