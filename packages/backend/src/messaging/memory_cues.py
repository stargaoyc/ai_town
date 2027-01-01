"""对话回复「回忆线索」轻量提炼模块。

从本轮注入的用户记忆与小镇经历上下文中筛选与回复正文高度相关的实词片段，
作为气泡微标签回传前端以增强记忆可感知性。
"""

from __future__ import annotations

import re
from typing import Any

# 回忆线索停用二元组：过滤中文高频虚词与寒暄词，避免误触发伪回忆标签
_MEMORY_CUE_STOP_BIGRAMS: frozenset[str] = frozenset(
    {
        "今天",
        "昨天",
        "明天",
        "最近",
        "现在",
        "觉得",
        "喜欢",
        "时候",
        "一下",
        "一个",
        "我们",
        "你们",
        "他们",
        "可以",
        "但是",
        "因为",
        "所以",
        "如果",
        "已经",
        "没有",
        "什么",
        "怎么",
        "这个",
        "那个",
        "这里",
        "那里",
        "用户",
        "比较",
        "非常",
        "有点",
        "经常",
        "一般",
        "好像",
        "就是",
        "还是",
        "然后",
        "虽然",
        "不是",
        "都是",
        "自己",
        "一起",
        "时间",
        "事情",
        "一直",
        "很多",
        "应该",
        "需要",
        "知道",
        "看到",
        "听到",
        "希望",
        "感觉",
    }
)
_MEMORY_CUE_NON_WORD_RE = re.compile(r"[^\w\u4e00-\u9fff]")
_MEMORY_CUE_TAG_RE = re.compile(r"</?(?:user_fact|hearsay)>", re.IGNORECASE)
_MEMORY_CUE_TIME_PREFIX_RE = re.compile(r"^\[\d{2,4}-\d{2}(?:-\d{2}|\s+\d{2}:\d{2})\]\s*")


def meaningful_bigrams(text: str) -> set[str]:
    """提取去除停用词后的有效字符二元组集合。"""
    compact = _MEMORY_CUE_NON_WORD_RE.sub("", text.strip().lower())
    if len(compact) < 2:
        return set()
    return {gram for i in range(len(compact) - 1) if (gram := compact[i : i + 2]) not in _MEMORY_CUE_STOP_BIGRAMS}


def extract_memory_cues(context: dict[str, Any], reply_text: str, *, max_cues: int = 2) -> list[str]:
    """从对话上下文提炼与本轮回复高度相关的回忆线索（要求至少命中 2 个实词二元组）。"""
    if not context or not reply_text:
        return []
    reply_grams = meaningful_bigrams(reply_text)
    if len(reply_grams) < 2:
        return []
    candidates: list[tuple[float, str]] = []

    def _collect_lines(raw_text: Any, prefix: str) -> None:
        if not isinstance(raw_text, str):
            return
        for line in raw_text.splitlines():
            cleaned = line.strip().lstrip("-• ").strip()
            if (
                not cleaned
                or cleaned.startswith("（")
                or cleaned.startswith("[亲近度阶段]")
                or cleaned in ("暂无", "（暂无近期经历）")
            ):
                continue
            if len(cleaned) < 4:
                continue
            # 剔除时间前缀、待确认后缀与隔离 XML 标签，避免日期数字稀释重叠度
            cleaned = _MEMORY_CUE_TIME_PREFIX_RE.sub("", cleaned)
            cleaned = _MEMORY_CUE_TAG_RE.sub("", cleaned).replace("（近期情绪推测，待确认）", "").strip()
            # 过滤历史遗留的工程态 `[工具调用]` 原始字典记录，避免内部字段泄漏到对话回忆标签
            if cleaned.startswith("[工具调用]") or "{'items':" in cleaned or "': {" in cleaned:
                continue
            if len(cleaned) < 4:
                continue
            grams = meaningful_bigrams(cleaned)
            if len(grams) < 2:
                continue
            shared = grams & reply_grams
            overlap = len(shared) / len(grams)
            if len(shared) >= 2 and overlap >= 0.14:
                candidates.append((overlap, f"{prefix}{cleaned[:42]}"))

    _collect_lines(context.get("person_memory"), "记得关于你：")
    _collect_lines(context.get("recent_experiences"), "想起小镇经历：")
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    seen: set[str] = set()
    cues: list[str] = []
    for _score, cue in candidates:
        if cue not in seen:
            seen.add(cue)
            cues.append(cue)
        if len(cues) >= max_cues:
            break
    return cues
