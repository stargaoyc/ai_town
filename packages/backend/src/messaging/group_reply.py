"""群聊智能回复决策 Mixin（关键词 / 启发式 / 轻量 LLM 相关性判定 / 概率兜底）。"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING
from uuid import UUID

from structlog import get_logger

from src.messaging.reply_utils import (
    GROUP_REPLY_EMOTION_PROBABILITY,
    GROUP_REPLY_GREETING_PROBABILITY,
    GROUP_REPLY_LLM_NO_FALLBACK,
    GROUP_REPLY_PROBABILITY_CAP,
    _match_greeting_keyword,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from src.db.repositories import CharacterRepository
    from src.llm import LLMClient, PromptTemplates

logger = get_logger(__name__)

# 匹配 [CQ:xxx,...] 码（OneBot 图片/表情/at 等）
_CQ_CODE_PATTERN = re.compile(r"\[CQ:[^\]]+\]")


class GroupReplyMixin:
    """为 MessageService 提供非 @ 群聊消息的四层选择性回复决策。"""

    session: AsyncSession
    llm: LLMClient
    prompts: PromptTemplates
    character_repo: CharacterRepository

    async def should_reply_in_group(
        self,
        character_id: UUID,
        character_name: str,
        message: str,
        sender_user_id: str,
    ) -> tuple[bool, str]:
        """判断角色是否应回复该条群聊非 @ 消息（LLM 判定失败时 fail-closed 保持沉默）。"""
        import src.messaging.service as service_mod

        del sender_user_id
        if not message or not message.strip():
            return False, "empty_message"

        # 清理 CQ 码（图片/表情/at 等），避免 URL 中的 ? 误判为疑问句
        raw_text = message.strip()
        text = _CQ_CODE_PATTERN.sub("", raw_text).strip()
        if not text:
            text = raw_text

        roll = service_mod._probability_roll

        # 1. 关键词命中：包含角色名直接回复；问候语按概率回复
        if character_name and character_name in text:
            return True, "name_mentioned"

        greeting_hit = _match_greeting_keyword(text)
        if greeting_hit is not None:
            if roll(GROUP_REPLY_GREETING_PROBABILITY):
                return True, f"greeting:{greeting_hit}"
            return False, f"greeting_skip_probability:{greeting_hit}"

        # 2. 启发式规则：疑问句 / 强情绪表达
        if "?" in text or "？" in text or text.endswith("吗") or text.endswith("呢"):
            if roll(GROUP_REPLY_PROBABILITY_CAP):
                return True, "question_heuristic"
            return False, "question_skip_probability"

        if "！" in text or "!" in text or "[CQ:face" in raw_text:
            if roll(GROUP_REPLY_EMOTION_PROBABILITY):
                return True, "emotion_heuristic"
            return False, "emotion_skip_probability"

        # 3. 轻量 LLM 相关性判定（读取档案后立即提交释放连接，不在事务内等待 LLM RTT）
        try:
            character_data = await self.character_repo.get_by_id(character_id)
            if character_data is None:
                return False, "character_not_found"

            if self.session is not None and hasattr(self.session, "commit"):
                await self.session.commit()

            personality = (character_data.traits or {}).get("personality", [])
            personality_text = "、".join(personality) if isinstance(personality, list) else str(personality)

            judge_prompt = self.prompts.render(
                "group_reply",
                character_name=character_name,
                personality=personality_text,
                backstory=character_data.backstory or "（无）",
                message=text,
            )

            judge_schema = {
                "type": "object",
                "properties": {
                    "should_reply": {"type": "boolean"},
                    "reason": {"type": "string"},
                },
                "required": ["should_reply", "reason"],
            }
            try:
                result = await self.llm.structured_output(judge_prompt, schema=judge_schema, model="utility")
            except TypeError:
                result = await self.llm.structured_output(judge_prompt, schema=judge_schema)

            should = bool(result.get("should_reply", False))
            reason = result.get("reason", "llm_judgment")

            if should:
                return True, f"llm:{reason}"

            # 4. 概率兜底：LLM 判定不回复时保留小概率主动参与
            if roll(GROUP_REPLY_LLM_NO_FALLBACK):
                return True, f"random_fallback:{reason}"

            return False, f"llm_no:{reason}"

        except Exception as e:
            logger.warning(
                "group_reply_judge_failed",
                character_id=str(character_id),
                error=str(e),
                error_type=type(e).__name__,
            )
            return False, f"llm_judge_error:{type(e).__name__}"
