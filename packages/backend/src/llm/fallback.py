"""Multi-source OpenAI-compatible model pool with persistent clients and failure cooldown."""

from __future__ import annotations

import inspect
import json
import time
from dataclasses import dataclass
from typing import Any

from openai import AsyncOpenAI
from structlog import get_logger

from src.config import settings

logger = get_logger(__name__)

SOURCE_FAILURE_COOLDOWN_SECONDS = 5 * 60


@dataclass(frozen=True)
class ModelSource:
    """An OpenAI-compatible provider endpoint."""

    api_key: str
    base_url: str
    model: str


class _SourceState:
    __slots__ = ("failed_at",)

    def __init__(self) -> None:
        self.failed_at: float | None = None

    @property
    def cooling(self) -> bool:
        return self.failed_at is not None and (time.monotonic() - self.failed_at) < SOURCE_FAILURE_COOLDOWN_SECONDS

    def mark_failed(self) -> None:
        self.failed_at = time.monotonic()


class ModelSourcePool:
    """Ordered provider pool with per-source persistent AsyncOpenAI clients and cooldown."""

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
        self._clients: dict[int, AsyncOpenAI] = {}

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
                logger.warning("llm_fallback_source_entry_invalid")
        return valid

    def __len__(self) -> int:
        return len(self._sources)

    def source_at(self, index: int) -> ModelSource:
        return self._sources[index]

    def ordered_candidates(self) -> list[int]:
        """Healthy sources first in configured order, cooling sources last as fallback."""
        healthy = [i for i, st in enumerate(self._states) if not st.cooling]
        cooling = [i for i, st in enumerate(self._states) if st.cooling]
        return healthy + cooling

    def get_openai_client(self, index: int) -> AsyncOpenAI:
        """Return a cached AsyncOpenAI client for `index`, preserving HTTP keep-alive pools."""
        client = self._clients.get(index)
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

    def build_openai_client(self, index: int) -> AsyncOpenAI:
        """Alias for get_openai_client."""
        return self.get_openai_client(index)

    async def aclose(self) -> None:
        """Close all cached HTTP clients."""
        for client in self._clients.values():
            await client.close()
        self._clients.clear()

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


async def invoke_with_fallback(
    pool: ModelSourcePool,
    run: Any,
    *,
    client_kind: str = "openai",
) -> tuple[Any, int]:
    """Execute `run` across healthy-then-cooling sources until one succeeds.

    `run` may accept `(client)` or `(client, source)` so callers can use each
    fallback source's own model name and base URL.
    """
    _ = client_kind
    pass_source = _accepts_two_args(run)
    last_error: Exception | None = None
    for index in pool.ordered_candidates():
        client = pool.get_openai_client(index)
        source = pool.source_at(index)
        try:
            result = await (run(client, source) if pass_source else run(client))
        except Exception as e:  # noqa: BLE001
            last_error = e
            pool.mark_failure(index)
            continue
        pool.mark_success(index)
        return result, index

    assert last_error is not None
    raise last_error
