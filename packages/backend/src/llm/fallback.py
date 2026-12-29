"""多模型源池：持久化 AsyncOpenAI 连接复用 + 按序切换 + 失败冷却。

配置格式（LLM_FALLBACK_SOURCES JSON 数组）：
    [{"api_key": "sk-x", "base_url": "https://a.com/v1", "model": "optional-model"}]
"""

from __future__ import annotations

import inspect
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from openai import AsyncOpenAI
from structlog import get_logger

from src.config import settings

logger = get_logger(__name__)

SOURCE_FAILURE_COOLDOWN_SECONDS = 5 * 60


class NonRetryableSourceError(RuntimeError):
    """流式输出已向调用方吐出部分内容后的中途异常：记源失败并立即上抛，禁止切备源拼接半截回复。"""

    def __init__(self, cause: Exception) -> None:
        super().__init__(str(cause))
        self.cause = cause


class OutputFormatError(RuntimeError):
    """上游返回 HTTP 200 但输出不满足 JSON/Schema 契约：不将健康源打入 5 分钟冷却，交由调用方重试。"""


@dataclass(frozen=True)
class ModelSource:
    """单个 OpenAI 兼容模型源配置。"""

    api_key: str
    base_url: str
    model: str


class _SourceState:
    """单源冷却状态；failed_at 为 None 表示从未失败。"""

    __slots__ = ("failed_at",)

    def __init__(self) -> None:
        self.failed_at: float | None = None

    @property
    def cooling(self) -> bool:
        return self.failed_at is not None and (time.monotonic() - self.failed_at) < SOURCE_FAILURE_COOLDOWN_SECONDS

    def mark_failed(self) -> None:
        self.failed_at = time.monotonic()


class ModelSourcePool:
    """多模型源池：按源懒创建并复用持久化 AsyncOpenAI 客户端，支持失败冷却与按序切换。"""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        model: str,
        fallback_sources: str | None = None,
    ) -> None:
        primary = ModelSource(api_key=api_key, base_url=base_url, model=model)
        self._sources: list[ModelSource] = [primary]
        self._states: list[_SourceState] = [_SourceState()]
        raw_fallbacks = settings.llm_fallback_sources if fallback_sources is None else fallback_sources
        for raw in self._parse_fallbacks(raw_fallbacks):
            self._sources.append(
                ModelSource(
                    api_key=raw["api_key"],
                    base_url=raw["base_url"],
                    model=raw.get("model") or model,
                )
            )
            self._states.append(_SourceState())
        self._clients: list[AsyncOpenAI | None] = [None] * len(self._sources)

    @staticmethod
    def _parse_fallbacks(raw: str) -> list[dict[str, Any]]:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("llm_fallback_sources_invalid_json")
            return []
        if not isinstance(parsed, list):
            logger.warning("llm_fallback_sources_not_a_list")
            return []
        valid: list[dict[str, Any]] = []
        for item in parsed:
            if isinstance(item, dict) and item.get("api_key") and item.get("base_url"):
                valid.append(item)
            else:
                logger.warning("llm_fallback_source_entry_invalid", keys=list(item) if isinstance(item, dict) else None)
        return valid

    def __len__(self) -> int:
        return len(self._sources)

    def source(self, index: int) -> ModelSource:
        """返回指定索引的模型源元数据。"""
        return self._sources[index]

    def ordered_candidates(self) -> list[int]:
        """健康源按配置顺序在前，冷却中源排末尾兜底。"""
        healthy = [i for i, st in enumerate(self._states) if not st.cooling]
        cooling = [i for i, st in enumerate(self._states) if st.cooling]
        return healthy + cooling

    def get_client(self, index: int) -> AsyncOpenAI:
        """获取或懒创建指定源的持久化 AsyncOpenAI 客户端，复用底层 HTTP 连接池。"""
        client = self._clients[index]
        if client is None:
            src = self._sources[index]
            client = AsyncOpenAI(
                api_key=src.api_key,
                base_url=src.base_url,
                timeout=float(settings.llm_timeout),
                max_retries=settings.llm_max_retries,
            )
            self._clients[index] = client
        return client

    def mark_success(self, index: int) -> None:
        self._states[index].failed_at = None

    def mark_failure(self, index: int) -> None:
        self._states[index].mark_failed()
        logger.warning(
            "llm_source_cooldown_started",
            source_index=index,
            base_url=self._sources[index].base_url,
            cooldown_seconds=SOURCE_FAILURE_COOLDOWN_SECONDS,
        )

    async def close(self) -> None:
        """关闭池内所有已创建的 HTTP 连接池。"""
        for i, client in enumerate(self._clients):
            if client is not None:
                await client.close()
                self._clients[i] = None


def _accepts_two_args(fn: Any) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    positional = [
        p
        for p in sig.parameters.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    return len(positional) >= 2


async def invoke_with_fallback[T](
    pool: ModelSourcePool,
    run: Callable[..., Awaitable[T]],
) -> tuple[T, int]:
    """按候选顺序调用 run(client) 或 run(client, source)，失败切换下一源。"""
    pass_source = _accepts_two_args(run)
    last_error: Exception | None = None

    for index in pool.ordered_candidates():
        client = pool.get_client(index)
        src = pool.source(index)
        try:
            result = await (run(client, src) if pass_source else run(client))
        except OutputFormatError:
            # 协议与连通性均健康，仅单次生成格式偏差：不拉黑源，立即交外层重试
            raise
        except NonRetryableSourceError as non_retryable:
            pool.mark_failure(index)
            raise non_retryable.cause from non_retryable
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            pool.mark_failure(index)
            continue
        pool.mark_success(index)
        return result, index

    if last_error is not None:
        raise last_error
    raise RuntimeError("No LLM model sources available")
