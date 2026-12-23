"""src/observability/langfuse_integration.py 单元测试

覆盖：
- get_langfuse() - 获取 Langfuse 客户端（未配置时返回 None）
- record_llm_trace() - 独立记录函数（优雅降级 + 参数正确调用）

使用 unittest.mock 模拟 Langfuse 客户端，不连接真实 Langfuse 服务器。
"""

from __future__ import annotations

from collections.abc import Iterator
from unittest.mock import MagicMock, patch

import pytest
from pytest import MonkeyPatch

from src.observability import langfuse_integration, langfuse_tracing
from src.observability.langfuse_integration import get_langfuse
from src.observability.langfuse_tracing import (
    bind_chat_context,
    trace_llm_call,
)


@pytest.fixture(autouse=True)
def reset_langfuse_client() -> Iterator[None]:
    """每个测试前后重置全局 langfuse 客户端，避免测试间状态泄漏"""
    old = langfuse_integration._langfuse_client
    old_warned = langfuse_integration._langfuse_unconfigured_warned
    langfuse_integration._langfuse_client = None
    langfuse_integration._langfuse_unconfigured_warned = False
    yield
    langfuse_integration._langfuse_client = old
    langfuse_integration._langfuse_unconfigured_warned = old_warned


@pytest.fixture
def unconfigured_langfuse() -> Iterator[None]:
    """模拟 Langfuse 未配置（host/public_key/secret_key 均为 None）

    项目 .env 可能已配置 langfuse，此 fixture 通过 patch settings
    强制让 setup_langfuse 返回 None，用于测试优雅降级路径。
    """
    with patch.object(langfuse_integration.settings, "langfuse_host", None):
        with patch.object(langfuse_integration.settings, "langfuse_public_key", None):
            with patch.object(langfuse_integration.settings, "langfuse_secret_key", None):
                yield


# ---------------------------------------------------------------------------
# get_langfuse
# ---------------------------------------------------------------------------


def test_get_langfuse_returns_none_when_not_configured(unconfigured_langfuse: None) -> None:
    """未配置时返回 None（settings 中 langfuse_host/public_key/secret_key 可能为 None）"""
    client = get_langfuse()
    assert client is None


def test_get_langfuse_returns_none_when_host_missing() -> None:
    """langfuse_host 为 None 时返回 None"""
    with patch.object(langfuse_integration.settings, "langfuse_host", None):
        with patch.object(langfuse_integration.settings, "langfuse_public_key", "pk"):
            with patch.object(langfuse_integration.settings, "langfuse_secret_key", "sk"):
                client = get_langfuse()
                assert client is None


def test_get_langfuse_returns_none_when_public_key_missing() -> None:
    """langfuse_public_key 为 None 时返回 None"""
    with patch.object(langfuse_integration.settings, "langfuse_host", "http://localhost"):
        with patch.object(langfuse_integration.settings, "langfuse_public_key", None):
            with patch.object(langfuse_integration.settings, "langfuse_secret_key", "sk"):
                client = get_langfuse()
                assert client is None


def test_get_langfuse_returns_none_when_secret_key_missing() -> None:
    """langfuse_secret_key 为 None 时返回 None"""
    with patch.object(langfuse_integration.settings, "langfuse_host", "http://localhost"):
        with patch.object(langfuse_integration.settings, "langfuse_public_key", "pk"):
            with patch.object(langfuse_integration.settings, "langfuse_secret_key", None):
                client = get_langfuse()
                assert client is None


def test_get_langfuse_returns_cached_client() -> None:
    """已初始化的客户端被缓存，重复调用返回同一实例"""
    mock_client = MagicMock()
    langfuse_integration._langfuse_client = mock_client
    # 此时不应再调用 setup_langfuse
    with patch.object(langfuse_integration, "setup_langfuse") as mock_setup:
        client = get_langfuse()
        assert client is mock_client
        mock_setup.assert_not_called()


def _patch_tracing_client(monkeypatch: MonkeyPatch) -> MagicMock:
    """将 langfuse_tracing 的客户端替换为 MagicMock，捕获 trace/generation 调用"""
    client = MagicMock()
    monkeypatch.setattr(langfuse_tracing, "get_langfuse", lambda: client)
    return client


def _reset_tracing_contexts() -> None:
    """隔离 ContextVar：sync 测试共享主线程上下文，须显式清场"""
    langfuse_tracing._tick_trace_id.set(None)
    langfuse_tracing.clear_chat_context()


def test_trace_llm_call_carries_bound_chat_context(monkeypatch: MonkeyPatch) -> None:
    """：绑定会话上下文后，独立 trace 携带 session_id/user_id 并入 metadata"""
    _reset_tracing_contexts()
    client = _patch_tracing_client(monkeypatch)
    bind_chat_context(session_id="conv-1", user_id="qq_123")

    trace_llm_call(model="m", prompt="p", response="r", latency_ms=1)

    trace_kwargs = client.trace.call_args.kwargs
    assert trace_kwargs["session_id"] == "conv-1"
    assert trace_kwargs["user_id"] == "qq_123"
    gen_kwargs = client.trace.return_value.generation.call_args.kwargs
    assert gen_kwargs["metadata"]["session_id"] == "conv-1"
    assert gen_kwargs["metadata"]["user_id"] == "qq_123"


def test_trace_llm_call_without_context_stays_unscoped(monkeypatch: MonkeyPatch) -> None:
    """未绑定时（如 Tick 链路）不携带会话维度，trace 保持无 session"""
    _reset_tracing_contexts()
    client = _patch_tracing_client(monkeypatch)

    trace_llm_call(model="m", prompt="p", response="r", latency_ms=1)

    trace_kwargs = client.trace.call_args.kwargs
    assert trace_kwargs["session_id"] is None
    assert trace_kwargs["user_id"] is None
