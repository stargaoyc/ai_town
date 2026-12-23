"""Langfuse 客户端单例初始化与优雅降级管理。

LLM 生成调用与 Tick 级追踪统一由 `src.observability.langfuse_tracing` 负责。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from structlog import get_logger

from src.config import settings as settings

if TYPE_CHECKING:
    from langfuse import Langfuse

logger = get_logger(__name__)

# 全局 Langfuse 客户端单例与一次性告警守卫（避免未配置时每次 Tick/LLM 调用刷屏 warning）
_langfuse_client: Langfuse | None = None
_langfuse_unconfigured_warned: bool = False

# prompt/response 截断长度
_MAX_TEXT_LENGTH = 2000

# 标记 langfuse 是否可用（未安装时降级）
try:
    from langfuse import Langfuse as _Langfuse

    _LANGFUSE_AVAILABLE = True
except ImportError:
    _Langfuse = None
    _LANGFUSE_AVAILABLE = False


def setup_langfuse() -> Langfuse | None:
    """初始化 Langfuse 客户端（全局单例）

    从 settings 读取 langfuse_host / langfuse_public_key / langfuse_secret_key：
    - langfuse 未安装 → 记录 warning，返回 None
    - 任一配置为 None → 记录 warning，返回 None
    - 创建成功 → 存入全局单例并返回

    Returns:
        Langfuse 客户端实例，或 None（未配置/未安装）
    """
    global _langfuse_client, _langfuse_unconfigured_warned

    if not _LANGFUSE_AVAILABLE:
        if not _langfuse_unconfigured_warned:
            _langfuse_unconfigured_warned = True
            logger.warning(
                "langfuse_not_installed",
                message="langfuse package not installed, skipping initialization",
            )
        return None

    if not settings.langfuse_host or not settings.langfuse_public_key or not settings.langfuse_secret_key:
        if not _langfuse_unconfigured_warned:
            _langfuse_unconfigured_warned = True
            logger.warning(
                "langfuse_not_configured",
                message="langfuse host/public_key/secret_key not set, skipping initialization",
            )
        return None

    _langfuse_unconfigured_warned = False

    try:
        _langfuse_client = _Langfuse(
            host=settings.langfuse_host,
            public_key=settings.langfuse_public_key,
            secret_key=settings.langfuse_secret_key,
        )
        logger.info("langfuse_initialized", host=settings.langfuse_host)
    except Exception:
        logger.error("langfuse_init_failed", exc_info=True)
        _langfuse_client = None

    return _langfuse_client


def get_langfuse() -> Langfuse | None:
    """获取全局 Langfuse 单例，未初始化时按配置尝试初始化一次。"""
    global _langfuse_client
    if _langfuse_client is None:
        return setup_langfuse()
    return _langfuse_client
