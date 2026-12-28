"""记忆准入控制与来源信任分级（Memory Admission Control）。

防线职责：
1. 为每条写入记忆绑定显式来源信任等级（TrustLevel），隔离高可信观察与低可信传闻/用户声称；
2. 写前检测间接/延迟提示注入（Delayed Memory Poisoning），阻止指令型载荷混入长期记忆并在后续召回期污染 Prompt；
3. 清理可能伪造内部上下文边界的定界符标签。
"""

from __future__ import annotations

import re
from enum import StrEnum

from structlog import get_logger

from src.config import settings
from src.security.prompt_guard import _CONTROL_CHARS_RE, PromptGuard

logger = get_logger(__name__)

_guard = PromptGuard()

# 剥离可能伪造 Prompt 内部边界的定界符
_DELIMITER_RE = re.compile(
    r"\[/?USER_MESSAGE_(?:START|END)\]|</?(?:observation|system|assistant|tool_call|hearsay|user_fact)>",
    re.IGNORECASE,
)


class TrustLevel(StrEnum):
    """记忆来源可信度分级（含用户侧置信度状态）。"""

    SYSTEM_VERIFIED = "system_verified"
    AGENT_OBSERVED = "agent_observed"
    USER_CONFIRMED = "user_confirmed"
    USER_CLAIMED = "user_claimed"
    USER_TENTATIVE = "user_tentative"
    GOSSIP_HEARSAY = "gossip_hearsay"


# 情绪化/气话/推测性短语信号：首次出现标为 user_tentative，避免一时情绪覆盖稳定长期偏好
_TENTATIVE_SIGNALS_RE = re.compile(
    r"(再也不|讨厌死了|算了不想|以后都不|可能吧|大概吧|随便啦|气死了|烦死了)",
    re.IGNORECASE,
)


def classify_user_fact_trust(fact: str, *, raw_user_message: str = "") -> str:
    """判定单条用户事实的初始置信度分级（user_tentative vs user_claimed）。"""
    sample = f"{fact} {raw_user_message}".strip()
    if sample and _TENTATIVE_SIGNALS_RE.search(sample):
        return TrustLevel.USER_TENTATIVE.value
    return TrustLevel.USER_CLAIMED.value


def infer_episode_trust_level(source_type: str) -> str:
    """根据 MemoryEpisode.source_type 推导默认信任等级。"""
    mapping = {
        "system": TrustLevel.SYSTEM_VERIFIED.value,
        "action": TrustLevel.AGENT_OBSERVED.value,
        "archive": TrustLevel.AGENT_OBSERVED.value,
        "reflection": TrustLevel.AGENT_OBSERVED.value,
        "tool": TrustLevel.AGENT_OBSERVED.value,
        "conversation": TrustLevel.USER_CLAIMED.value,
        "gossip": TrustLevel.GOSSIP_HEARSAY.value,
    }
    return mapping.get((source_type or "").strip().lower(), TrustLevel.AGENT_OBSERVED.value)


def sanitize_memory_text(content: str) -> str:
    """先剥离控制/零宽/双向排版字符再移除内部边界标签，阻断零宽拆词绕过定界符过滤。"""
    cleaned = _CONTROL_CHARS_RE.sub("", content or "")
    cleaned = _DELIMITER_RE.sub("", cleaned)
    return " ".join(cleaned.split()).strip()


def admit_memory_text(content: str, *, trust_level: str) -> tuple[bool, str, str | None]:
    """记忆写前准入校验。

    Args:
        content: 待写入的记忆正文
        trust_level: 来源信任等级

    Returns:
        (admitted, cleaned_content, rejected_reason)
    """
    cleaned = sanitize_memory_text(content)
    if not cleaned:
        return False, "", "empty_content"

    if not settings.memory_admission_guard_enabled:
        return True, cleaned, None

    if trust_level == TrustLevel.SYSTEM_VERIFIED.value:
        return True, cleaned, None

    is_safe, pattern = _guard.check_injection(cleaned)
    if not is_safe:
        from src.observability.metrics import MEMORY_ADMISSION_REJECTED_TOTAL

        MEMORY_ADMISSION_REJECTED_TOTAL.labels(trust_level=trust_level, reason=pattern or "injection").inc()
        logger.warning(
            "memory_admission_rejected",
            trust_level=trust_level,
            pattern=pattern,
            preview=cleaned[:80],
        )
        return False, cleaned, pattern or "injection"

    return True, cleaned, None
