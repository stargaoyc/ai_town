"""LLM 统一网关：基于原生 AsyncOpenAI，支持对话、结构化输出、嵌入与媒体生成。

所有调用统一经过按能力隔离的熔断器（chat / embed / media）与预留-结算日预算管理，
复用持久化 HTTP 连接池，并记录 Prefix Cache 命中指标。
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Any, cast

import httpx
from openai import AsyncOpenAI
from pydantic import BaseModel
from structlog import get_logger

from src.config import settings
from src.cost_control import (
    BudgetExceeded,
    BudgetManager,
    CircuitOpen,
    get_budget_manager,
    get_circuit_breaker,
)
from src.llm.fallback import ModelSource, ModelSourcePool, invoke_with_fallback
from src.llm.pricing import (
    EMPTY_USAGE as EMPTY_USAGE,
)
from src.llm.pricing import (
    LLMUsage as LLMUsage,
)
from src.llm.pricing import (
    _cost_reserved as _cost_reserved,
)
from src.llm.pricing import (
    _cost_scope_character as _cost_scope_character,
)
from src.llm.pricing import (
    _cost_scope_user as _cost_scope_user,
)
from src.llm.pricing import (
    _current_cost_scope as _current_cost_scope,
)
from src.llm.pricing import (
    _extract_openai_usage as _extract_openai_usage,
)
from src.llm.pricing import (
    _parse_model_prices as _parse_model_prices,
)
from src.llm.pricing import (
    _strip_json_fences as _strip_json_fences,
)
from src.llm.pricing import (
    bind_cost_scope as bind_cost_scope,
)
from src.llm.pricing import (
    build_mock_embedding,
    build_mock_structured_payload,
)
from src.llm.pricing import (
    clear_cost_scope as clear_cost_scope,
)
from src.llm.pricing import (
    estimate_cost as estimate_cost,
)
from src.llm.pricing import (
    get_model_price as get_model_price,
)
from src.observability.tracing import set_genai_span_attributes, trace_span

logger = get_logger(__name__)


class LLMClient:
    """原生 AsyncOpenAI 统一网关客户端。"""

    def __init__(self) -> None:
        self._source_pool = ModelSourcePool(
            api_key=settings.openai_api_key,
            base_url=settings.openai_base_url,
            model=settings.model_chat,
        )
        utility_model = settings.model_utility.strip()
        self._utility_pool: ModelSourcePool | None = (
            ModelSourcePool(
                api_key=settings.openai_api_key,
                base_url=settings.openai_base_url,
                model=utility_model,
            )
            if utility_model and utility_model != settings.model_chat
            else None
        )
        embed_api_key = settings.embedding_model_key or settings.openai_api_key
        embed_base_url = settings.embedding_model_url or settings.openai_base_url
        # Embedding 源池显式隔离 fallback_sources，避免主源故障时误把向量请求打向 chat 专用备用模型
        self._embed_pool = ModelSourcePool(
            api_key=embed_api_key,
            base_url=embed_base_url,
            model=settings.model_embedding,
            fallback_sources="[]",
        )
        # 复用主源持久化客户端，避免额外连接池
        self.openai: AsyncOpenAI = self._source_pool.get_client(0)
        self._embedding_client: AsyncOpenAI = self._embed_pool.get_client(0)

        self._embed_cache: OrderedDict[str, list[float]] = OrderedDict()
        self._embed_cache_max = 512
        self._http_client: httpx.AsyncClient | None = None

    async def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client is None or self._http_client.is_closed:
            self._http_client = httpx.AsyncClient(timeout=60.0)
        return self._http_client

    def _pool_for_model(self, model: str = "chat") -> ModelSourcePool:
        """按逻辑档位路由模型源池：utility 档优先走轻量工具模型，未配置则回退 chat 主池。"""
        if model == "utility" and self._utility_pool is not None:
            return self._utility_pool
        return self._source_pool

    async def close(self) -> None:
        """关闭所有持久 HTTP 客户端与连接池。"""
        if self._http_client and not self._http_client.is_closed:
            await self._http_client.aclose()
        await self._source_pool.close()
        if self._utility_pool is not None:
            await self._utility_pool.close()
        await self._embed_pool.close()

    # === Embedding ===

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
    def _mock_structured_payload(schema: dict[str, Any]) -> dict[str, Any]:
        """按 JSON Schema 构造最小合法模拟输出，覆盖决策/反思/计划/群聊判定场景。"""
        return build_mock_structured_payload(schema)

    @trace_span("llm.embed")
    async def embed(self, text: str) -> list[float]:
        """生成文本嵌入向量（带进程内 LRU 缓存、多源降级与 embed 独立熔断）。"""
        if settings.llm_mock_enabled:
            return self._mock_embedding(text)
        cached = self._embed_cache.get(text)
        if cached is not None:
            self._embed_cache.move_to_end(text)
            return cached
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
            logger.debug("embedding_created", dim=len(embedding), model=used_model)
            return embedding
        except asyncio.CancelledError:
            await self._record_cost_control_failure(capability="embed")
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
            if len(response.data) != len(texts):
                raise RuntimeError(
                    f"embedding_batch_result_count_mismatch: expected {len(texts)}, got {len(response.data)}"
                )
            embeddings = [self._fit_dim(item.embedding) for item in response.data]
            elapsed = time.perf_counter() - start_perf
            est_tokens = sum(max(1, len(t) // 2) for t in texts)
            est_cost = estimate_cost(est_tokens, 0, model=used_model)
            self._record_embedding_metrics(elapsed, est_tokens, est_cost, model=used_model)
            set_genai_span_attributes(operation="embeddings", model=used_model, input_tokens=est_tokens)
            await self._record_cost_control_success(est_tokens, est_cost, capability="embed")
            logger.debug("embedding_batch_created", count=len(texts), dim=len(embeddings[0]), model=used_model)
            return embeddings
        except asyncio.CancelledError:
            await self._record_cost_control_failure(capability="embed")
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
            embedding = self._fit_dim(response.data[0].embedding)
            elapsed = time.perf_counter() - start_perf
            est_tokens = max(1, len(text) // 2)
            est_cost = estimate_cost(est_tokens, 0, model=used_model)
            self._record_embedding_metrics(elapsed, est_tokens, est_cost, model=used_model)
            await self._record_cost_control_success(est_tokens, est_cost, capability="embed")
            return embedding
        except asyncio.CancelledError:
            await self._record_cost_control_failure(capability="embed")
            raise
        except Exception:
            await self._record_cost_control_failure(capability="embed")
            from src.observability.metrics import LLM_CALL_TOTAL

            LLM_CALL_TOTAL.labels(model=settings.model_embedding, status="failed").inc()
            raise

    # === Chat ===

    @staticmethod
    def _build_messages(prompt: Any, system_prompt: str | None = None) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})
        return messages

    @staticmethod
    def _record_chat_metrics(
        model: str,
        elapsed: float,
        prompt_tokens: int,
        completion_tokens: int,
        cached_tokens: int,
        cost: float,
    ) -> None:
        from src.observability.metrics import (
            LLM_CALL_DURATION,
            LLM_CALL_TOTAL,
            LLM_COST_TOTAL,
            LLM_PROMPT_CACHE_TOKENS,
            LLM_TOKENS_USED,
        )

        LLM_CALL_TOTAL.labels(model=model, status="success").inc()
        LLM_CALL_DURATION.labels(model=model).observe(elapsed)
        if prompt_tokens > 0 or completion_tokens > 0:
            LLM_TOKENS_USED.labels(model=model, type="prompt").inc(prompt_tokens)
            LLM_TOKENS_USED.labels(model=model, type="completion").inc(completion_tokens)
            LLM_COST_TOTAL.inc(cost)
            uncached = max(0, prompt_tokens - cached_tokens)
            if cached_tokens > 0:
                LLM_PROMPT_CACHE_TOKENS.labels(model=model, kind="cached").inc(cached_tokens)
            if uncached > 0:
                LLM_PROMPT_CACHE_TOKENS.labels(model=model, kind="uncached").inc(uncached)

    async def chat(self, prompt: str, model: str = "chat", system_prompt: str | None = None) -> str:
        """文本对话（后台非关键路径默认受预算拦截；model='utility' 走轻量工具模型）。"""
        content, _ = await self.chat_with_usage(prompt, system_prompt=system_prompt, essential=False, model=model)
        return content

    @trace_span("llm.generate")
    async def chat_with_usage(
        self,
        prompt: str,
        system_prompt: str | None = None,
        essential: bool = True,
        model: str = "chat",
    ) -> tuple[str, LLMUsage]:
        """对话并返回真实 token 用量（支持 Prefix Cache 指标采集与 utility 档位分流）。"""
        if settings.llm_mock_enabled:
            mock_reply = json.dumps(
                {"response": "嗯，我刚在小镇里逛了一圈，今天天气还不错呢。", "emotion": "calm", "action": ""},
                ensure_ascii=False,
            )
            return mock_reply, EMPTY_USAGE
        start_perf = time.perf_counter()
        await self._check_cost_control(essential=essential, capability="chat")
        pool = self._pool_for_model(model)
        try:
            messages = self._build_messages(prompt, system_prompt=system_prompt)

            async def _run_chat(client: AsyncOpenAI, src: ModelSource) -> Any:
                return await client.chat.completions.create(
                    model=src.model,
                    messages=cast(Any, messages),
                )

            response, source_idx = await invoke_with_fallback(pool, _run_chat)
            used_model = pool.source(source_idx).model
            content = str(response.choices[0].message.content or "")
            elapsed = time.perf_counter() - start_perf

            prompt_tokens, completion_tokens, total_tokens, cached_tokens, cost = _extract_openai_usage(
                response, used_model
            )
            usage = LLMUsage(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                cost=cost,
            )
            self._record_chat_metrics(used_model, elapsed, prompt_tokens, completion_tokens, cached_tokens, cost)
            set_genai_span_attributes(
                operation="chat",
                model=used_model,
                input_tokens=prompt_tokens,
                output_tokens=completion_tokens,
                cached_tokens=cached_tokens,
            )

            from src.observability.langfuse_tracing import trace_llm_call

            trace_llm_call(
                model=used_model,
                prompt=prompt,
                response=content,
                tokens=total_tokens,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                cost_usd=cost,
                latency_ms=int(elapsed * 1000),
            )
            await self._record_cost_control_success(total_tokens, cost, capability="chat")
            return content, usage
        except asyncio.CancelledError:
            await self._record_cost_control_failure(capability="chat")
            raise
        except Exception as e:
            await self._record_cost_control_failure(capability="chat")
            from src.observability.metrics import LLM_CALL_TOTAL

            failed_model = pool.source(0).model
            LLM_CALL_TOTAL.labels(model=failed_model, status="failed").inc()
            from src.observability.langfuse_tracing import trace_llm_error

            trace_llm_error(
                model=failed_model,
                prompt=prompt,
                error=e,
                latency_ms=int((time.perf_counter() - start_perf) * 1000),
            )
            raise

    @trace_span("llm.generate_stream")
    async def chat_stream_with_usage(
        self,
        prompt: str,
        system_prompt: str | None = None,
        essential: bool = True,
        on_chunk: Callable[[str], Awaitable[None]] | None = None,
    ) -> tuple[str, LLMUsage]:
        """流式对话并逐片回调 `on_chunk`，结束后返回完整文本与真实 token 用量。"""
        if settings.llm_mock_enabled:
            mock_reply = json.dumps(
                {"response": "嗯，我刚在小镇里逛了一圈，今天天气还不错呢。", "emotion": "calm", "action": ""},
                ensure_ascii=False,
            )
            if on_chunk is not None:
                step = 6
                for idx in range(0, len(mock_reply), step):
                    await on_chunk(mock_reply[idx : idx + step])
                    await asyncio.sleep(0.01)
            return mock_reply, EMPTY_USAGE

        start_perf = time.perf_counter()
        await self._check_cost_control(essential=essential, capability="chat")
        try:
            messages = self._build_messages(prompt, system_prompt=system_prompt)

            async def _run_stream(client: AsyncOpenAI, src: ModelSource) -> tuple[str, Any, str]:
                try:
                    stream = await client.chat.completions.create(
                        model=src.model,
                        messages=cast(Any, messages),
                        stream=True,
                        stream_options=cast(Any, {"include_usage": True}),
                    )
                except Exception as exc:
                    # 兼容不支持 stream_options 的 OpenAI 协议供应商
                    if "stream_options" not in str(exc):
                        raise
                    stream = await client.chat.completions.create(
                        model=src.model,
                        messages=cast(Any, messages),
                        stream=True,
                    )

                parts: list[str] = []
                last_usage: Any = None
                async for chunk in stream:
                    usage_obj = getattr(chunk, "usage", None)
                    if usage_obj is not None:
                        last_usage = usage_obj
                    choices = getattr(chunk, "choices", None) or []
                    if not choices:
                        continue
                    delta_obj = getattr(choices[0], "delta", None)
                    piece = getattr(delta_obj, "content", None) if delta_obj is not None else None
                    if isinstance(piece, str) and piece:
                        parts.append(piece)
                        if on_chunk is not None:
                            await on_chunk(piece)
                return "".join(parts), last_usage, src.model

            (content, raw_usage, used_model), _src_idx = await invoke_with_fallback(self._source_pool, _run_stream)
            elapsed = time.perf_counter() - start_perf

            if raw_usage is not None:
                prompt_tokens = int(getattr(raw_usage, "prompt_tokens", 0) or 0)
                completion_tokens = int(getattr(raw_usage, "completion_tokens", 0) or 0)
                total_tokens = int(getattr(raw_usage, "total_tokens", 0) or (prompt_tokens + completion_tokens))
                details = getattr(raw_usage, "prompt_tokens_details", None)
                cached_tokens = int(getattr(details, "cached_tokens", 0) or 0) if details is not None else 0
            else:
                prompt_tokens = max(1, (len(prompt) + len(system_prompt or "")) // 2)
                completion_tokens = max(1, len(content) // 2)
                total_tokens = prompt_tokens + completion_tokens
                cached_tokens = 0

            cost = estimate_cost(prompt_tokens, completion_tokens, model=used_model)
            usage = LLMUsage(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                cost=cost,
            )
            self._record_chat_metrics(used_model, elapsed, prompt_tokens, completion_tokens, cached_tokens, cost)
            set_genai_span_attributes(
                operation="chat",
                model=used_model,
                input_tokens=prompt_tokens,
                output_tokens=completion_tokens,
                cached_tokens=cached_tokens,
            )

            from src.observability.langfuse_tracing import trace_llm_call

            trace_llm_call(
                model=used_model,
                prompt=prompt,
                response=content,
                tokens=total_tokens,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                cost_usd=cost,
                latency_ms=int(elapsed * 1000),
            )
            await self._record_cost_control_success(total_tokens, cost, capability="chat")
            return content, usage
        except asyncio.CancelledError:
            await self._record_cost_control_failure(capability="chat")
            raise
        except Exception as e:
            await self._record_cost_control_failure(capability="chat")
            from src.observability.metrics import LLM_CALL_TOTAL

            LLM_CALL_TOTAL.labels(model=settings.model_chat, status="failed").inc()
            from src.observability.langfuse_tracing import trace_llm_error

            trace_llm_error(
                model=settings.model_chat,
                prompt=prompt,
                error=e,
                latency_ms=int((time.perf_counter() - start_perf) * 1000),
            )
            raise

    async def multimodal_chat(
        self,
        content: str | list[str | dict[Any, Any]],
    ) -> str:
        """多模态对话（文本 + 图像理解）。"""
        blocks: list[Any] = [{"type": "text", "text": content}] if isinstance(content, str) else list(content)
        start_perf = time.perf_counter()
        await self._check_cost_control(capability="chat")
        try:
            messages = self._build_messages(blocks)

            async def _run_mm(client: AsyncOpenAI, src: ModelSource) -> Any:
                return await client.chat.completions.create(
                    model=src.model,
                    messages=cast(Any, messages),
                )

            response, source_idx = await invoke_with_fallback(self._source_pool, _run_mm)
            used_model = self._source_pool.source(source_idx).model
            resp_content = str(response.choices[0].message.content or "")
            elapsed = time.perf_counter() - start_perf

            prompt_tokens, completion_tokens, total_tokens, cached_tokens, cost = _extract_openai_usage(
                response, used_model
            )
            if total_tokens == 0:
                text_chars = sum(len(c.get("text", "")) for c in blocks if isinstance(c, dict))
                prompt_tokens = max(1, text_chars // 2)
                total_tokens = prompt_tokens
                cost = estimate_cost(prompt_tokens, 0, model=used_model)

            self._record_chat_metrics(used_model, elapsed, prompt_tokens, completion_tokens, cached_tokens, cost)
            from src.observability.langfuse_tracing import trace_llm_call

            trace_llm_call(
                model=used_model,
                prompt=str(blocks),
                response=resp_content,
                tokens=total_tokens,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                cost_usd=cost,
                latency_ms=int(elapsed * 1000),
            )
            await self._record_cost_control_success(total_tokens, cost, capability="chat")
            return resp_content
        except asyncio.CancelledError:
            await self._record_cost_control_failure(capability="chat")
            raise
        except Exception as e:
            await self._record_cost_control_failure(capability="chat")
            from src.observability.metrics import LLM_CALL_TOTAL

            LLM_CALL_TOTAL.labels(model=settings.model_chat, status="failed").inc()
            from src.observability.langfuse_tracing import trace_llm_error

            trace_llm_error(
                model=settings.model_chat,
                prompt=str(blocks),
                error=e,
                latency_ms=int((time.perf_counter() - start_perf) * 1000),
            )
            raise

    # === 图像与视频生成（纳入 media 熔断与定额预算）===

    async def generate_image(
        self,
        prompt: str,
        size: str = "1K",
        ratio: str = "1:1",
        image: list[str] | None = None,
        return_base64: bool = False,
    ) -> str:
        """生成图像，接入 media 能力熔断器、定额预算与 Prometheus 指标。"""
        if settings.llm_mock_enabled:
            return "https://example.invalid/mock-image.png"
        start_perf = time.perf_counter()
        est_cost = settings.llm_price_image_usd
        await self._check_cost_control(capability="media", reserve_estimate=est_cost)
        try:
            extra_body: dict[str, Any] = {}
            if image:
                extra_body["image"] = image
            if return_base64:
                extra_body["return_base64"] = True

            response = await self.openai.images.generate(
                model=settings.model_image,
                prompt=prompt,
                size=cast(Any, size),
                extra_body=extra_body,
            )
            if not response.data:
                raise ValueError("image_generation_empty_response")
            result = response.data[0].b64_json if return_base64 else response.data[0].url
            if result is None:
                raise ValueError("image_generation_no_result")

            elapsed = time.perf_counter() - start_perf
            from src.observability.metrics import LLM_CALL_DURATION, LLM_CALL_TOTAL, LLM_COST_TOTAL

            LLM_CALL_TOTAL.labels(model=settings.model_image, status="success").inc()
            LLM_CALL_DURATION.labels(model=settings.model_image).observe(elapsed)
            LLM_COST_TOTAL.inc(est_cost)
            await self._record_cost_control_success(0, est_cost, capability="media")
            logger.info("image_generated", prompt_length=len(prompt), size=size, ratio=ratio)
            return result
        except asyncio.CancelledError:
            await self._record_cost_control_failure(capability="media")
            raise
        except Exception:
            await self._record_cost_control_failure(capability="media")
            from src.observability.metrics import LLM_CALL_TOTAL

            LLM_CALL_TOTAL.labels(model=settings.model_image, status="failed").inc()
            raise

    async def generate_video(
        self,
        prompt: str,
        image: str | None = None,
        width: int = 1152,
        height: int = 768,
        num_frames: int = 121,
        frame_rate: int = 24,
        negative_prompt: str | None = None,
        seed: int | None = None,
    ) -> str:
        """提交异步视频任务并轮询完成，接入 media 能力熔断器、定额预算与 Prometheus 指标。"""
        if settings.llm_mock_enabled:
            return "https://example.invalid/mock-video.mp4"
        start_perf = time.perf_counter()
        est_cost = settings.llm_price_video_usd
        await self._check_cost_control(capability="media", reserve_estimate=est_cost)
        try:
            body: dict[str, Any] = {
                "model": settings.model_video,
                "prompt": prompt,
                "width": width,
                "height": height,
                "num_frames": num_frames,
                "frame_rate": frame_rate,
            }
            if image:
                body["image"] = image
            if negative_prompt:
                body["negative_prompt"] = negative_prompt
            if seed is not None:
                body["seed"] = seed

            base_url = settings.openai_base_url.rstrip("/")
            api_base = base_url.removesuffix("/v1")
            client = await self._get_http_client()
            create_resp = await client.post(
                f"{base_url}/videos",
                json=body,
                headers={
                    "Authorization": f"Bearer {settings.openai_api_key}",
                    "Content-Type": "application/json",
                },
            )
            create_resp.raise_for_status()
            task_data = create_resp.json()
            video_id = task_data.get("video_id") or task_data.get("id")
            if not video_id:
                raise ValueError(f"video_task_no_id: {task_data}")

            video_url = await self._poll_video_result(api_base, str(video_id))
            elapsed = time.perf_counter() - start_perf
            from src.observability.metrics import LLM_CALL_DURATION, LLM_CALL_TOTAL, LLM_COST_TOTAL

            LLM_CALL_TOTAL.labels(model=settings.model_video, status="success").inc()
            LLM_CALL_DURATION.labels(model=settings.model_video).observe(elapsed)
            LLM_COST_TOTAL.inc(est_cost)
            await self._record_cost_control_success(0, est_cost, capability="media")
            logger.info("video_generated", video_id=video_id, prompt_length=len(prompt))
            return video_url
        except asyncio.CancelledError:
            await self._record_cost_control_failure(capability="media")
            raise
        except Exception:
            await self._record_cost_control_failure(capability="media")
            from src.observability.metrics import LLM_CALL_TOTAL

            LLM_CALL_TOTAL.labels(model=settings.model_video, status="failed").inc()
            raise

    async def _poll_video_result(self, api_base: str, video_id: str) -> str:
        client = await self._get_http_client()
        headers = {"Authorization": f"Bearer {settings.openai_api_key}"}
        max_polls = settings.media_video_max_polls
        poll_interval = settings.media_video_poll_interval
        for attempt in range(max_polls):
            await asyncio.sleep(poll_interval)
            resp = await client.get(f"{api_base}/agnesapi", params={"video_id": video_id}, headers=headers)
            resp.raise_for_status()
            data = resp.json()
            status = data.get("status", "")
            logger.debug("video_poll", video_id=video_id, status=status, attempt=attempt + 1)
            if status == "completed":
                url = data.get("url")
                if not url:
                    raise RuntimeError(f"video_completed_no_url: {data}")
                return str(url)
            if status == "failed":
                raise RuntimeError(f"video_generation_failed: {data.get('error')}")
        raise TimeoutError(f"video_poll_timeout: video_id={video_id}, max_polls={max_polls}")

    # === Structured Output ===

    async def structured_output(
        self,
        prompt: str,
        schema: dict[str, Any],
        model: str = "chat",
        system_prompt: str | None = None,
    ) -> dict[str, Any]:
        """结构化输出（基于原生 JSON Mode + 递归 Pydantic 校验，支持 utility 档位分流）。"""
        result, _ = await self.structured_output_with_usage(prompt, schema, system_prompt=system_prompt, model=model)
        return result

    @trace_span("llm.structured_output")
    async def structured_output_with_usage(
        self,
        prompt: str,
        schema: dict[str, Any],
        system_prompt: str | None = None,
        model: str = "chat",
    ) -> tuple[dict[str, Any], LLMUsage]:
        """结构化输出并返回真实 token 用量。"""
        pydantic_model = self._schema_to_pydantic(schema)
        if settings.llm_mock_enabled:
            mock_data = self._mock_structured_payload(schema)
            return pydantic_model.model_validate(mock_data).model_dump(), EMPTY_USAGE
        messages = self._build_messages(prompt, system_prompt=system_prompt)
        pool = self._pool_for_model(model)

        start_perf = time.perf_counter()
        await self._check_cost_control(capability="chat")
        try:

            async def _invoke(client: AsyncOpenAI, src: ModelSource) -> tuple[BaseModel, Any, str]:
                resp = await client.chat.completions.create(
                    model=src.model,
                    messages=cast(Any, messages),
                    response_format=cast(Any, {"type": "json_object"}),
                )
                raw_text = _strip_json_fences(str(resp.choices[0].message.content or ""))
                try:
                    payload = json.loads(raw_text)
                    parsed = pydantic_model.model_validate(payload)
                except Exception as exc:
                    raise RuntimeError(f"structured_output_parse_failed: {exc}") from exc
                return parsed, resp, src.model

            try:
                (parsed_model, raw_resp, used_model), _src = await invoke_with_fallback(pool, _invoke)
            except RuntimeError as parse_error:
                if not str(parse_error).startswith("structured_output_parse_failed:"):
                    raise
                logger.warning("structured_output_parse_retry", error=str(parse_error))
                (parsed_model, raw_resp, used_model), _src = await invoke_with_fallback(pool, _invoke)

            elapsed = time.perf_counter() - start_perf
            prompt_tokens, completion_tokens, total_tokens, cached_tokens, cost = _extract_openai_usage(
                raw_resp, used_model
            )
            usage = LLMUsage(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                cost=cost,
            )
            self._record_chat_metrics(used_model, elapsed, prompt_tokens, completion_tokens, cached_tokens, cost)
            set_genai_span_attributes(
                operation="chat",
                model=used_model,
                input_tokens=prompt_tokens,
                output_tokens=completion_tokens,
                cached_tokens=cached_tokens,
            )

            from src.observability.langfuse_tracing import trace_llm_call

            trace_llm_call(
                model=used_model,
                prompt=prompt,
                response=parsed_model.model_dump_json(),
                tokens=total_tokens,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                cost_usd=cost,
                latency_ms=int(elapsed * 1000),
            )
            await self._record_cost_control_success(total_tokens, cost, capability="chat")
            return parsed_model.model_dump(), usage
        except asyncio.CancelledError:
            await self._record_cost_control_failure(capability="chat")
            raise
        except Exception as e:
            await self._record_cost_control_failure(capability="chat")
            from src.observability.metrics import LLM_CALL_TOTAL

            failed_model = pool.source(0).model
            LLM_CALL_TOTAL.labels(model=failed_model, status="failed").inc()
            from src.observability.langfuse_tracing import trace_llm_error

            trace_llm_error(
                model=failed_model,
                prompt=prompt,
                error=e,
                latency_ms=int((time.perf_counter() - start_perf) * 1000),
            )
            raise

    async def multimodal_structured_output(
        self,
        content: str | list[str | dict[Any, Any]],
        schema: dict[str, Any],
    ) -> dict[str, Any]:
        """多模态结构化输出（文本 + 图像理解）。"""
        blocks: list[Any] = [{"type": "text", "text": content}] if isinstance(content, str) else list(content)
        pydantic_model = self._schema_to_pydantic(schema)
        if settings.llm_mock_enabled:
            mock_data = self._mock_structured_payload(schema)
            return pydantic_model.model_validate(mock_data).model_dump()
        messages = self._build_messages(blocks)

        start_perf = time.perf_counter()
        await self._check_cost_control(capability="chat")
        try:

            async def _invoke(client: AsyncOpenAI, src: ModelSource) -> tuple[BaseModel, Any, str]:
                resp = await client.chat.completions.create(
                    model=src.model,
                    messages=cast(Any, messages),
                    response_format=cast(Any, {"type": "json_object"}),
                )
                raw_text = _strip_json_fences(str(resp.choices[0].message.content or ""))
                try:
                    payload = json.loads(raw_text)
                    parsed = pydantic_model.model_validate(payload)
                except Exception as exc:
                    raise RuntimeError(f"multimodal_structured_output_parse_failed: {exc}") from exc
                return parsed, resp, src.model

            (parsed_model, raw_resp, used_model), _src = await invoke_with_fallback(self._source_pool, _invoke)
            elapsed = time.perf_counter() - start_perf
            prompt_tokens, completion_tokens, total_tokens, cached_tokens, cost = _extract_openai_usage(
                raw_resp, used_model
            )
            if total_tokens == 0:
                text_chars = sum(len(c.get("text", "")) for c in blocks if isinstance(c, dict))
                prompt_tokens = max(1, text_chars // 2)
                total_tokens = prompt_tokens
                cost = estimate_cost(prompt_tokens, 0, model=used_model)

            self._record_chat_metrics(used_model, elapsed, prompt_tokens, completion_tokens, cached_tokens, cost)
            from src.observability.langfuse_tracing import trace_llm_call

            trace_llm_call(
                model=used_model,
                prompt=str(blocks),
                response=parsed_model.model_dump_json(),
                tokens=total_tokens,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                cost_usd=cost,
                latency_ms=int(elapsed * 1000),
            )
            await self._record_cost_control_success(total_tokens, cost, capability="chat")
            return parsed_model.model_dump()
        except asyncio.CancelledError:
            await self._record_cost_control_failure(capability="chat")
            raise
        except Exception as e:
            await self._record_cost_control_failure(capability="chat")
            from src.observability.metrics import LLM_CALL_TOTAL

            LLM_CALL_TOTAL.labels(model=settings.model_chat, status="failed").inc()
            from src.observability.langfuse_tracing import trace_llm_error

            trace_llm_error(
                model=settings.model_chat,
                prompt=str(blocks),
                error=e,
                latency_ms=int((time.perf_counter() - start_perf) * 1000),
            )
            raise

    # === 成本控制与熔断 ===

    def _get_budget_manager(self) -> BudgetManager | None:
        try:
            return get_budget_manager()
        except RuntimeError:
            return None

    async def _check_cost_control(
        self,
        essential: bool = False,
        *,
        capability: str = "chat",
        reserve_estimate: float | None = None,
    ) -> None:
        """调用前检查：按能力隔离熔断器 + 绑定日期的原子预算预留。"""
        breaker = get_circuit_breaker(capability)
        if breaker and not await breaker.can_execute():
            state, failure_count, last_failure_time = await breaker.snapshot()
            logger.warning(
                "circuit_open_blocked",
                capability=capability,
                state=state.value,
                failure_count=failure_count,
            )
            raise CircuitOpen(state.value, failure_count, last_failure_time, capability=capability)

        budget_mgr = self._get_budget_manager()
        if not budget_mgr:
            return

        scope, identifier = _current_cost_scope()
        if essential:
            budget_status = await budget_mgr.check_budget()
            if budget_status["exceeded"]:
                logger.warning(
                    "budget_exceeded_essential_degraded",
                    used=budget_status["used"],
                    budget=budget_status["budget"],
                )
            return

        estimate = settings.llm_reserve_estimate_usd if reserve_estimate is None else reserve_estimate
        try:
            reserved, date_str = await budget_mgr.reserve_with_date(estimate, scope=scope, identifier=identifier)
        except BudgetExceeded as e:
            logger.warning(
                "budget_exceeded_blocked",
                capability=capability,
                used=e.used,
                budget=e.budget,
                scope=scope,
                identifier=identifier,
            )
            raise
        _cost_reserved.set((reserved, date_str))

    async def _record_cost_control_success(
        self,
        tokens: int,
        cost: float,
        *,
        capability: str = "chat",
    ) -> None:
        breaker = get_circuit_breaker(capability)
        if breaker:
            await breaker.record_success()
        budget_mgr = self._get_budget_manager()
        if not budget_mgr:
            return

        reserved, date_str = _cost_reserved.get()
        if reserved > 0:
            _cost_reserved.set((0.0, None))
            scope, identifier = _current_cost_scope()
            await budget_mgr.settle(reserved, cost, tokens, scope=scope, identifier=identifier, date_str=date_str)
            return
        if tokens > 0 or cost > 0:
            scope, identifier = _current_cost_scope()
            await budget_mgr.settle(0.0, cost, tokens, scope=scope, identifier=identifier)

    async def _record_cost_control_failure(self, *, capability: str = "chat") -> None:
        breaker = get_circuit_breaker(capability)
        if breaker:
            await breaker.record_failure()

        reserved, date_str = _cost_reserved.get()
        if reserved > 0:
            _cost_reserved.set((0.0, None))
            budget_mgr = self._get_budget_manager()
            if budget_mgr:
                scope, identifier = _current_cost_scope()
                await budget_mgr.release(reserved, scope=scope, identifier=identifier, date_str=date_str)

    # === 递归 JSON Schema -> Pydantic 模型构建（委托 schema_utils）===

    def _schema_to_pydantic(self, schema: dict[str, Any], model_name: str = "DynamicModel") -> type[BaseModel]:
        """递归将 JSON Schema（含嵌套 object / array.items / enum）构建为 Pydantic 模型。"""
        from src.llm.schema_utils import schema_to_pydantic

        return schema_to_pydantic(schema, model_name=model_name)

    def _resolve_field_type(self, field_schema: dict[str, Any], sub_name: str) -> Any:
        from src.llm.schema_utils import resolve_schema_field_type

        return resolve_schema_field_type(field_schema, sub_name)
