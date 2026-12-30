"""对话承诺履约定向回信模块（从 messaging/proactive_sharing.py 抽离）。

职责：
1. `send_commitment_followup`：角色完成与某用户的聊天约定后，定向推送专属回信（非全员广播）；
2. `run_commitment_followup_if_any`：按已完成计划 ID 检索绑定 user_id
   （优先 Redis 快键，未命中回源 PG `Plan.source_user_id`）。
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select
from structlog import get_logger

from src.db.models import OutboxEvent, Plan
from src.db.repositories import CharacterRepository, ConversationRepository, MessageRepository
from src.db.session import db
from src.messaging.service import _filter_outbound_reply
from src.observability.metrics import OUTBOX_EVENTS_TOTAL
from src.runtime import RUNTIME_INSTANCE_ID

logger = get_logger(__name__)

FollowupSender = Callable[..., Awaitable[dict[str, Any]]]


async def send_commitment_followup(
    *,
    character_id: UUID,
    user_id: str,
    plan_title: str,
    action_summary: str = "",
) -> dict[str, Any]:
    """承诺履约后的定向专属回信：仅推送给提出该约定的 user_id（非全员广播）。"""
    from src.core.background import spawn_background
    from src.messaging.proactive_sharing import _push_share_to_qq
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
        if hasattr(conv_repo, "list_by_user_and_character"):
            target_convs = await conv_repo.list_by_user_and_character(
                user_id=user_id, character_id=character_id, limit=20
            )
        else:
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
                    "memory_cues": [f"兑现与你的约定：{plan_title[:36]}"],
                    "character_id": char_id_str,
                    "character_name": char_name,
                    "sent_at": now.isoformat(),
                },
            )
            if hasattr(conv_repo, "touch_last_message"):
                await conv_repo.touch_last_message(conv.id)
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
            character_id=char_id_str,
            character_name=char_name,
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
    sender: FollowupSender | None = None,
) -> int:
    """检查刚完成的计划是否绑定了聊天承诺 user_id（优先 Redis 快键，未命中回源 PG Plan.source_user_id）。"""
    from src.runtime import get_redis

    if not completed_plans:
        return 0
    deliver = sender or send_commitment_followup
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
                    parsed = json.loads(text)
                    target_user = str(parsed.get("user_id") or "").strip()
                    title = str(parsed.get("title") or title).strip()
            except Exception as exc:
                logger.debug("commitment_followup_redis_read_failed", plan_id=str(plan_id), error=str(exc))
        if not target_user:
            try:
                async with db.session() as session:
                    row = (
                        await session.execute(
                            select(Plan.source_user_id, Plan.title).where(
                                Plan.id == plan_id, Plan.character_id == character_id
                            )
                        )
                    ).first()
                    if row is not None and row[0]:
                        target_user = str(row[0]).strip()
                        if row[1]:
                            title = str(row[1]).strip()
            except Exception as exc:
                logger.debug("commitment_followup_pg_read_failed", plan_id=str(plan_id), error=str(exc))
        if not target_user:
            continue
        res = await deliver(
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
                except Exception as exc:
                    logger.debug("commitment_followup_redis_delete_failed", plan_id=str(plan_id), error=str(exc))
    return sent_count
