"""OneBot v11/v12 纯协议解析、键构造、CQ 码出站净化与多段拆分（自 onebot.py 抽离）。"""

from __future__ import annotations

import re
from typing import Any
from uuid import UUID

# 多段回复：每段最大长度（避免单条过长被截断）
MAX_SEGMENT_LENGTH = 500

# 匹配 [CQ:at,qq=123456] 或 [CQ:at,qq=123456,name=xxx] 格式
_CQ_AT_PATTERN = re.compile(r"\[CQ:at,qq=(\d+)[^\]]*\]")

# 出站媒体直链（生成→QQ 链路）：仅 http(s) 且排除逗号/引号/括号，防止 CQ 码参数注入
_IMAGE_URL_RE = re.compile(
    r"https?://[^\s\],\"']+?\.(?:png|jpe?g|gif|webp)(?:\?[^\s\],\"']*)?",
    re.IGNORECASE,
)
_VIDEO_URL_RE = re.compile(
    r"https?://[^\s\],\"']+?\.(?:mp4|mov|webm|avi|mkv|flv|m3u8)(?:\?[^\s\],\"']*)?",
    re.IGNORECASE,
)
# 其余全部 CQ 码一律剥离——防止提示注入伪造 at/reply/JSON 等动作
_CQ_CODE_RE = re.compile(r"\[CQ:[^\]]*\]")


def _reply_dedup_key(self_id: str | None, character_id: UUID, message_id: str) -> str:
    """回复去重键：按 (self_id, character_id, message_id) 分桶，多实例/多角色互不压制。"""
    return f"onebot:msg:{self_id or ''}:{character_id}:{message_id}"


def _dispatch_chat_key(event: dict[str, Any]) -> str:
    """派发排序键：与入站限流键同构（群按 group_id，私聊按 user_id）。"""
    detail_type = event.get("detail_type") or event.get("message_type")
    group_id = event.get("group_id")
    user_id = event.get("user_id")
    kind, cid = ("g", group_id) if detail_type == "group" and group_id is not None else ("u", user_id)
    return f"{kind}:{cid}"


def _parse_action_response(data: dict[str, Any]) -> dict[str, Any] | None:
    """识别并归一化 OneBot v11/v12 action 响应帧；非响应帧返回 None。"""
    if "post_type" in data or "type" in data:
        return None
    if "retcode" not in data or "status" not in data:
        return None

    retcode = data["retcode"]
    status = str(data["status"]).lower()
    ok = retcode in (0, 1) and status != "failed"
    return {
        "ok": ok,
        "status": status,
        "retcode": retcode,
        "echo": data.get("echo"),
    }


def _extract_text(event: dict[str, Any]) -> str:
    """从 OneBot v11/v12 消息事件中提取纯文本，非文本媒体段保留占位符。"""
    raw_message = event.get("raw_message")
    if isinstance(raw_message, str) and raw_message.strip():
        return raw_message.strip()

    message = event.get("message")
    if isinstance(message, list):
        parts: list[str] = []
        for seg in message:
            if not isinstance(seg, dict):
                continue
            seg_type = seg.get("type")
            data = seg.get("data") or {}
            if seg_type == "text":
                text = data.get("text", "")
                if isinstance(text, str):
                    parts.append(text)
            elif seg_type in ("image", "voice", "record", "video", "file"):
                label = {"voice": "语音", "record": "语音"}.get(seg_type, seg_type)
                parts.append(f"[{label}]")
        return "".join(parts).strip()

    return ""


def _is_mentioned_self(event: dict[str, Any], self_id: str | None) -> bool:
    """检测群聊消息是否 @ 了机器人（to_me / at 段 / [CQ:at] 码）。"""
    if event.get("to_me") is True:
        return True
    if self_id is None:
        return False

    self_id_str = str(self_id)
    message = event.get("message")
    if isinstance(message, list):
        for seg in message:
            if isinstance(seg, dict) and seg.get("type") == "at":
                data = seg.get("data") or {}
                if str(data.get("qq", "")) == self_id_str:
                    return True

    raw_message = event.get("raw_message")
    if isinstance(raw_message, str):
        for match in _CQ_AT_PATTERN.finditer(raw_message):
            if match.group(1) == self_id_str:
                return True

    return False


def _strip_at_prefix(event: dict[str, Any], self_id: str | None, text: str) -> str:
    """移除消息中的 @机器人 前缀，保留实际内容。"""
    if not self_id:
        return text

    self_id_str = str(self_id)

    def _replace_at(m: re.Match[str]) -> str:
        return "" if m.group(1) == self_id_str else m.group(0)

    cleaned = _CQ_AT_PATTERN.sub(_replace_at, text)

    message = event.get("message")
    if isinstance(message, list):
        parts: list[str] = []
        for seg in message:
            if isinstance(seg, dict):
                if seg.get("type") == "at":
                    data = seg.get("data") or {}
                    if str(data.get("qq", "")) == self_id_str:
                        continue
                    parts.append(f"@{data.get('qq', '')}")
                elif seg.get("type") == "text":
                    data = seg.get("data") or {}
                    t = data.get("text", "")
                    if isinstance(t, str):
                        parts.append(t)
        cleaned = "".join(parts).strip()

    return cleaned.strip()


def sanitize_outbound_qq_text(text: str) -> str:
    """出站消息净化：先剥离全部 CQ 码防注入，再将正文合法去重媒体直链转为 [CQ:image]/[CQ:video]。"""
    cleaned = _CQ_CODE_RE.sub("", text)
    images = list(dict.fromkeys(_IMAGE_URL_RE.findall(cleaned)))
    videos = list(dict.fromkeys(_VIDEO_URL_RE.findall(cleaned)))
    cleaned = cleaned.strip()
    cq_suffix = "\n".join([f"[CQ:image,file={u}]" for u in images] + [f"[CQ:video,file={u}]" for u in videos])
    if cq_suffix:
        cleaned = (cleaned + "\n" if cleaned else "") + cq_suffix
    return cleaned


def _split_message(text: str) -> list[str]:
    """将长回复按段落/行拆分为多段消息（单段上限 MAX_SEGMENT_LENGTH）。"""
    if not text:
        return []
    text = text.strip()
    if not text:
        return []
    if len(text) <= MAX_SEGMENT_LENGTH and "\n\n" not in text:
        return [text]

    segments: list[str] = []
    paragraphs = re.split(r"\n\s*\n", text)
    for para in paragraphs:
        para = para.strip()
        if not para:
            continue
        if len(para) > MAX_SEGMENT_LENGTH:
            lines = para.split("\n")
            buf = ""
            for line in lines:
                line = line.strip()
                if not line:
                    continue
                while len(line) > MAX_SEGMENT_LENGTH:
                    if buf:
                        segments.append(buf)
                        buf = ""
                    segments.append(line[:MAX_SEGMENT_LENGTH])
                    line = line[MAX_SEGMENT_LENGTH:]
                if buf and len(buf) + len(line) + 1 <= MAX_SEGMENT_LENGTH:
                    buf += "\n" + line
                else:
                    if buf:
                        segments.append(buf)
                    buf = line
            if buf:
                segments.append(buf)
        else:
            segments.append(para)

    return [s for s in segments if s.strip()]
