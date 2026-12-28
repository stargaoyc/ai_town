"""Startup security and schema consistency checks."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

from structlog import get_logger

from src.config import settings

logger = get_logger(__name__)

_INSECURE_DEFAULTS: list[tuple[str, str, str]] = [
    ("admin_password", "admin123", "ADMIN_PASSWORD"),
    ("jwt_secret", "your-super-secret-key-change-in-production", "JWT_SECRET"),
    ("api_key", "your-api-key", "API_KEY"),
]

_ONEBOT_TOKEN_WARNED = False

_VECTOR_COLUMNS: tuple[tuple[str, str], ...] = (
    ("memory_episodes", "embedding"),
    ("reflections", "embedding"),
    ("person_memory_entries", "embedding"),
)

_PROBE_TEXT = "embedding dimension probe"


def _is_production() -> bool:
    """大小写与空白无关地判定生产环境，防止 ENVIRONMENT=Production 绕过安全 fail-fast 检查。"""
    return (settings.environment or "").strip().lower() == "production"


def check_onebot_access_token() -> None:
    """Fail fast in production when OneBot reverse WebSocket lacks an access token."""
    global _ONEBOT_TOKEN_WARNED

    if settings.onebot_access_token:
        return
    if _is_production():
        logger.error("onebot_access_token_missing_blocked")
        raise RuntimeError("ONEBOT_ACCESS_TOKEN must be set when ENVIRONMENT=production")
    if not _ONEBOT_TOKEN_WARNED:
        _ONEBOT_TOKEN_WARNED = True
        logger.warning("onebot_access_token_missing")


def check_default_secrets() -> None:
    """Reject placeholder credentials in production; warn in development."""
    for field, default, label in _INSECURE_DEFAULTS:
        value = getattr(settings, field, None)
        if value != default:
            continue
        if _is_production():
            logger.error("insecure_default_secret_blocked", secret=label)
            raise RuntimeError(f"{label} must be changed from the default in production mode")
        logger.warning(
            "insecure_default_secret",
            secret=label,
            message=f"{label} is using an insecure default value in development mode",
        )


def check_cors_origins() -> None:
    """Require explicit non-wildcard CORS origins in production."""
    origins = [o.strip() for o in settings.cors_origins.split(",") if o.strip()]
    if not origins:
        if _is_production():
            logger.error("cors_origins_missing_blocked")
            raise RuntimeError("CORS_ORIGINS must be set when ENVIRONMENT=production")
        logger.warning("cors_origins_not_configured_dev")
        return
    if "*" in origins:
        if _is_production():
            logger.error("cors_wildcard_blocked")
            raise RuntimeError("CORS_ORIGINS cannot contain '*' when allow_credentials=True in production")
        logger.warning("cors_wildcard_in_dev")


async def check_embedding_dim(session_factory: Callable[[], AbstractAsyncContextManager[Any]]) -> None:
    """Verify all physical pgvector halfvec columns match settings.embedding_dim."""
    from sqlalchemy import text

    mismatches: list[str] = []
    async with session_factory() as session:
        for table, column in _VECTOR_COLUMNS:
            result = await session.execute(
                text(
                    "SELECT format_type(a.atttypid, a.atttypmod) FROM pg_attribute a "
                    "WHERE a.attrelid = CAST(:table AS regclass) AND a.attname = :column AND NOT a.attisdropped"
                ),
                {"table": table, "column": column},
            )
            type_str = result.scalar_one_or_none()
            if type_str is None or "(" not in str(type_str):
                logger.warning("embedding_dim_check_skipped", table=table, column=column, type_str=type_str)
                continue
            physical = int(str(type_str).split("(")[1].rstrip(")"))
            if physical != settings.embedding_dim:
                mismatches.append(f"{table}.{column} is {type_str}")
    if mismatches:
        raise RuntimeError(f"EMBEDDING_DIM={settings.embedding_dim} mismatch: {'; '.join(mismatches)}")
    logger.info("embedding_dim_check_passed", dim=settings.embedding_dim, columns=len(_VECTOR_COLUMNS))


async def probe_embedding_dimension(llm_client: Any) -> None:
    """Probe the configured embedding model to confirm output dimension matches EMBEDDING_DIM."""
    from src.observability.metrics import EMBEDDING_PROBE_TOTAL

    if not settings.embedding_probe_enabled:
        logger.info("embedding_probe_disabled", model=settings.model_embedding)
        return

    try:
        probe_vec = await llm_client.embed(_PROBE_TEXT)
    except Exception as e:
        EMBEDDING_PROBE_TOTAL.labels(status="unavailable").inc()
        logger.warning("embedding_probe_unavailable", model=settings.model_embedding, error=str(e))
        return

    if len(probe_vec) != settings.embedding_dim:
        EMBEDDING_PROBE_TOTAL.labels(status="dimension_mismatch").inc()
        raise RuntimeError(
            f"MODEL_EMBEDDING={settings.model_embedding} returned dim={len(probe_vec)}, "
            f"expected EMBEDDING_DIM={settings.embedding_dim}"
        )

    EMBEDDING_PROBE_TOTAL.labels(status="ok").inc()
    logger.info("embedding_probe_passed", model=settings.model_embedding, dim=settings.embedding_dim)
