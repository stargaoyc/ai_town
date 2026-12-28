"""OpenTelemetry Tracing 集成

提供：
- setup_tracing: 初始化 OTel SDK（FastAPI + Asyncpg 自动 instrument）
- get_tracer: 获取 tracer
- trace_span: 装饰器，为 async 函数添加 span（contextvars 自动传播 trace context）
"""

from __future__ import annotations

import contextlib
import functools
import inspect
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any, TypeVar

from structlog import get_logger

from src.config import settings
from src.observability.sanitizer import is_sensitive_key

if TYPE_CHECKING:
    from fastapi import FastAPI
    from opentelemetry.trace import Tracer

logger = get_logger(__name__)

# === OpenTelemetry 可选导入（优雅降级） ===
# API（opentelemetry-api）：提供 trace 模块与 NoOp tracer
try:
    from opentelemetry import trace

    _OTEL_API_AVAILABLE = True
except ImportError:  # pragma: no cover
    _OTEL_API_AVAILABLE = False
    trace = None  # type: ignore[assignment]

# SDK（opentelemetry-sdk + exporter）：setup_tracing 需要
try:
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter
    from opentelemetry.sdk.trace.sampling import ALWAYS_ON, ParentBased

    _OTEL_SDK_AVAILABLE = True
except ImportError:  # pragma: no cover
    _OTEL_SDK_AVAILABLE = False
    OTLPSpanExporter = None  # type: ignore[assignment, misc]
    Resource = None  # type: ignore[assignment, misc]
    TracerProvider = None  # type: ignore[assignment, misc]
    BatchSpanProcessor = None  # type: ignore[assignment, misc]
    ConsoleSpanExporter = None  # type: ignore[assignment, misc]
    ParentBased = None  # type: ignore[assignment, misc]
    ALWAYS_ON = None  # type: ignore[assignment]

# 自动 instrument：FastAPI
try:
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    _FASTAPI_INSTRUMENTOR_AVAILABLE = True
except ImportError:  # pragma: no cover
    _FASTAPI_INSTRUMENTOR_AVAILABLE = False
    FastAPIInstrumentor = None  # type: ignore[assignment, misc]

# 自动 instrument：asyncpg
try:
    from opentelemetry.instrumentation.asyncpg import AsyncPGInstrumentor

    _ASYNCPG_INSTRUMENTOR_AVAILABLE = True
except ImportError:  # pragma: no cover
    _ASYNCPG_INSTRUMENTOR_AVAILABLE = False
    AsyncPGInstrumentor = None  # type: ignore[assignment, misc]


class _NoOpTracer:
    """OTel API 不可用时的兜底 tracer，确保 trace_span 装饰器不崩溃。"""

    @contextlib.contextmanager
    def start_as_current_span(self, name: str, *args: Any, **kwargs: Any) -> Iterator[None]:  # noqa: ARG002
        yield None


_initialized = False


def setup_tracing(app: FastAPI | None = None) -> None:
    """初始化 OpenTelemetry SDK（同时支持 API 进程与无 FastAPI 的独立 Worker 进程）。

    - 从 settings 读取 otel_endpoint / otel_service_name
    - otel_endpoint 为 None 时禁用 tracing（不导出）
    - 否则使用 OTLPSpanExporter（HTTP 协议，发送到 otel_endpoint）
    - 头采样固定 ParentBased(ALWAYS_ON)，保留与否由 OTel Collector
      尾采样统一决定（错误必采 / >2s 必采 / 20% 基线）
    - 当传入 app 时注册 FastAPIInstrumentor，并始终注册 AsyncPGInstrumentor
    """
    global _initialized

    if not _OTEL_SDK_AVAILABLE:
        logger.warning(
            "otel_sdk_not_available",
            message="OpenTelemetry SDK not installed, tracing disabled",
        )
        return

    if _initialized:
        logger.debug("otel_tracing_already_initialized")
        return

    # 资源：标识服务
    resource = Resource.create({"service.name": settings.otel_service_name})

    # 采样器：头部全采，错误链路不再可能被头部采样提前丢弃；
    # 保留决策完全移交 Collector 尾采样。ParentBased 尊重跨服务传播的
    # 上游采样决定，避免同一链路各段判定不一致
    sampler = ParentBased(root=ALWAYS_ON)

    # TracerProvider
    tracer_provider = TracerProvider(resource=resource, sampler=sampler)

    # Exporter + SpanProcessor
    endpoint_raw = (settings.otel_endpoint or "").strip()
    if not endpoint_raw:
        # 未配置或空串 OTLP endpoint，禁用 tracing（不使用 ConsoleSpanExporter 避免污染控制台）
        logger.info(
            "otel_tracing_disabled",
            message="OTEL_EXPORTER_OTLP_ENDPOINT not configured, tracing disabled",
        )
        _initialized = True
        return
    else:
        # 生产环境：OTLP HTTP
        # OTLPSpanExporter 不会自动追加 /v1/traces，需在 endpoint 中包含完整路径
        endpoint = endpoint_raw.rstrip("/")
        if not endpoint.endswith("/v1/traces"):
            endpoint += "/v1/traces"
        exporter = OTLPSpanExporter(endpoint=endpoint)
        logger.info(
            "otel_tracing_otlp_exporter",
            endpoint=endpoint_raw,
            service_name=settings.otel_service_name,
        )

    tracer_provider.add_span_processor(BatchSpanProcessor(exporter))

    # 注册为全局 TracerProvider
    trace.set_tracer_provider(tracer_provider)

    # 自动 instrument FastAPI 路由（仅 API 进程存在 app 实例）
    if app is not None:
        if _FASTAPI_INSTRUMENTOR_AVAILABLE:
            try:
                FastAPIInstrumentor.instrument_app(app)
                logger.info("otel_fastapi_instrumented")
            except Exception as e:
                logger.warning(
                    "otel_fastapi_instrument_failed",
                    error=str(e),
                    exc_info=True,
                )
        else:
            logger.warning(
                "otel_fastapi_instrumentor_not_available",
                message="opentelemetry-instrumentation-fastapi not installed",
            )

    # 自动 instrument 数据库查询
    if _ASYNCPG_INSTRUMENTOR_AVAILABLE:
        try:
            AsyncPGInstrumentor().instrument()
            logger.info("otel_asyncpg_instrumented")
        except Exception as e:
            logger.warning(
                "otel_asyncpg_instrument_failed",
                error=str(e),
                exc_info=True,
            )
    else:
        logger.warning(
            "otel_asyncpg_instrumentor_not_available",
            message="opentelemetry-instrumentation-asyncpg not installed",
        )

    _initialized = True


def get_tracer(name: str = "ai-town") -> Tracer:
    """获取 tracer。

    OTel SDK 未安装 / 未初始化时返回兜底 NoOp tracer（不崩溃）。

    Args:
        name: tracer 名称（通常为模块/服务名）

    Returns:
        Tracer 实例
    """
    if _OTEL_API_AVAILABLE and trace is not None:
        return trace.get_tracer(name)
    return _NoOpTracer()  # type: ignore[return-value]


F = TypeVar("F", bound=Callable[..., Any])


def _truncate(value: Any, max_len: int = 200) -> str:
    """值转字符串并截断，避免 span 属性过长。"""
    try:
        s = repr(value)
    except Exception:  # noqa: BLE001
        s = "<unrepresentable>"
    if len(s) > max_len:
        return s[:max_len] + "...(truncated)"
    return s


def set_genai_span_attributes(
    *,
    operation: str,
    model: str,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    cached_tokens: int | None = None,
    system: str = "openai",
) -> None:
    """按 OpenTelemetry GenAI Semantic Conventions 向当前活动 span 附加标准属性。"""
    if not _OTEL_API_AVAILABLE or trace is None:
        return
    span = trace.get_current_span()
    if span is None or not span.is_recording():
        return
    span.set_attribute("gen_ai.system", system)
    span.set_attribute("gen_ai.operation.name", operation)
    span.set_attribute("gen_ai.request.model", model)
    if input_tokens is not None:
        span.set_attribute("gen_ai.usage.input_tokens", int(input_tokens))
    if output_tokens is not None:
        span.set_attribute("gen_ai.usage.output_tokens", int(output_tokens))
    if cached_tokens is not None and cached_tokens > 0:
        span.set_attribute("gen_ai.usage.cache_read.input_tokens", int(cached_tokens))


def set_agent_handoff_span_attributes(
    *,
    agent_id: str,
    agent_name: str | None = None,
    protocol_version: str = "1.0.0",
    skill_id: str | None = None,
    tool_name: str | None = None,
    outcome: str | None = None,
) -> None:
    """按 A2A 1.0 + OTel GenAI Agent 语义约定向当前活动 Span 写入结构化 Handoff/工具审计属性。"""
    if not _OTEL_API_AVAILABLE or trace is None:
        return
    span = trace.get_current_span()
    if span is None or not span.is_recording():
        return
    span.set_attribute("gen_ai.agent.id", agent_id)
    if agent_name:
        span.set_attribute("gen_ai.agent.name", agent_name)
    span.set_attribute("a2a.protocol.version", protocol_version)
    if skill_id:
        span.set_attribute("a2a.skill.id", skill_id)
    if tool_name:
        span.set_attribute("gen_ai.tool.name", tool_name)
    if outcome:
        span.set_attribute("gen_ai.tool.status", outcome)


def get_current_traceparent() -> str | None:
    """获取当前活动 Span 的 W3C traceparent 头（未采样或无活动 Span 时返回 None）。"""
    if not _OTEL_API_AVAILABLE or trace is None:
        return None
    span = trace.get_current_span()
    if span is None:
        return None
    ctx = span.get_span_context()
    if ctx is None or not ctx.is_valid:
        return None
    flags = f"{int(ctx.trace_flags):02x}"
    return f"00-{ctx.trace_id:032x}-{ctx.span_id:016x}-{flags}"


def trace_span(name: str) -> Callable[[F], F]:
    """装饰器：为 async 函数添加 span。

    记录：
    - 函数名（code.function）
    - 参数（args.<name>，截断）
    - 返回值类型（result.type）
    - 异常（record_exception）

    通过 ``start_as_current_span`` + contextvars 自动传播 trace context，
    async 函数中跨 await 自动继承父 span。

    Args:
        name: span 名称
    """

    def decorator(func: F) -> F:
        # 在装饰阶段预解析函数签名，避免开启 OTel Tracing 后每次热路径调用重复执行 inspect.signature()
        try:
            cached_sig: inspect.Signature | None = inspect.signature(func)
        except (TypeError, ValueError):
            cached_sig = None

        if inspect.iscoroutinefunction(func):

            @functools.wraps(func)
            async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
                tracer = get_tracer()
                with tracer.start_as_current_span(name) as span:
                    # NoOp tracer / 远端父链未采样时 span 不记录：签名绑定与 repr
                    # 截断纯属浪费，全部属性操作以 is_recording() 为门控保持近零开销
                    recording = span is not None and span.is_recording()
                    if recording:
                        span.set_attribute("code.function", func.__name__)
                        if cached_sig is not None:
                            try:
                                bound = cached_sig.bind(*args, **kwargs)
                                bound.apply_defaults()
                                for arg_name, arg_value in bound.arguments.items():
                                    if arg_name in ("self", "cls"):
                                        continue
                                    if is_sensitive_key(arg_name):
                                        span.set_attribute(f"args.{arg_name}", "***")
                                    else:
                                        span.set_attribute(f"args.{arg_name}", _truncate(arg_value))
                            except (TypeError, ValueError):
                                pass
                    try:
                        result = await func(*args, **kwargs)
                    except Exception as e:
                        if recording:
                            span.record_exception(e)
                        raise
                    if recording:
                        span.set_attribute("result.type", type(result).__name__)
                    return result

            return async_wrapper  # type: ignore[return-value]

        @functools.wraps(func)
        def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
            tracer = get_tracer()
            with tracer.start_as_current_span(name) as span:
                recording = span is not None and span.is_recording()
                if recording:
                    span.set_attribute("code.function", func.__name__)
                    if cached_sig is not None:
                        try:
                            bound = cached_sig.bind(*args, **kwargs)
                            bound.apply_defaults()
                            for arg_name, arg_value in bound.arguments.items():
                                if arg_name in ("self", "cls"):
                                    continue
                                if is_sensitive_key(arg_name):
                                    span.set_attribute(f"args.{arg_name}", "***")
                                else:
                                    span.set_attribute(f"args.{arg_name}", _truncate(arg_value))
                        except (TypeError, ValueError):
                            pass
                try:
                    result = func(*args, **kwargs)
                except Exception as e:
                    if recording:
                        span.record_exception(e)
                    raise
                if recording:
                    span.set_attribute("result.type", type(result).__name__)
                return result

        return sync_wrapper  # type: ignore[return-value]

    return decorator
