"""角色对用户的记忆服务

管理角色对每个用户的独立记忆，每次用户交互后更新记忆。
更新为增量合并语义（由 person_memory.yaml 约束 LLM 保留旧事实），
并落库结构化 preferences；热度由后台任务周期衰减。
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import cast, func, select, text, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from structlog import get_logger

from src.config import settings
from src.db.models import PersonMemory, PersonMemoryEntry
from src.memory.admission import TrustLevel, admit_memory_text, classify_user_fact_trust
from src.runtime import get_llm

logger = get_logger(__name__)


# 会话轮次防抖缓冲：按 (character_id, user_id) 合并短时间连发的多轮消息，降低重复 LLM 抽取与写竞争
_debounce_buffers: dict[tuple[UUID, str], list[tuple[str, str]]] = {}
_debounce_tasks: dict[tuple[UUID, str], asyncio.Task[Any]] = {}


def schedule_debounced_person_memory_update(
    *,
    service: PersonMemoryService,
    character_id: UUID,
    character_name: str,
    user_id: str,
    platform: str,
    user_message: str,
    character_reply: str,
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
            ),
            name=f"person_memory_update:{character_id}",
        )

    key = (character_id, user_id)
    _debounce_buffers.setdefault(key, []).append((user_message, character_reply))
    prev_task = _debounce_tasks.get(key)
    if prev_task is not None and not prev_task.done():
        prev_task.cancel()

    async def _flush_after_delay() -> None:
        await asyncio.sleep(delay)
        turns = _debounce_buffers.pop(key, [])
        _debounce_tasks.pop(key, None)
        if not turns:
            return
        merged_user = "\n".join(u for u, _r in turns)[-800:]
        merged_reply = "\n".join(r for _u, r in turns)[-800:]
        await service.update_memory(
            character_id=character_id,
            character_name=character_name,
            user_id=user_id,
            platform=platform,
            user_message=merged_user,
            character_reply=merged_reply,
        )

    task = spawn_background(_flush_after_delay(), name=f"person_memory_debounce:{character_id}:{user_id}")
    _debounce_tasks[key] = task
    return task


def _char_bigrams(text: str) -> set[str]:
    """字符二元组集合：中文无分词场景的轻量相似度原语"""
    text = text.strip()
    if len(text) <= 1:
        return {text} if text else set()
    return {text[i : i + 2] for i in range(len(text) - 1)}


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
            }
            for entry in entries
        ]

    async def invalidate_entry(
        self,
        character_id: UUID,
        user_id: str,
        entry_id: UUID,
    ) -> bool:
        """用户主动将某条事实标记为已失效（双时态软遗忘，严格校验归属防越权）。"""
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
                .returning(PersonMemoryEntry.id)
            )
            updated_id = (await session.execute(stmt)).scalar_one_or_none()
            await session.commit()
        if updated_id is not None:
            logger.info(
                "person_memory_entry_forgotten_by_user",
                character_id=str(character_id),
                user_id=user_id,
                entry_id=str(entry_id),
            )
            return True
        return False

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
        """记忆遗忘/纠正后的衍生状态连带清理（Derivative Invalidation）。

        当用户主动「忘掉」或「纠正」某条事实时，立即清理可能残留旧事实的衍生摘要：
        1. `person_memories.content`（长期印象主档）：按句子剔除与被遗忘事实重叠的旧句（无 stale_text 时清空待重算）；
        2. `conversations.context`（对话压缩摘要）：同步清除对应会话的旧摘要缓存，防止角色下轮继续复述已遗忘信息。
        """
        import re

        from src.db.models import Conversation

        def _strip_stale_sentences(text_val: str, target: str | None) -> str:
            if not text_val or not text_val.strip():
                return ""
            if not target or not target.strip():
                return ""
            target_grams = _char_bigrams(target)
            if not target_grams:
                return ""
            kept: list[str] = []
            for seg in re.split(r"(?<=[。！？；\n])", text_val):
                s = seg.strip()
                if not s:
                    continue
                seg_grams = _char_bigrams(s)
                overlap = len(seg_grams & target_grams) / max(min(len(seg_grams), len(target_grams)), 1)
                if overlap >= 0.25:
                    continue
                kept.append(s)
            return "".join(kept).strip()

        profiles_updated = 0
        conversations_cleared = 0
        async with self.session_factory() as session:
            mem = (
                await session.execute(
                    select(PersonMemory).where(
                        PersonMemory.character_id == character_id,
                        PersonMemory.user_id == user_id,
                    )
                )
            ).scalar_one_or_none()
            if mem is not None and (mem.content or mem.summary):
                new_content = _strip_stale_sentences(mem.content or "", stale_text)
                new_summary = _strip_stale_sentences(mem.summary or "", stale_text) if mem.summary else None
                if new_content != (mem.content or "") or new_summary != mem.summary:
                    mem.content = new_content
                    mem.summary = new_summary or None
                    profiles_updated = 1

            convs = list(
                (
                    await session.execute(
                        select(Conversation).where(
                            Conversation.character_id == character_id,
                            Conversation.user_id == user_id,
                            Conversation.context.is_not(None),
                        )
                    )
                ).scalars()
            )
            for conv in convs:
                if not isinstance(conv.context, dict):
                    continue
                summary_text = str(conv.context.get("summary") or "")
                if not summary_text:
                    continue
                cleaned_summary = _strip_stale_sentences(summary_text, stale_text)
                if cleaned_summary != summary_text:
                    conv.context = None if not cleaned_summary else {**conv.context, "summary": cleaned_summary}
                    conversations_cleared += 1

            if profiles_updated or conversations_cleared:
                await session.commit()

        logger.info(
            "person_memory_derived_summaries_invalidated",
            character_id=str(character_id),
            user_id=user_id,
            profiles_updated=profiles_updated,
            conversations_cleared=conversations_cleared,
        )
        return {
            "profiles_updated": profiles_updated,
            "conversations_cleared": conversations_cleared,
        }

    async def update_memory(
        self,
        character_id: UUID,
        character_name: str,
        user_id: str,
        platform: str,
        user_message: str,
        character_reply: str,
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
        text = raw.strip()
        if text.startswith("```"):
            lines = [ln for ln in text.split("\n") if not ln.startswith("```")]
            text = "\n".join(lines).strip()

        try:
            start = text.index("{")
            end = text.rindex("}") + 1
            parsed = json.loads(text[start:end])
            if isinstance(parsed, dict):
                facts_raw = parsed.get("facts")
                facts = (
                    [f.strip() for f in facts_raw if isinstance(f, str) and f.strip()]
                    if isinstance(facts_raw, list)
                    else []
                )
                preferences = parsed.get("preferences")
                invalidate_raw = parsed.get("invalidate_ids")
                invalidate = invalidate_raw if isinstance(invalidate_raw, list) else []
                commitments_raw = parsed.get("commitments")
                commitments: list[dict[str, str]] = []
                if isinstance(commitments_raw, list):
                    for item in commitments_raw[:2]:
                        if isinstance(item, str) and item.strip():
                            commitments.append({"title": item.strip()[:120], "description": "", "deadline_hint": ""})
                        elif isinstance(item, dict):
                            title = str(item.get("title") or "").strip()
                            if title:
                                desc = str(item.get("description") or "").strip()[:240]
                                hint = str(item.get("deadline_hint") or "").strip()[:40]
                                commitments.append({"title": title[:120], "description": desc, "deadline_hint": hint})
                return facts, preferences if isinstance(preferences, dict) else {}, invalidate, commitments
        except (ValueError, json.JSONDecodeError):
            pass
        return [], {}, [], []

    @staticmethod
    def _resolve_commitment_deadline(hint: str, world_now: datetime | None) -> str | None:
        """将口语时间提示（今晚/今天/明天）映射为虚拟世界 ISO 截止时间。"""
        if not hint or world_now is None:
            return None
        cleaned = hint.strip()
        if any(k in cleaned for k in ("今晚", "晚上", "今天")):
            return world_now.replace(hour=23, minute=0, second=0, microsecond=0).isoformat()
        if "明天" in cleaned:
            nxt = world_now + timedelta(days=1)
            return nxt.replace(hour=22, minute=0, second=0, microsecond=0).isoformat()
        return None

    async def _materialize_commitments(
        self,
        character_id: UUID,
        user_id: str,
        commitments: list[dict[str, str]],
    ) -> int:
        """对话承诺 → 真实短期计划桥接：经写前准入与去重写入 plans 表，使角色在后续 Tick 真正履约。"""
        from src.core.character.plan_applier import PlanChangeApplier
        from src.core.clock import world_time_from_state
        from src.db.repositories import PlanRepository
        from src.runtime import get_redis

        world_now: datetime | None = None
        redis = get_redis()
        if redis is not None:
            try:
                world_now = world_time_from_state(await redis.hgetall("world:state"))
            except Exception:
                world_now = None

        display_uid = str(user_id).split("_", 1)[-1]
        plan_changes: list[dict[str, Any]] = []
        for item in commitments[:2]:
            ok, cleaned_title, _reason = admit_memory_text(
                item.get("title", ""), trust_level=TrustLevel.USER_CLAIMED.value
            )
            if not ok or not cleaned_title:
                continue
            raw_desc = str(item.get("description") or "").strip()
            desc_ok, cleaned_desc, _ = (
                admit_memory_text(raw_desc, trust_level=TrustLevel.USER_CLAIMED.value) if raw_desc else (True, "", None)
            )
            final_desc = cleaned_desc if desc_ok and cleaned_desc else f"答应过 {display_uid} 要去完成这件事"
            entry: dict[str, Any] = {
                "title": cleaned_title[:160],
                "type": "short_term",
                "priority": 4,
                "reason": f"与远方朋友 {display_uid} 聊天时的约定",
                "description": final_desc[:240],
                "source_user_id": str(user_id)[:100],
            }
            deadline_iso = self._resolve_commitment_deadline(item.get("deadline_hint", ""), world_now)
            if deadline_iso:
                entry["deadline"] = deadline_iso
            plan_changes.append(entry)

        if not plan_changes:
            return 0

        try:
            created_plans: list[Any] = []
            async with self.session_factory() as session:
                created = await PlanChangeApplier.create_plans(
                    PlanRepository(session),
                    character_id,
                    plan_changes,
                    world_time=world_now,
                    created_out=created_plans,
                )
            if created and redis is not None:
                # 绑定承诺计划 ID -> 提出约定的 user_id（TTL 14 天），供履约完成后定向回信
                for plan_obj in created_plans:
                    plan_id = getattr(plan_obj, "id", None)
                    if plan_id is not None and hasattr(redis, "set"):
                        try:
                            payload = json.dumps(
                                {"user_id": user_id, "title": str(getattr(plan_obj, "title", "") or "")},
                                ensure_ascii=False,
                            )
                            await redis.set(f"plan:commitment_user:{plan_id}", payload, ex=14 * 86400)
                        except Exception:
                            pass
                from src.core.wakeup import trigger_immediate_wakeup

                await trigger_immediate_wakeup(redis, character_id)
            if created:
                logger.info(
                    "person_memory_commitments_materialized",
                    character_id=str(character_id),
                    user_id=user_id,
                    created=created,
                )
            return created
        except Exception as exc:
            logger.warning("person_memory_commitments_failed", character_id=str(character_id), error=str(exc))
            return 0

    @staticmethod
    def _resolve_invalidate_ids(raw_ids: list[Any], active_entries: list[tuple[UUID, str]]) -> list[UUID]:
        """将 LLM 返回的 1-based 短编号或 UUID 字符串解析为本会话内的真实条目 UUID（防越权）。"""
        if not raw_ids or not active_entries:
            return []
        valid_uuids = {eid for eid, _ in active_entries}
        resolved: list[UUID] = []
        seen: set[UUID] = set()
        for item in raw_ids:
            candidate: UUID | None = None
            if isinstance(item, int) and not isinstance(item, bool):
                if 1 <= item <= len(active_entries):
                    candidate = active_entries[item - 1][0]
            elif isinstance(item, str):
                cleaned = item.strip()
                if cleaned.isdigit():
                    idx = int(cleaned)
                    if 1 <= idx <= len(active_entries):
                        candidate = active_entries[idx - 1][0]
                else:
                    try:
                        parsed_id = UUID(cleaned)
                        if parsed_id in valid_uuids:
                            candidate = parsed_id
                    except ValueError:
                        candidate = None
            if candidate is not None and candidate not in seen:
                seen.add(candidate)
                resolved.append(candidate)
        return resolved

    async def _append_entries(
        self,
        character_id: UUID,
        user_id: str,
        platform: str,
        facts: list[str],
        *,
        invalidate_ids: list[UUID] | None = None,
        trust_levels: list[str] | None = None,
    ) -> list[UUID]:
        """追加事实条目并在同事务内将冲突旧条目标记失效（先在事务外生成向量，释放 DB 连接）。"""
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

        async with self.session_factory() as session:
            stmt = (
                select(
                    PersonMemoryEntry.content,
                    PersonMemoryEntry.embedding,
                    PersonMemoryEntry.trust_level,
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
                display_fact = (
                    f"{text_val}（近期情绪推测，待确认）" if trust_val == TrustLevel.USER_TENTATIVE.value else text_val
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
        """字符二元组重叠回退选择（无语义，仅供向量缺失时兜底）"""
        candidates = [c for c, _ in rows]
        hint_bigrams = _char_bigrams(query_hint)
        if not hint_bigrams:
            return candidates[:limit]
        scored = sorted(
            ((len(hint_bigrams & _char_bigrams(c)) / max(len(hint_bigrams), 1), c) for c in candidates),
            key=lambda pair: pair[0],
            reverse=True,
        )
        matched = [c for score, c in scored[:limit] if score > 0]
        return matched if matched else candidates[:limit]

    @staticmethod
    def _cosine(a: list[float], b: list[float]) -> float:
        """两个向量的余弦相似度（候选池内轻量计算）"""
        import math

        dot = sum(x * y for x, y in zip(a, b, strict=False))
        na = math.sqrt(sum(x * x for x in a))
        nb = math.sqrt(sum(x * x for x in b))
        if na == 0 or nb == 0:
            return 0.0
        return dot / (na * nb)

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
