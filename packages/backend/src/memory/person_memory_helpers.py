"""角色对用户记忆的解析、相似度检索与衍生摘要清理辅助模块（自 person_memory_service.py 抽离）。"""

from __future__ import annotations

import json
import math
import re
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import select
from structlog import get_logger

from src.db.models import Conversation, PersonMemory

logger = get_logger(__name__)


def char_bigrams(text: str) -> set[str]:
    """字符二元组集合：中文无分词场景的轻量相似度原语。"""
    cleaned = text.strip()
    if len(cleaned) <= 1:
        return {cleaned} if cleaned else set()
    return {cleaned[i : i + 2] for i in range(len(cleaned) - 1)}


def cosine_similarity(a: list[float], b: list[float]) -> float:
    """两个向量的余弦相似度（候选池内轻量计算）。"""
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


def bigram_select(rows: list[tuple[str, Any]], query_hint: str, limit: int = 8) -> list[str]:
    """字符二元组重叠回退选择（无语义，仅供向量缺失时兜底）。"""
    candidates = [c for c, _ in rows]
    hint_bigrams = char_bigrams(query_hint)
    if not hint_bigrams:
        return candidates[:limit]
    scored = sorted(
        ((len(hint_bigrams & char_bigrams(c)) / max(len(hint_bigrams), 1), c) for c in candidates),
        key=lambda pair: pair[0],
        reverse=True,
    )
    matched = [c for score, c in scored[:limit] if score > 0]
    return matched if matched else candidates[:limit]


def parse_memory_response_v3(raw: str) -> tuple[list[str], dict[str, Any], list[Any], list[dict[str, str]]]:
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


def resolve_commitment_deadline(hint: str, world_now: datetime | None) -> str | None:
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


def resolve_invalidate_ids(raw_ids: list[Any], active_entries: list[tuple[UUID, str]]) -> list[UUID]:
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


def strip_stale_sentences(text_val: str, target: str | None) -> str:
    """按句子剥离与被遗忘/纠正事实高度重叠的旧句，保留无关稳定记忆；无 target 时清空整段待重算。"""
    if not text_val or not text_val.strip():
        return ""
    if not target or not target.strip():
        return ""
    target_grams = char_bigrams(target)
    if not target_grams:
        return ""
    kept: list[str] = []
    for seg in re.split(r"(?<=[。！？；\n])", text_val):
        s = seg.strip()
        if not s:
            continue
        seg_grams = char_bigrams(s)
        overlap = len(seg_grams & target_grams) / max(min(len(seg_grams), len(target_grams)), 1)
        if overlap >= 0.25:
            continue
        kept.append(s)
    return "".join(kept).strip()


async def invalidate_derived_summaries_in_db(
    session_factory: Any,
    character_id: UUID,
    user_id: str,
    *,
    stale_text: str | None = None,
) -> dict[str, int]:
    """记忆遗忘/纠正后的衍生状态连带清理（长期印象主档 + 对话压缩摘要）。"""
    profiles_updated = 0
    conversations_cleared = 0
    async with session_factory() as session:
        mem = (
            await session.execute(
                select(PersonMemory).where(
                    PersonMemory.character_id == character_id,
                    PersonMemory.user_id == user_id,
                )
            )
        ).scalar_one_or_none()
        if mem is not None and (mem.content or mem.summary):
            new_content = strip_stale_sentences(mem.content or "", stale_text)
            new_summary = strip_stale_sentences(mem.summary or "", stale_text) if mem.summary else None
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
            cleaned_summary = strip_stale_sentences(summary_text, stale_text)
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
