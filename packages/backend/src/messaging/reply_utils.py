"""消息回复纯函数与流式提取工具（从 messaging/service.py 抽离）。"""

from __future__ import annotations

import json
import random
import re

from structlog import get_logger

logger = get_logger(__name__)

# 默认错误回复（LLM 失败时返回，避免用户会话阻塞）
DEFAULT_ERROR_REPLY = "（角色陷入了沉思，未能给出回复，请稍后再试）"

# LLM 输出无法解析出 response 字段时的兜底回复
REPLY_EXTRACTION_FALLBACK = "（未能完全理解，换个说法试试）"


class JsonFieldStreamExtractor:
    """增量提取流式 JSON 中指定字符串字段的纯文本增量。"""

    def __init__(self, field: str = "response") -> None:
        self._field_pattern = re.compile(rf'"{re.escape(field)}"\s*[:：]\s*"')
        self._header_buf = ""
        self._state: str = "seeking"  # seeking | reading | done
        self._escape = False
        self._unicode_buf: str | None = None
        self._pending_high_surrogate: int | None = None

    def feed(self, chunk: str) -> str:
        """喂入一段原始 token，返回本段解码出的纯文本增量（无新增则返回空串）。"""
        if not chunk or self._state == "done":
            return ""

        if self._state == "seeking":
            self._header_buf += chunk
            match = self._field_pattern.search(self._header_buf)
            if match is None:
                return ""
            self._state = "reading"
            remainder = self._header_buf[match.end() :]
            self._header_buf = ""
            return self._consume_value(remainder)

        return self._consume_value(chunk)

    def _consume_value(self, text: str) -> str:
        out: list[str] = []

        def _flush_pending_surrogate() -> None:
            # 孤立高代理绝不原样吐出，避免 UTF-8 序列化抛 UnicodeEncodeError
            if self._pending_high_surrogate is not None:
                out.append("\ufffd")
                self._pending_high_surrogate = None

        for ch in text:
            if self._state == "done":
                break
            if self._unicode_buf is not None:
                self._unicode_buf += ch
                if len(self._unicode_buf) == 4:
                    try:
                        codepoint = int(self._unicode_buf, 16)
                    except ValueError:
                        _flush_pending_surrogate()
                        out.append("\\u" + self._unicode_buf)
                    else:
                        if 0xD800 <= codepoint <= 0xDBFF:
                            _flush_pending_surrogate()
                            self._pending_high_surrogate = codepoint
                        elif 0xDC00 <= codepoint <= 0xDFFF:
                            if self._pending_high_surrogate is not None:
                                combined = 0x10000 + (
                                    ((self._pending_high_surrogate - 0xD800) << 10) | (codepoint - 0xDC00)
                                )
                                out.append(chr(combined))
                                self._pending_high_surrogate = None
                            else:
                                out.append("\ufffd")
                        else:
                            _flush_pending_surrogate()
                            out.append(chr(codepoint))
                    self._unicode_buf = None
                continue
            if self._escape:
                self._escape = False
                if ch == "u":
                    self._unicode_buf = ""
                    continue
                _flush_pending_surrogate()
                if ch == "n":
                    out.append("\n")
                elif ch == "r":
                    out.append("\r")
                elif ch == "t":
                    out.append("\t")
                else:
                    out.append(ch)
                continue
            if ch == "\\":
                self._escape = True
                continue
            _flush_pending_surrogate()
            if ch == '"':
                self._state = "done"
                break
            out.append(ch)
        return "".join(out)


# 出站回复泄露过滤：剥离内部 UUID、字段名、残留 JSON 键、AI 身份自曝与游戏化数值
_OUTBOUND_LEAK_PATTERNS: tuple[tuple[str, str], ...] = (
    ("uuid", r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"),
    ("field_name", r"\b(user_id|character_id|action_id|tick_id|conversation_id|episode_id)\b"),
    ("json_key", r'["\u201c](?:response|emotion|action)["\u201d]\s*[:：]'),
    ("persona_meta", r"(?:作为(?:一个|一名)?\s*)?(?:AI\s*(?:大?语言模型|助手|模型)|大?语言模型|人工智能模型)"),
    ("stat_value", r"(?:精力|体力|饱腹度|社交精力|手机电量|好感度)(?:值|是|为|[:：])?\s*\d+\s*/\s*100"),
)


def _filter_outbound_reply(text: str) -> str:
    """剥离出站回复中的内部标识与工程痕迹。"""
    cleaned = text
    for desc, pattern in _OUTBOUND_LEAK_PATTERNS:
        cleaned = re.sub(pattern, f"[{desc}]", cleaned, flags=re.IGNORECASE)
    return cleaned


# 群聊智能回复各分支的回复概率（互斥分支非叠加）
GROUP_REPLY_PROBABILITY_CAP = 0.7
GROUP_REPLY_EMOTION_PROBABILITY = 0.5
GROUP_REPLY_GREETING_PROBABILITY = 0.9
GROUP_REPLY_LLM_NO_FALLBACK = 0.15


def _probability_roll(p: float) -> bool:
    """统一概率闸门：所有随机回复分支必须经过此处，保证概率语义单一可审计。"""
    return random.random() < p


GREETING_KEYWORDS = frozenset(
    {
        "你好",
        "您好",
        "嗨",
        "哈喽",
        "hello",
        "hi",
        "hey",
        "早上好",
        "下午好",
        "晚上好",
        "早安",
        "晚安",
        "午安",
        "在吗",
        "在不在",
        "有人吗",
        "你好呀",
        "你好啊",
        "哈喽啊",
        "大家好",
    }
)


def _build_greeting_matchers() -> tuple[tuple[str, re.Pattern[str]], ...]:
    """问候关键词编译为匹配器：纯 ASCII 词用词边界，CJK 词用子串。"""
    return tuple(
        (
            keyword,
            re.compile(rf"\b{re.escape(keyword)}\b", re.IGNORECASE)
            if keyword.isascii()
            else re.compile(re.escape(keyword), re.IGNORECASE),
        )
        for keyword in sorted(GREETING_KEYWORDS)
    )


_GREETING_MATCHERS = _build_greeting_matchers()


def _match_greeting_keyword(text: str) -> str | None:
    """返回首个命中的问候关键词，未命中返回 None。"""
    for keyword, pattern in _GREETING_MATCHERS:
        if pattern.search(text):
            return keyword
    return None


def extract_chat_response(raw: str) -> str:
    """从 LLM 输出中提取回复文本（标准 JSON -> 正则容错 -> 固定兜底文案）。"""
    text = raw.strip()
    if text.startswith("```"):
        lines = text.split("\n")
        if lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()

    try:
        data = json.loads(text)
        if isinstance(data, dict):
            response = data.get("response")
            if isinstance(response, str) and response.strip():
                return response.strip()
    except (json.JSONDecodeError, TypeError):
        pass

    match = re.search(
        r'"response"\s*[:：]\s*"((?:[^"\\]|\\.)*)"',
        text,
        re.DOTALL,
    )
    if match:
        raw_captured = match.group(1)
        try:
            # 优先走标准 JSON 字符串解码，完整还原 \uXXXX、UTF-16 代理对、\t、\\ 等合法转义
            value = str(json.loads(f'"{raw_captured}"'))
        except (json.JSONDecodeError, ValueError):
            value = raw_captured.replace("\\n", "\n").replace("\\t", "\t").replace("\\'", "'").replace('\\"', '"')
        if value.strip():
            return value.strip()

    logger.warning(
        "chat_reply_extraction_failed",
        raw_length=len(text),
        raw_preview=text[:300],
    )
    return REPLY_EXTRACTION_FALLBACK
