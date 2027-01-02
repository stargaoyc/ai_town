"""LLM 定价、预算归属上下文、用量解析与离线模拟载荷。"""

from __future__ import annotations

import hashlib
import json
import math
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from structlog import get_logger

from src.config import settings

logger = get_logger(__name__)

# 预算归属与在途预留上下文（跨 await 传播，任务间隔离）
_cost_scope_character: ContextVar[str | None] = ContextVar("cost_scope_character", default=None)
_cost_scope_user: ContextVar[str | None] = ContextVar("cost_scope_user", default=None)
# (预留金额, 绑定 UTC 日期键)，确保跨零点结算/释放回写同一日期键
_cost_reserved: ContextVar[tuple[float, str | None]] = ContextVar("cost_reserved", default=(0.0, None))


def bind_cost_scope(*, character_id: str | None = None, user_id: str | None = None) -> None:
    """绑定预算归属：用户触发的对话优先计入用户配额，后台路径计入角色配额。"""
    _cost_scope_character.set(character_id)
    _cost_scope_user.set(user_id)


def clear_cost_scope() -> None:
    """解除当前任务的预算归属绑定。"""
    _cost_scope_character.set(None)
    _cost_scope_user.set(None)
    _cost_reserved.set((0.0, None))


def _current_cost_scope() -> tuple[str | None, str | None]:
    """返回当前调用的分域归属 ``(scope, identifier)``；无归属时为 (None, None)。"""
    user_id = _cost_scope_user.get()
    if user_id:
        return "user", user_id
    character_id = _cost_scope_character.get()
    if character_id:
        return "char", character_id
    return None, None


@lru_cache(maxsize=16)
def _parse_model_prices(raw: str) -> dict[str, dict[str, float]]:
    """解析按模型单价表（USD / 1M tokens）；非法 JSON 或结构不符的条目跳过。"""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        logger.warning("llm_model_prices_parse_failed", hint='应为 {"model": {"input": x, "output": y}}')
        return {}
    if not isinstance(data, dict):
        logger.warning("llm_model_prices_parse_failed", hint="顶层必须是对象")
        return {}
    prices: dict[str, dict[str, float]] = {}
    for model, entry in data.items():
        if not isinstance(entry, dict) or "input" not in entry or "output" not in entry:
            continue
        try:
            prices[model] = {"input": float(entry["input"]), "output": float(entry["output"])}
        except (TypeError, ValueError):
            continue
    return prices


def get_model_price(model: str | None) -> tuple[float, float]:
    """返回模型的 (input, output) 单价（USD / token）。"""
    if model:
        entry = _parse_model_prices(settings.llm_model_prices).get(model)
        if entry:
            return entry["input"] / 1_000_000, entry["output"] / 1_000_000
    return (
        settings.llm_price_input_per_mtoken / 1_000_000,
        settings.llm_price_output_per_mtoken / 1_000_000,
    )


def estimate_cost(prompt_tokens: int, completion_tokens: int, model: str | None = None) -> float:
    """按统一单价表计算单次调用费用（USD）。"""
    input_price, output_price = get_model_price(model)
    return prompt_tokens * input_price + completion_tokens * output_price


@dataclass(frozen=True)
class LLMUsage:
    """单次 LLM 调用的真实用量（来自 response_metadata，非估算）。"""

    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cost: float
    cached_tokens: int = 0


EMPTY_USAGE = LLMUsage(prompt_tokens=0, completion_tokens=0, total_tokens=0, cost=0.0, cached_tokens=0)


def _strip_json_fences(raw: str) -> str:
    """去除可能包裹 JSON 的 Markdown 代码块围栏。"""
    text = raw.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


def _extract_openai_usage(response: Any, model: str) -> tuple[int, int, int, int, float]:
    """从 OpenAI ChatCompletion 响应提取 (prompt, completion, total, cached, cost)。"""
    usage = getattr(response, "usage", None)
    prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0) if usage is not None else 0
    completion_tokens = int(getattr(usage, "completion_tokens", 0) or 0) if usage is not None else 0
    total_tokens = int(getattr(usage, "total_tokens", 0) or (prompt_tokens + completion_tokens)) if usage else 0
    details = getattr(usage, "prompt_tokens_details", None) if usage is not None else None
    cached_tokens = int(getattr(details, "cached_tokens", 0) or 0) if details is not None else 0
    cost = estimate_cost(prompt_tokens, completion_tokens, model=model)
    return prompt_tokens, completion_tokens, total_tokens, cached_tokens, cost


def build_mock_embedding(text: str) -> list[float]:
    """生成确定性归一化模拟向量，供 LLM_MOCK_ENABLED=true 离线演示使用。"""
    dim = max(1, settings.embedding_dim)
    seed = hashlib.blake2b(text.encode("utf-8"), digest_size=32).digest()
    raw = [((seed[i % len(seed)] / 255.0) * 2.0 - 1.0) for i in range(dim)]
    norm = math.sqrt(sum(v * v for v in raw)) or 1.0
    return [v / norm for v in raw]


def build_mock_structured_payload(schema: dict[str, Any]) -> dict[str, Any]:
    """按 JSON Schema 构造最小合法模拟输出，覆盖决策/反思/计划/群聊判定场景。"""
    props = schema.get("properties", {})
    if "action" in props and "reason" in props:
        return {
            "action": "wait",
            "reason": "今天小镇很安静，先观察一下周围",
            "params": {},
            "duration": 10,
            "proactiveShareIntent": False,
            "planChanges": [],
            "createPlanChanges": [],
        }
    if "should_reply" in props:
        return {"should_reply": False, "reason": "mock_skip"}
    if "reflections" in props:
        return {"reflections": []}
    if "metas" in props:
        return {"metas": []}
    if "plans" in props:
        return {"plans": [{"title": "去咖啡店坐一会儿", "description": "放松并观察小镇日常", "reason": "保持节奏"}]}
    if "title" in props and "content" in props and "mood" in props:
        return {"title": "平静的一天", "content": "今天在小镇里度过了轻松的时光。", "mood": "calm"}
    if "delta_a" in props or "delta_b" in props:
        return {
            "delta_a": 2,
            "delta_b": 2,
            "reason": "轻松愉快的交流",
            "note_a": "聊得很投机",
            "note_b": "相处起来很轻松",
        }
    if "delta" in props:
        return {"delta": 2, "reason": "轻松愉快的交流"}
    out: dict[str, Any] = {}
    for key, spec in props.items():
        t = spec.get("type", "string")
        out[key] = {"string": "mock", "integer": 0, "number": 0.0, "boolean": False, "array": [], "object": {}}.get(
            t, "mock"
        )
    return out
