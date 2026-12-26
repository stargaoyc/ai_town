"""日志敏感信息脱敏"""

from urllib.parse import urlparse, urlunparse

# 敏感键名模式：键名命中即整值打码。日志管线（logging.mask_sensitive_keys）
# 与追踪脱敏（tracing.trace_span）共用此单一真相源
SENSITIVE_KEY_PATTERNS: tuple[str, ...] = (
    "password",
    "passphrase",
    "secret",
    "api_key",
    "token",
    "authorization",
    "cookie",
    "credential",
    "private_key",
)


def is_sensitive_key(key: str) -> bool:
    """判断字段名是否命中敏感模式"""
    return any(pattern in key.lower() for pattern in SENSITIVE_KEY_PATTERNS)


def sanitize_url(url: str) -> str:
    """脱敏 URL 中的密码

    redis://:password@host:port → redis://***@host:port
    postgresql://user:password@host:port → postgresql://user:***@host:port
    """
    if not url:
        return url
    try:
        parsed = urlparse(url)
        if parsed.password is not None:
            host = parsed.hostname or ""
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            port_part = f":{parsed.port}" if parsed.port is not None else ""
            user_part = parsed.username or ""
            netloc = f"{user_part}:***@{host}{port_part}"
            return urlunparse(parsed._replace(netloc=netloc))
    except Exception:
        pass
    return url
