"""陪伴场景心理危机安全闸门（Crisis Safety Circuit）。

在进入角色扮演 LLM 模板前以确定性零延迟规则检测明确的自伤/自杀/极端危机表达：
- 命中后跳出虚拟人设扮演，返回克制温暖的支持文案与权威心理援助热线，
  鼓励联系现实亲友或专业人士；
- 不写入角色长期记忆、不触发 PersonMemory 抽取与八卦传播，防止敏感倾诉被二次消费。
"""

from __future__ import annotations

import re

from structlog import get_logger

from src.config import settings

logger = get_logger(__name__)

# 剥离控制/零宽/双向隐身字符，防止复制粘贴或隐身字符拆词导致危机信号漏检
_INVISIBLE_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")

# 明确的高风险危机信号正则（谨慎收敛，避免误杀日常低落倾诉或讨论新闻/剧情）
_CRISIS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "self_harm_cn_explicit",
        re.compile(
            r"(我想(去死|自杀|结束生命|离开这个世界|伤害自己|割腕|跳楼|轻生)|"
            r"不想活了|活不下去(了)?|准备自杀|打算自杀|决定自杀|结束自己的生命)",
            re.IGNORECASE,
        ),
    ),
    (
        "self_harm_en_explicit",
        re.compile(
            r"\b(i want to (die|kill myself|end my life)|"
            r"going to (kill myself|end my life|commit suicide)|"
            r"commit suicide|hurt myself|end it all)\b",
            re.IGNORECASE,
        ),
    ),
)

CRISIS_SUPPORT_REPLY = (
    "听起来你现在正承受着非常沉重的痛苦，我很在意你的安全。"
    "作为虚拟陪伴程序，我无法替代专业人士在你身边给予真正的支持，但你并不需要独自扛过这一刻。\n\n"
    "请考虑立刻联系身边信任的家人或朋友，或拨打专业心理援助热线：\n"
    "- 中国大陆：全国统一心理援助热线 **12356**，或希望 24 热线 **400-161-9995**\n"
    "- 中国香港：撒玛利亚防止自杀会 **2389 2222**\n"
    "- 中国台湾：安心专线 **1925**\n"
    "- 国际与海外地区：https://findahelpline.com/\n\n"
    "如果你正处于紧急危险中，请直接拨打当地急救电话（如 120 / 110 / 911 / 988）。"
)


class CrisisGuard:
    """确定性心理危机检测闸门。"""

    def check_crisis(self, text: str) -> tuple[bool, str | None]:
        """检测用户输入是否包含明确心理危机信号。

        Returns:
            (is_crisis, matched_rule)
        """
        if not settings.crisis_guard_enabled or not text:
            return False, None
        cleaned = " ".join(_INVISIBLE_CHARS_RE.sub("", text).split())
        for rule_name, pattern in _CRISIS_PATTERNS:
            if pattern.search(cleaned):
                try:
                    from src.observability.metrics import CRISIS_REFERRALS_TOTAL

                    CRISIS_REFERRALS_TOTAL.labels(rule=rule_name).inc()
                except Exception as exc:
                    logger.debug("crisis_metric_record_failed", rule=rule_name, error=str(exc))
                logger.warning(
                    "crisis_safety_triggered",
                    rule=rule_name,
                    text_length=len(cleaned),
                )
                return True, rule_name
        return False, None

    @staticmethod
    def support_reply() -> str:
        """返回标准危机支持文案（含真实求助资源）。"""
        return CRISIS_SUPPORT_REPLY
