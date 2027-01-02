"""LLM 结构化输出与多模态结构化输出 Mixin（JSON Mode + 递归 Pydantic 校验）。"""

from __future__ import annotations

import asyncio
import json
import time
from typing import TYPE_CHECKING, Any, cast

from openai import AsyncOpenAI
from pydantic import BaseModel
from structlog import get_logger

from src.config import settings
from src.llm.fallback import ModelSource, ModelSourcePool, OutputFormatError
from src.llm.pricing import (
    EMPTY_USAGE,
    LLMUsage,
    _extract_openai_usage,
    _strip_json_fences,
    build_mock_structured_payload,
    estimate_cost,
)
from src.observability.tracing import set_genai_span_attributes, trace_span

logger = get_logger(__name__)


class StructuredOutputMixin:
    """提供文本与多模态结构化 JSON 输出及动态 Pydantic Schema 构建能力。"""

    _source_pool: ModelSourcePool

    if TYPE_CHECKING:

        def _pool_for_model(self, model: str = "chat") -> ModelSourcePool: ...

        @staticmethod
        def _build_messages(prompt: Any, system_prompt: str | None = None) -> list[dict[str, Any]]: ...

        @staticmethod
        def _record_chat_metrics(
            model: str,
            elapsed: float,
            prompt_tokens: int,
            completion_tokens: int,
            cached_tokens: int,
            cost: float,
        ) -> None: ...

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
    def _mock_structured_payload(schema: dict[str, Any]) -> dict[str, Any]:
        """按 JSON Schema 构造最小合法模拟输出，覆盖决策/反思/计划/群聊判定场景。"""
        return build_mock_structured_payload(schema)

    def _schema_to_pydantic(self, schema: dict[str, Any], model_name: str = "DynamicModel") -> type[BaseModel]:
        """递归将 JSON Schema（含嵌套 object / array.items / enum）构建为 Pydantic 模型。"""
        from src.llm.schema_utils import schema_to_pydantic

        return schema_to_pydantic(schema, model_name=model_name)

    def _resolve_field_type(self, field_schema: dict[str, Any], sub_name: str) -> Any:
        from src.llm.schema_utils import resolve_schema_field_type

        return resolve_schema_field_type(field_schema, sub_name)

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
        import src.llm.client as client_mod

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
                if not getattr(resp, "choices", None):
                    raise ValueError("LLM returned empty choices")
                raw_text = _strip_json_fences(str(resp.choices[0].message.content or ""))
                try:
                    payload = json.loads(raw_text)
                    parsed = pydantic_model.model_validate(payload)
                except Exception as exc:
                    raise OutputFormatError(f"structured_output_parse_failed: {exc}") from exc
                return parsed, resp, src.model

            try:
                (parsed_model, raw_resp, used_model), _src = await client_mod.invoke_with_fallback(pool, _invoke)
            except RuntimeError as parse_error:
                if not str(parse_error).startswith("structured_output_parse_failed:"):
                    raise
                logger.warning("structured_output_parse_retry", error=str(parse_error))
                (parsed_model, raw_resp, used_model), _src = await client_mod.invoke_with_fallback(pool, _invoke)

            elapsed = time.perf_counter() - start_perf
            prompt_tokens, completion_tokens, total_tokens, cached_tokens, cost = _extract_openai_usage(
                raw_resp, used_model
            )
            usage = LLMUsage(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                cost=cost,
                cached_tokens=cached_tokens,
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
            await self._record_cost_control_failure(capability="chat", count_breaker=False)
            raise
        except Exception as e:
            await self._record_cost_control_failure(
                capability="chat",
                count_breaker=not isinstance(e, OutputFormatError),
            )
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
        import src.llm.client as client_mod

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
                if not getattr(resp, "choices", None):
                    raise ValueError("LLM returned empty choices")
                raw_text = _strip_json_fences(str(resp.choices[0].message.content or ""))
                try:
                    payload = json.loads(raw_text)
                    parsed = pydantic_model.model_validate(payload)
                except Exception as exc:
                    raise OutputFormatError(f"multimodal_structured_output_parse_failed: {exc}") from exc
                return parsed, resp, src.model

            (parsed_model, raw_resp, used_model), _src = await client_mod.invoke_with_fallback(
                self._source_pool, _invoke
            )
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
            await self._record_cost_control_failure(capability="chat", count_breaker=False)
            raise
        except Exception as e:
            await self._record_cost_control_failure(
                capability="chat",
                count_breaker=not isinstance(e, OutputFormatError),
            )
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
