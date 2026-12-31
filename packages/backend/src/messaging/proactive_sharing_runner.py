"""主动分享 Tick 入口、QQ 渠道扇出与承诺履约回信编排模块。"""

from __future__ import annotations

from uuid import UUID

from structlog import get_logger

from src.db.models import Character, CharacterState

logger = get_logger(__name__)


async def run_tick_proactive_share(character_id: UUID) -> None:
    """Character Tick 主动分享入口（三段式短会话：门控 -> 事务外 LLM 生成 -> 落库与扇出）。"""
    import src.messaging.proactive_sharing as ps_mod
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
        async with ps_mod.db.session() as session:
            action_repo = ps_mod.ActionRepository(session)
            recent_actions = await action_repo.get_by_character(character_id, limit=1)
            if recent_actions:
                action_record = recent_actions[0]
            pre_svc = ps_mod.ProactiveSharingService(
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

    # 阶段二（事务外）：调用 LLM 生成分享文案，不持数据库连接等待外部 HTTP RTT
    content = await pre_svc._generate_share_content(character_obj, action_record, state_obj)
    if not content:
        logger.debug("proactive_share_skipped", character_id=str(character_id), reason="content_generation_failed")
        return

    # 阶段三（短会话）：写入消息与 Outbox 并扇出投递
    async with ps_mod.db.session() as session:
        sharing_svc = ps_mod.ProactiveSharingService(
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
        await ps_mod._push_share_to_qq(character_id, content, qq_numbers=result.get("qq_numbers"))


async def push_share_to_qq(
    character_id: UUID,
    content: str,
    *,
    qq_numbers: list[str] | None = None,
) -> None:
    """将主动分享推送到 QQ 平台未触发防打扰规则的活跃用户。"""
    import src.messaging.proactive_sharing as ps_mod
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
            async with ps_mod.db.session() as session:
                conv_repo = ps_mod.ConversationRepository(session)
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
