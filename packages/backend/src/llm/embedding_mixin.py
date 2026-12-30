"""LLM 文本与多模态 Embedding 能力 Mixin（含进程内 LRU + 跨副本 Redis 共享缓存，从 llm/client.py 抽离）。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections import OrderedDict
from typing import TYPE_CHECKING, Any

from openai import AsyncOpenAI
from structlog import get_logger

from src.config import settings
from src.llm.fallback import ModelSource, ModelSourcePool, invoke_with_fallback
from src.llm.pricing import build_mock_embedding, estimate_cost
from src.observability.tracing import set_genai_span_attributes, trace_span

logger = get_logger(__name__)


class EmbeddingMixin:
    """提供 embed / embed_batch / embed_multimodal 能力，统一接入 embed 独立熔断与跨副本缓存。"""

    _embed_pool: ModelSourcePool
    _embed_cache: OrderedDict[str, list[float]]
    _embed_cache_max: int

    if TYPE_CHECKING:

        async def _check_cost_control(
            self,
            essential: bool = False,
            *,
            capability: str = "chat",
            reserve_estimate: float | None = None,
        ) -> None: ...

        async def _record_cost_control_success(
            self,
            tokens: int,
            cost: float,
            *,
            capability: str = "chat",
        ) -> None: ...

        async def _record_cost_control_failure(
            self,
            *,
            capability: str = "chat",
            count_breaker: bool = True,
        ) -> None: ...

    @staticmethod
    def _fit_dim(vec: list[float]) -> list[float]:
        """截断超出 settings.embedding_dim 的尾部维度（halfvec 上限 4000）；不足时不补零。"""
        if len(vec) > settings.embedding_dim:
            return vec[: settings.embedding_dim]
        return vec

    @staticmethod
    def _is_openrouter(base_url: str) -> bool:
        return "openrouter.ai" in base_url

    @staticmethod
    def _mock_embedding(text: str) -> list[float]:
        """生成确定性归一化模拟向量，供 LLM_MOCK_ENABLED=true 离线演示使用。"""
        return build_mock_embedding(text)

    @staticmethod
    def _redis_embed_key(text: str) -> str:
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]
        return f"llm:embed:{settings.model_embedding}:{settings.embedding_dim}:{digest}"

    async def _read_redis_embed_cache(self, text: str) -> list[float] | None:
        from src.runtime import get_redis

        redis = get_redis()
        if redis is None or not hasattr(redis, "get"):
            return None
        try:
            raw = await redis.get(self._redis_embed_key(text))
            if not raw:
                return None
            raw_str = raw.decode("utf-8") if isinstance(raw, bytes | bytearray) else str(raw)
            parsed = json.loads(raw_str)
            if isinstance(parsed, list) and parsed:
                return self._fit_dim([float(v) for v in parsed])
        except Exception:
            return None
        return None

    async def _write_redis_embed_cache(self, text: str, embedding: list[float]) -> None:
        from src.runtime import get_redis

        redis = get_redis()
        if redis is None or not hasattr(redis, "set"):
            return
        try:
            await redis.set(
                self._redis_embed_key(text),
                json.dumps(embedding, separators=(",", ":")),
                ex=86400,
            )
        except Exception as exc:
            logger.debug("embed_redis_cache_write_failed", error=str(exc))

    @trace_span("llm.embed")
    async def embed(self, text: str) -> list[float]:
        """生成文本嵌入向量（进程内 LRU + 跨副本 Redis 共享缓存 + embed 独立熔断）。"""
        if settings.llm_mock_enabled:
            return self._mock_embedding(text)
        cached = self._embed_cache.get(text)
        if cached is not None:
            self._embed_cache.move_to_end(text)
            return cached
        shared_cached = await self._read_redis_embed_cache(text)
        if shared_cached is not None:
            self._embed_cache[text] = shared_cached
            self._embed_cache.move_to_end(text)
            while len(self._embed_cache) > self._embed_cache_max:
                self._embed_cache.popitem(last=False)
            return shared_cached
        await self._check_cost_control(capability="embed")
        start_perf = time.perf_counter()
        try:

            async def _run_embed(client: AsyncOpenAI, src: ModelSource) -> Any:
                if self._is_openrouter(src.base_url):
                    return await client.embeddings.create(
                        model=src.model,
                        input=[{"content": [{"type": "text", "text": text}]}],  # type: ignore[arg-type]
                        encoding_format="float",
                        extra_headers={
                            "HTTP-Referer": "https://github.com/ai-town",
                            "X-OpenRouter-Title": "AI Town",
                        },
                    )
                return await client.embeddings.create(model=src.model, input=text)

            response, source_idx = await invoke_with_fallback(self._embed_pool, _run_embed)
            used_model = self._embed_pool.source(source_idx).model
            if not getattr(response, "data", None):
                raise ValueError("Embedding returned empty data")
            embedding = self._fit_dim(response.data[0].embedding)
            elapsed = time.perf_counter() - start_perf
            est_tokens = max(1, len(text) // 2)
            est_cost = estimate_cost(est_tokens, 0, model=used_model)
            self._record_embedding_metrics(elapsed, est_tokens, est_cost, model=used_model)
            set_genai_span_attributes(operation="embeddings", model=used_model, input_tokens=est_tokens)
            await self._record_cost_control_success(est_tokens, est_cost, capability="embed")
            self._embed_cache[text] = embedding
            self._embed_cache.move_to_end(text)
            while len(self._embed_cache) > self._embed_cache_max:
                self._embed_cache.popitem(last=False)
            await self._write_redis_embed_cache(text, embedding)
            logger.debug("embedding_created", dim=len(embedding), model=used_model)
            return embedding
        except asyncio.CancelledError:
            await self._record_cost_control_failure(capability="embed", count_breaker=False)
            raise
        except Exception:
            await self._record_cost_control_failure(capability="embed")
            from src.observability.metrics import LLM_CALL_TOTAL

            LLM_CALL_TOTAL.labels(model=settings.model_embedding, status="failed").inc()
            raise

    @trace_span("llm.embed_batch")
    async def embed_batch(self, texts: list[str]) -> list[list[float]]:
        """批量生成文本嵌入向量（单次数组往返）。"""
        if not texts:
            return []
        if settings.llm_mock_enabled:
            return [self._mock_embedding(t) for t in texts]
        await self._check_cost_control(capability="embed")
        start_perf = time.perf_counter()
        try:

            async def _run_batch(client: AsyncOpenAI, src: ModelSource) -> Any:
                if self._is_openrouter(src.base_url):
                    return await client.embeddings.create(
                        model=src.model,
                        input=[{"content": [{"type": "text", "text": t}]} for t in texts],  # type: ignore[arg-type]
                        encoding_format="float",
                        extra_headers={
                            "HTTP-Referer": "https://github.com/ai-town",
                            "X-OpenRouter-Title": "AI Town",
                        },
                    )
                return await client.embeddings.create(model=src.model, input=texts)

            response, source_idx = await invoke_with_fallback(self._embed_pool, _run_batch)
            used_model = self._embed_pool.source(source_idx).model
            raw_data = getattr(response, "data", None)
            if not raw_data:
                raise ValueError("Embedding batch returned empty data")
            if len(raw_data) != len(texts):
                raise RuntimeError(f"embedding_batch_result_count_mismatch: expected {len(texts)}, got {len(raw_data)}")
            ordered_data = sorted(
                enumerate(raw_data),
                key=lambda pair: getattr(pair[1], "index", pair[0]),
            )
            embeddings = [self._fit_dim(item.embedding) for _i, item in ordered_data]
            elapsed = time.perf_counter() - start_perf
            est_tokens = sum(max(1, len(t) // 2) for t in texts)
            est_cost = estimate_cost(est_tokens, 0, model=used_model)
            self._record_embedding_metrics(elapsed, est_tokens, est_cost, model=used_model)
            set_genai_span_attributes(operation="embeddings", model=used_model, input_tokens=est_tokens)
            await self._record_cost_control_success(est_tokens, est_cost, capability="embed")
            logger.debug("embedding_batch_created", count=len(texts), dim=len(embeddings[0]), model=used_model)
            return embeddings
        except asyncio.CancelledError:
            await self._record_cost_control_failure(capability="embed", count_breaker=False)
            raise
        except Exception:
            await self._record_cost_control_failure(capability="embed")
            from src.observability.metrics import LLM_CALL_TOTAL

            LLM_CALL_TOTAL.labels(model=settings.model_embedding, status="failed").inc()
            raise

    def _record_embedding_metrics(
        self,
        elapsed: float,
        tokens: int,
        cost: float,
        *,
        model: str | None = None,
    ) -> None:
        from src.observability.metrics import (
            LLM_CALL_DURATION,
            LLM_CALL_TOTAL,
            LLM_COST_TOTAL,
            LLM_TOKENS_USED,
        )

        label_model = model or settings.model_embedding
        LLM_CALL_TOTAL.labels(model=label_model, status="success").inc()
        LLM_CALL_DURATION.labels(model=label_model).observe(elapsed)
        LLM_TOKENS_USED.labels(model=label_model, type="prompt").inc(tokens)
        LLM_COST_TOTAL.inc(cost)

    async def embed_multimodal(
        self,
        text: str,
        image_url: str | None = None,
    ) -> list[float]:
        """生成多模态嵌入向量（文本 + 可选图像）。"""
        if settings.llm_mock_enabled:
            return self._mock_embedding(f"{text}|{image_url or ''}")
        await self._check_cost_control(capability="embed")
        start_perf = time.perf_counter()
        try:
            content: list[dict[str, Any]] = [{"type": "text", "text": text}]
            if image_url:
                content.append({"type": "image_url", "image_url": {"url": image_url}})

            async def _run_multimodal(client: AsyncOpenAI, src: ModelSource) -> Any:
                return await client.embeddings.create(
                    model=src.model,
                    input=[{"content": content}],  # type: ignore[arg-type]
                    encoding_format="float",
                    extra_headers={
                        "HTTP-Referer": "https://github.com/ai-town",
                        "X-OpenRouter-Title": "AI Town",
                    },
                )

            response, source_idx = await invoke_with_fallback(self._embed_pool, _run_multimodal)
            used_model = self._embed_pool.source(source_idx).model
            if not getattr(response, "data", None):
                raise ValueError("Multimodal embedding returned empty data")
            embedding = self._fit_dim(response.data[0].embedding)
            elapsed = time.perf_counter() - start_perf
            est_tokens = max(1, len(text) // 2)
            est_cost = estimate_cost(est_tokens, 0, model=used_model)
            self._record_embedding_metrics(elapsed, est_tokens, est_cost, model=used_model)
            await self._record_cost_control_success(est_tokens, est_cost, capability="embed")
            return embedding
        except asyncio.CancelledError:
            await self._record_cost_control_failure(capability="embed", count_breaker=False)
            raise
        except Exception:
            await self._record_cost_control_failure(capability="embed")
            from src.observability.metrics import LLM_CALL_TOTAL

            LLM_CALL_TOTAL.labels(model=settings.model_embedding, status="failed").inc()
            raise
