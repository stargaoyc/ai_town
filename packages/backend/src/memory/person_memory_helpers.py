"""角色对用户记忆的解析、相似度检索与衍生摘要清理辅助模块（自 person_memory_service.py 抽离）。"""

from __future__ import annotations

import json
import math
import re
import time
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import cast, func, select, text, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from structlog import get_logger

from src.config import settings
from src.db.models import Conversation, PersonMemory, PersonMemoryEntry

logger = get_logger(__name__)

# 「重新认识」并发防复活水位线（进程内有界 LRU + 可选 Redis 跨副本 TTL 键），
# 阻断重置瞬间已在途等待 LLM 返回的 update_memory() 回写旧记忆。
_RESET_WATERMARK_MAX = 2048
_RESET_WATERMARK_TTL_SECONDS = 300
_reset_watermarks: OrderedDict[tuple[UUID, str], float] = OrderedDict()


def _reset_ts_key(character_id: UUID, user_id: str) -> str:
    return f"person_memory:reset_ts:{character_id}:{user_id}"


async def record_memory_reset_watermark(character_id: UUID, user_id: str) -> None:
    """记录指定 (character_id, user_id) 的记忆重置水位线（本进程 + 可选 Redis 跨副本）。"""
    key = (character_id, user_id)
    _reset_watermarks[key] = time.monotonic()
    _reset_watermarks.move_to_end(key)
    while len(_reset_watermarks) > _RESET_WATERMARK_MAX:
        _reset_watermarks.popitem(last=False)

    from src.runtime import get_redis

    redis = get_redis()
    if redis is not None and hasattr(redis, "set"):
        try:
            await redis.set(_reset_ts_key(character_id, user_id), f"{time.time():.6f}", ex=_RESET_WATERMARK_TTL_SECONDS)
        except Exception as exc:
            logger.debug("person_memory_reset_watermark_redis_failed", error=str(exc))


async def was_memory_reset_since(
    character_id: UUID,
    user_id: str,
    started_monotonic: float,
    started_wall_ts: float,
) -> bool:
    """判断自 update_memory() 启动以来该用户是否触发过「重新认识」重置。"""
    local_ts = _reset_watermarks.get((character_id, user_id))
    if local_ts is not None and local_ts >= started_monotonic:
        return True

    from src.runtime import get_redis

    redis = get_redis()
    if redis is not None and hasattr(redis, "get"):
        try:
            raw = await redis.get(_reset_ts_key(character_id, user_id))
            if raw is not None:
                text_val = (raw.decode("utf-8") if isinstance(raw, bytes | bytearray) else str(raw)).strip().strip('"')
                if float(text_val) >= started_wall_ts:
                    return True
        except Exception as exc:
            logger.debug("person_memory_reset_watermark_read_failed", error=str(exc))
    return False


def describe_intimacy_stage(heat: int) -> tuple[str, str]:
    """循序渐进的关系养成（Earned Progression）：按互动热度将 1v1 亲近度映射为自然语言阶段与语气边界。"""
    h = max(0, int(heat or 0))
    if h >= 25:
        return (
            "彼此信赖的挚友",
            "你们已建立深厚信任，可以卸下防备聊些心里话与深层感受，但仍保有各自的主体性与边界",
        )
    if h >= 10:
        return (
            "熟悉的朋友",
            "你们已经很熟络，可以自在开点温和的玩笑、自然关心对方近况，也能顺势提起彼此聊过的话题",
        )
    if h >= 3:
        return (
            "渐渐熟络",
            "你们已经聊过几次，可以自然分享小镇日常与小发现，语气轻松温和但不越界",
        )
    return (
        "初识礼貌",
        "你们才刚认识，保持礼貌、温和且带一点克制的距离感，不要过度熟络或急于讨好",
    )


async def get_top_users_context_in_db(session_factory: Any, character_id: UUID, limit: int = 3) -> str:
    """按热度取最熟悉的用户摘要，包裹 <user_fact> 隔离标签后注入小镇决策上下文。"""
    async with session_factory() as session:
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
        display_id = str(user_id).split("_", 1)[-1]
        stage_label, _ = describe_intimacy_stage(int(heat or 0))
        lines.append(f"- 用户 {display_id}（{stage_label}，亲密度 {heat}）：<user_fact>{text}</user_fact>")
    return "\n".join(lines)


def build_source_quote(raw_message: str | None, *, max_chars: int = 160) -> str | None:
    """将用户原话规整为不可变单行摘录（最多 160 字），用于记忆原文锚定与可验证溯源。"""
    if not raw_message:
        return None
    cleaned = " ".join(raw_message.split()).strip()
    if not cleaned:
        return None
    if len(cleaned) > max_chars:
        return cleaned[: max_chars - 1] + "…"
    return cleaned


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


def extract_source_quote(fact: str, user_message: str, *, max_chars: int = 160) -> str | None:
    """从用户原话中提取与抽取事实重叠度最高的锚定原句（防多轮合并或压缩造成记忆失真）。"""
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", user_message or "")
    cleaned = " ".join(cleaned.split()).strip()
    if not cleaned:
        return None
    segments = [seg.strip() for seg in re.split(r"(?<=[。！？!?；;\n])", cleaned) if seg.strip()]
    if len(segments) <= 1:
        return cleaned[:max_chars]

    fact_grams = char_bigrams(fact)
    if not fact_grams:
        return segments[-1][:max_chars]

    best_seg = segments[-1]
    best_score = -1.0
    for seg in segments:
        seg_grams = char_bigrams(seg)
        if not seg_grams:
            continue
        score = len(fact_grams & seg_grams) / max(len(fact_grams), 1)
        if score > best_score:
            best_score = score
            best_seg = seg
    return best_seg[:max_chars] if best_score > 0 else cleaned[:max_chars]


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
                # 仅剥离 summary，保留 compressed_at 水位线防下轮把已遗忘旧消息重新压缩复活
                if cleaned_summary:
                    conv.context = {**conv.context, "summary": cleaned_summary}
                else:
                    remaining_ctx = {k: v for k, v in conv.context.items() if k != "summary"}
                    conv.context = remaining_ctx or None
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


async def reset_all_memory_in_db(
    session_factory: Any,
    character_id: UUID,
    user_id: str,
) -> dict[str, int]:
    """「重新认识」三层记忆一键清空：软失效全部条目 + 清空长期印象主档 + 清除会话摘要并锚定水位线防旧聊天复活。"""
    now = datetime.now(UTC)
    entries_invalidated = 0
    profiles_cleared = 0
    summaries_cleared = 0

    async with session_factory() as session:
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

        conv_stmt = select(Conversation).where(
            Conversation.character_id == character_id,
            Conversation.user_id == user_id,
        )
        convs = list((await session.execute(conv_stmt)).scalars())
        for conv in convs:
            existing_ctx = dict(conv.context) if isinstance(conv.context, dict) else {}
            had_summary = bool(existing_ctx.get("summary") or existing_ctx.get("compressed_count"))
            cleaned_ctx = {k: v for k, v in existing_ctx.items() if k not in ("summary", "compressed_count")}
            # 将水位线锚定至重置时刻：compressed_at 防旧消息被重新压缩复活，reset_at 阻断旧历史直灌 LLM Prompt
            cleaned_ctx["compressed_at"] = now.isoformat()
            cleaned_ctx["reset_at"] = now.isoformat()
            conv.context = cleaned_ctx
            if had_summary:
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


async def upsert_person_memory_in_db(
    session_factory: Any,
    character_id: UUID,
    user_id: str,
    platform: str,
    preferences: dict[str, Any] | None = None,
) -> None:
    """单语句原子 upsert 主档行并累积热度（JSONB 顶层合并偏好，防并发覆盖与整表清空）。"""
    async with session_factory() as session:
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


async def materialize_commitments_in_db(
    session_factory: Any,
    character_id: UUID,
    user_id: str,
    commitments: list[dict[str, str]],
) -> int:
    """对话承诺 → 真实短期计划桥接（自 person_memory_service.py 抽离以控文件规模）。"""
    from src.core.character.plan_applier import PlanChangeApplier
    from src.core.clock import world_time_from_state
    from src.db.repositories import PlanRepository
    from src.memory.admission import TrustLevel, admit_memory_text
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
        ok, cleaned_title, _reason = admit_memory_text(item.get("title", ""), trust_level=TrustLevel.USER_CLAIMED.value)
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
        deadline_iso = resolve_commitment_deadline(item.get("deadline_hint", ""), world_now)
        if deadline_iso:
            entry["deadline"] = deadline_iso
        plan_changes.append(entry)

    if not plan_changes:
        return 0

    try:
        created_plans: list[Any] = []
        async with session_factory() as session:
            created = await PlanChangeApplier.create_plans(
                PlanRepository(session),
                character_id,
                plan_changes,
                world_time=world_now,
                created_out=created_plans,
                allow_source_user_id=True,
            )
        if created and redis is not None:
            for plan_obj in created_plans:
                plan_id = getattr(plan_obj, "id", None)
                if plan_id is not None and hasattr(redis, "set"):
                    try:
                        payload = json.dumps(
                            {"user_id": user_id, "title": str(getattr(plan_obj, "title", "") or "")},
                            ensure_ascii=False,
                        )
                        await redis.set(f"plan:commitment_user:{plan_id}", payload, ex=14 * 86400)
                    except Exception as exc:
                        logger.debug(
                            "person_memory_commitment_cache_write_failed", plan_id=str(plan_id), error=str(exc)
                        )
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
