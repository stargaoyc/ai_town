"""记忆扩展 API 路由

包含：
- 角色日记：基于 memory_episodes 生成的叙事性归档
- 角色对用户的记忆：Person Memory
"""

from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from structlog import get_logger

from src.auth.rbac import (
    PrincipalWithRole,
    assert_owner_or_privileged,
    require_role,
)
from src.core.clock import format_memory_time_tag, world_time_from_state
from src.db.models import MemoryEpisode
from src.db.repositories import CharacterRepository, ConversationRepository, MessageRepository
from src.db.session import db as db
from src.memory.diary_service import DiaryService
from src.memory.person_memory_service import PersonMemoryService
from src.runtime import get_redis
from src.schemas.api_out import (
    CharacterCommitmentsListOut,
    DiariesListOut,
    DiaryGeneratedOut,
    KeepsakeOut,
    MemoriesListOut,
    PersonMemoriesListOut,
    PersonMemoryEntriesListOut,
    PersonMemoryEntryConfirmedOut,
    PersonMemoryEntryCorrectedOut,
    PersonMemoryEntryForgottenOut,
    PersonMemoryGetOut,
    PersonMemoryResetOut,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/api/v1", tags=["memory-extension"])

AdminOrOperator = Annotated[dict[str, Any], Depends(require_role("admin", "operator"))]


def _get_diary_service() -> DiaryService:
    return DiaryService(session_factory=db.session)


def _get_person_memory_service() -> PersonMemoryService:
    return PersonMemoryService(session_factory=db.session)


def _resolve_target_user_id(user_id: str | None, user: dict[str, Any]) -> str:
    """解析目标用户 ID：空白或未传时回退至当前登录主体，防止仅空白参数穿透为 ""。"""
    cleaned = user_id.strip() if isinstance(user_id, str) else ""
    return cleaned or str(user["user_id"]).strip()


# === 日记接口 ===


@router.get("/characters/{character_id}/diaries", response_model=DiariesListOut)
async def list_diaries(
    character_id: str,
    period: Literal["day", "week", "month", "year"] | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 20,
) -> dict[str, Any]:
    """获取角色日记列表

    Args:
        character_id: 角色 UUID
        period: 周期过滤（day/week/month/year）
        limit: 返回数量上限
    """
    try:
        cid = UUID(character_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid UUID format") from None

    service = _get_diary_service()
    diaries = await service.get_diaries(cid, period=period, limit=limit)
    return {"data": diaries, "total": len(diaries)}


@router.post("/characters/{character_id}/diaries/generate", response_model=DiaryGeneratedOut)
async def generate_diary(
    character_id: str,
    _user: AdminOrOperator,
    period: Literal["day", "week", "month", "year"] = "day",
    character_name: str = "",
) -> dict[str, Any]:
    """为角色生成指定周期的日记

    需 admin/operator 权限。
    """
    try:
        cid = UUID(character_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid UUID format") from None

    if not character_name:
        # 从数据库查询角色名
        async with db.session() as session:
            from src.services.memory_service import MemoryService

            character_name = await MemoryService(session).get_character_name(cid) or ""
            if not character_name:
                raise HTTPException(status_code=404, detail="Character not found") from None

    world_now = None
    redis = get_redis()
    if redis is not None:
        try:
            world_state = await redis.hgetall("world:state")
            world_now = world_time_from_state(world_state)
        except Exception:
            world_now = None

    service = _get_diary_service()
    diary = await service.generate_diary(
        character_id=cid,
        character_name=character_name,
        period=period,
        world_now=world_now,
    )
    if diary is None:
        raise HTTPException(
            status_code=422,
            detail="Diary generation failed: insufficient memories or LLM unavailable",
        ) from None
    return {"data": diary}


# === 角色对用户的记忆接口 ===


@router.get("/characters/{character_id}/person-memory", response_model=PersonMemoryGetOut)
async def get_person_memory(
    character_id: str,
    user: PrincipalWithRole,
    user_id: Annotated[str, Query(description="用户标识")],
) -> dict[str, Any]:
    """获取角色对某用户的记忆

    归属校验：仅本人或 admin/operator 可查询。
    """
    target_user_id = user_id.strip()
    if not target_user_id:
        raise HTTPException(status_code=400, detail="user_id cannot be empty")
    assert_owner_or_privileged(user, target_user_id)

    try:
        cid = UUID(character_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid UUID format") from None

    service = _get_person_memory_service()
    memory = await service.get_memory(cid, target_user_id)
    if memory is None:
        return {"data": None, "exists": False}
    return {"data": memory, "exists": True}


@router.get("/characters/{character_id}/person-memory/entries", response_model=PersonMemoryEntriesListOut)
async def list_person_memory_entries(
    character_id: str,
    user: PrincipalWithRole,
    user_id: Annotated[str | None, Query(description="用户标识（缺省为当前登录用户）")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    """查看角色对自己当前仍生效的逐条记忆事实（仅本人或 admin/operator）。"""
    target_user_id = _resolve_target_user_id(user_id, user)
    assert_owner_or_privileged(user, target_user_id)

    try:
        cid = UUID(character_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid UUID format") from None

    service = _get_person_memory_service()
    entries = await service.list_active_entries(cid, target_user_id, limit=limit)
    from src.config import settings

    compaction_eligible = sum(1 for e in entries if e.get("trust_level") != "user_tentative")
    return {
        "data": entries,
        "total": len(entries),
        "compact_threshold": settings.person_memory_compact_threshold,
        "compaction_eligible_count": compaction_eligible,
    }


@router.delete(
    "/characters/{character_id}/person-memory/entries/{entry_id}",
    response_model=PersonMemoryEntryForgottenOut,
)
async def forget_person_memory_entry(
    character_id: str,
    entry_id: str,
    user: PrincipalWithRole,
    user_id: Annotated[str | None, Query(description="用户标识（缺省为当前登录用户）")] = None,
) -> dict[str, Any]:
    """让角色“忘掉”某条关于自己的记忆事实（双时态软失效，仅本人或 admin/operator）。"""
    target_user_id = _resolve_target_user_id(user_id, user)
    assert_owner_or_privileged(user, target_user_id)

    try:
        cid = UUID(character_id)
        eid = UUID(entry_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid UUID format") from None

    service = _get_person_memory_service()
    stale_text: str | None = None
    if hasattr(service, "invalidate_entry_returning_content"):
        forgotten, stale_text = await service.invalidate_entry_returning_content(cid, target_user_id, eid)
    else:
        forgotten = await service.invalidate_entry(cid, target_user_id, eid)
    if not forgotten:
        raise HTTPException(status_code=404, detail="Memory entry not found or already forgotten")
    # 衍生状态连带清理：按被遗忘事实精准剥离长期印象主档与会话摘要中的旧句，保留其他无关记忆
    try:
        if hasattr(service, "invalidate_derived_summaries"):
            await service.invalidate_derived_summaries(cid, target_user_id, stale_text=stale_text)
    except Exception as exc:
        logger.debug("person_memory_forget_derived_cleanup_skipped", error=str(exc))
    return {"success": True, "entry_id": str(eid)}


@router.delete(
    "/characters/{character_id}/person-memory",
    response_model=PersonMemoryResetOut,
)
async def reset_person_memory(
    character_id: str,
    user: PrincipalWithRole,
    user_id: Annotated[str | None, Query(description="用户标识（缺省为当前登录用户）")] = None,
) -> dict[str, Any]:
    """「重新认识」一键清空三层记忆：软失效全部私人条目 + 清空长期印象主档 + 清除会话摘要（保留聊天记录本身）。"""
    target_user_id = _resolve_target_user_id(user_id, user)
    assert_owner_or_privileged(user, target_user_id)

    try:
        cid = UUID(character_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid UUID format") from None

    service = _get_person_memory_service()
    stats = await service.reset_all_memory(cid, target_user_id)
    return {
        "success": True,
        "character_id": str(cid),
        "user_id": target_user_id,
        **stats,
    }


@router.post(
    "/characters/{character_id}/person-memory/entries/{entry_id}/confirm",
    response_model=PersonMemoryEntryConfirmedOut,
)
async def confirm_person_memory_entry(
    character_id: str,
    entry_id: str,
    user: PrincipalWithRole,
    user_id: Annotated[str | None, Query(description="用户标识（缺省为当前登录用户）")] = None,
) -> dict[str, Any]:
    """将某条待确认事实提升为高可信 `user_confirmed`（仅本人或 admin/operator）。"""
    target_user_id = _resolve_target_user_id(user_id, user)
    assert_owner_or_privileged(user, target_user_id)

    try:
        cid = UUID(character_id)
        eid = UUID(entry_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid UUID format") from None

    service = _get_person_memory_service()
    confirmed = await service.confirm_entry(cid, target_user_id, eid)
    if not confirmed:
        raise HTTPException(status_code=404, detail="Memory entry not found or already invalidated")
    return {"success": True, "entry_id": str(eid), "trust_level": "user_confirmed"}


class CorrectMemoryEntryRequest(BaseModel):
    """用户原位纠正单条记忆事实请求体。"""

    content: str = Field(..., min_length=1, max_length=240, description="纠正后的事实内容")


@router.put(
    "/characters/{character_id}/person-memory/entries/{entry_id}",
    response_model=PersonMemoryEntryCorrectedOut,
)
async def correct_person_memory_entry(
    character_id: str,
    entry_id: str,
    user: PrincipalWithRole,
    body: Annotated[CorrectMemoryEntryRequest, Body(...)],
    user_id: Annotated[str | None, Query(description="用户标识（缺省为当前登录用户）")] = None,
) -> dict[str, Any]:
    """原位纠正某条记忆事实：生成高可信 `user_confirmed` 新条目并自动使旧条目双时态失效（仅本人或 admin/operator）。"""
    target_user_id = _resolve_target_user_id(user_id, user)
    assert_owner_or_privileged(user, target_user_id)

    try:
        cid = UUID(character_id)
        eid = UUID(entry_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid UUID format") from None

    service = _get_person_memory_service()
    try:
        corrected = await service.correct_entry(cid, target_user_id, eid, body.content)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    if corrected is None:
        raise HTTPException(status_code=404, detail="Memory entry not found or already invalidated")
    stale_text = corrected.pop("_old_content", None)
    try:
        if hasattr(service, "invalidate_derived_summaries"):
            await service.invalidate_derived_summaries(cid, target_user_id, stale_text=stale_text)
    except Exception as exc:
        logger.debug("person_memory_correct_derived_cleanup_skipped", error=str(exc))
    superseded_id = corrected.pop("superseded_entry_id", str(eid))
    return {"success": True, "superseded_entry_id": superseded_id, "entry": corrected}


@router.get("/characters/{character_id}/commitments", response_model=CharacterCommitmentsListOut)
async def list_character_commitments(
    character_id: str,
    user: PrincipalWithRole,
    user_id: Annotated[str | None, Query(description="用户标识（缺省为当前登录用户）")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> dict[str, Any]:
    """查看角色记下的与当前用户的对话约定（进行中与已兑现，严格归属校验）。"""
    from src.db.models import Plan

    target_user_id = _resolve_target_user_id(user_id, user)
    assert_owner_or_privileged(user, target_user_id)

    try:
        cid = UUID(character_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid UUID format") from None

    async with db.session() as session:
        stmt = (
            select(Plan)
            .where(
                Plan.character_id == cid,
                Plan.source_user_id == target_user_id,
            )
            .order_by(Plan.created_at.desc())
            .limit(limit)
        )
        plans = list((await session.execute(stmt)).scalars())

    return {
        "data": [
            {
                "id": str(p.id),
                "title": p.title,
                "description": p.description,
                "status": p.status,
                "progress": int(p.progress or 0),
                "deadline": p.deadline.isoformat() if p.deadline else None,
                "created_at": p.created_at.isoformat() if p.created_at else None,
                "updated_at": p.updated_at.isoformat() if p.updated_at else None,
            }
            for p in plans
        ],
        "total": len(plans),
    }


def render_keepsake_markdown(
    *,
    character_name: str,
    occupation: str | None,
    user_id: str,
    generated_at: str,
    evolved_traits: list[str],
    profile_summary: str,
    facts: list[dict[str, Any]],
    gifts: list[str],
    recent_messages: list[dict[str, Any]],
) -> str:
    """将用户与角色的长期互动资产渲染为可离线珍藏的 Markdown 回忆纪念册。"""
    lines = [
        f"# 与「{character_name}」的小镇回忆纪念册",
        "",
        f"- **角色**：{character_name}" + (f"（{occupation}）" if occupation else ""),
        f"- **笔友**：{user_id}",
        f"- **生成时间**：{generated_at[:19].replace('T', ' ')} UTC",
        "",
    ]
    if evolved_traits:
        lines.extend(["## 近期成长印记", *[f"- {t}" for t in evolved_traits], ""])
    if profile_summary:
        lines.extend(["## TA 对你的长期印象", profile_summary, ""])
    if facts:
        lines.append("## 共同记下的点滴")
        for f in facts:
            badge = "（已确认）" if f.get("trust_level") == "user_confirmed" else ""
            ts_tag = format_memory_time_tag(f.get("created_at"))
            lines.append(f"- {ts_tag}{f.get('content', '')}{badge}")
            quote = str(f.get("source_quote") or "").strip()
            if quote:
                lines.append(f"  > 原话：「{quote}」")
        lines.append("")
    if gifts:
        lines.extend(["## 寄往小镇的礼物与心意", *[f"- {g}" for g in gifts], ""])
    if recent_messages:
        lines.append("## 近期对话摘录")
        for m in recent_messages:
            speaker = "我" if m.get("sender") == "user" else character_name
            ts = str(m.get("created_at") or "")[:16].replace("T", " ")
            lines.append(f"- **[{ts}] {speaker}**：{m.get('content', '')}")
        lines.append("")
    return "\n".join(lines).strip() + "\n"


@router.get("/characters/{character_id}/keepsake", response_model=KeepsakeOut)
async def export_character_keepsake(
    character_id: str,
    user: PrincipalWithRole,
    format: Annotated[Literal["json", "markdown"], Query(description="返回格式：json 或 markdown 文件")] = "json",
    user_id: Annotated[str | None, Query(description="用户标识（缺省为当前登录用户）")] = None,
    message_limit: Annotated[int, Query(ge=1, le=200)] = 40,
) -> Any:
    """导出当前用户与指定角色的「回忆纪念册」（长期印象 + 有效事实 + 礼物 + 对话摘录）。"""
    target_user_id = _resolve_target_user_id(user_id, user)
    assert_owner_or_privileged(user, target_user_id)

    try:
        cid = UUID(character_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid UUID format") from None

    async with db.session() as session:
        char = await CharacterRepository(session).get_by_id(cid)
        if char is None:
            raise HTTPException(status_code=404, detail="Character not found")

        conv_repo = ConversationRepository(session)
        if hasattr(conv_repo, "list_by_user_and_character"):
            own_convs = await conv_repo.list_by_user_and_character(target_user_id, cid, limit=20)
        else:
            convs = await conv_repo.list_by_character(cid, limit=100)
            own_convs = [c for c in convs if c.user_id == target_user_id]
        msg_repo = MessageRepository(session)
        collected_msgs: list[dict[str, Any]] = []
        fetch_limit = min(message_limit * 2, 400)
        for conv in own_convs:
            rows = await msg_repo.list_by_conversation(conv.id, limit=fetch_limit, order_desc=True)
            for m in rows:
                extra = getattr(m, "extra_data", None)
                if isinstance(extra, dict) and extra.get("incognito"):
                    continue
                collected_msgs.append(
                    {
                        "id": str(m.id),
                        "sender": m.sender,
                        "content": m.content,
                        "created_at": m.created_at.isoformat() if m.created_at else "",
                    }
                )
        collected_msgs.sort(key=lambda item: item["created_at"])
        recent_messages = collected_msgs[-message_limit:]

        # 精确匹配寄件人标记并下推至 SQL WHERE，避免全站其他用户送礼超过 20 条时挤出本人礼物记录
        gift_marker = f"远方朋友 {target_user_id} 寄来的"
        gift_rows = (
            await session.execute(
                select(MemoryEpisode.content)
                .where(
                    MemoryEpisode.character_id == cid,
                    MemoryEpisode.action_id == "receive_user_gift",
                    MemoryEpisode.content.contains(gift_marker, autoescape=True),
                )
                .order_by(MemoryEpisode.timestamp.desc())
                .limit(20)
            )
        ).scalars()
        gifts = [str(g) for g in gift_rows if gift_marker in str(g)]

    pm_service = _get_person_memory_service()
    profile = await pm_service.get_memory(cid, target_user_id)
    facts = await pm_service.list_active_entries(cid, target_user_id, limit=100)

    traits = char.traits if isinstance(char.traits, dict) else {}
    evolved = [str(t) for t in (traits.get("evolved_traits") or []) if isinstance(t, str) and t.strip()]
    profile_summary = str((profile or {}).get("content") or "").strip()
    generated_at = datetime.now(UTC).isoformat()

    markdown = render_keepsake_markdown(
        character_name=char.name,
        occupation=char.occupation,
        user_id=target_user_id,
        generated_at=generated_at,
        evolved_traits=evolved,
        profile_summary=profile_summary,
        facts=facts,
        gifts=gifts,
        recent_messages=recent_messages,
    )

    if format == "markdown":
        safe_filename = f"ai-town-keepsake-{cid}.md"
        return Response(
            content=markdown.encode("utf-8"),
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{safe_filename}"'},
        )

    return {
        "character_id": str(cid),
        "character_name": char.name,
        "occupation": char.occupation,
        "user_id": target_user_id,
        "generated_at": generated_at,
        "evolved_traits": evolved,
        "profile_summary": profile_summary,
        "facts": facts,
        "gifts": gifts,
        "recent_messages": recent_messages,
        "markdown": markdown,
    }


@router.get("/characters/{character_id}/person-memory/list", response_model=PersonMemoriesListOut)
async def list_person_memories(
    character_id: str,
    _user: AdminOrOperator,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
) -> dict[str, Any]:
    """获取角色对所有用户的记忆列表（按热度倒序）

    跨用户记忆汇总仅限 admin/operator。
    """
    try:
        cid = UUID(character_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid UUID format") from None

    async with db.session() as session:
        from src.services.memory_service import MemoryService

        rows = await MemoryService(session).list_person_memories(cid, limit)
    return {"data": rows, "total": len(rows)}


# === 角色记忆接口 ===


@router.get("/memories/{character_id}", response_model=MemoriesListOut)
async def get_memories(character_id: str, limit: int = 20) -> dict[str, Any]:
    """获取角色记忆

    Args:
        character_id: 角色 UUID
        limit: 返回数量限制（默认 20）

    Returns:
        角色最近的记忆片段
    """
    try:
        cid = UUID(character_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid UUID format") from None

    limit = min(max(limit, 1), 200)
    async with db.session() as session:
        from src.services.memory_service import MemoryService

        episodes = await MemoryService(session).list_recent_memories(cid, limit)

    return {"data": episodes, "total": len(episodes)}
