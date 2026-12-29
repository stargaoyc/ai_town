"""可插拔 TTS 适配器（兼容 OpenAI Audio Speech API / Fish-Speech / Kokoro / Edge-TTS 代理）。

当 `TTS_PROVIDER=none`（默认）时静默降级不发外部请求；
配置 `TTS_PROVIDER=openai` 后自动使用角色卡的 `voice_preset`（未设则回退 `TTS_DEFAULT_VOICE`）合成语音。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

import httpx
from structlog import get_logger

from src.config import settings

logger = get_logger(__name__)

_MAX_TTS_CHARS = 500
_shared_http_client: httpx.AsyncClient | None = None


def _get_shared_http_client() -> httpx.AsyncClient:
    """复用持久 HTTP 连接池，避免每次语音合成重复 TCP/TLS 握手。"""
    global _shared_http_client
    if _shared_http_client is None or _shared_http_client.is_closed:
        _shared_http_client = httpx.AsyncClient(timeout=30.0)
    return _shared_http_client


async def close_tts_client() -> None:
    """停机时关闭共享 TTS HTTP 连接池。"""
    global _shared_http_client
    if _shared_http_client is not None and not _shared_http_client.is_closed:
        await _shared_http_client.aclose()
    _shared_http_client = None


@dataclass(frozen=True)
class TTSResult:
    """语音合成二进制结果。"""

    audio_bytes: bytes
    content_type: str
    voice: str
    provider: str


class TTSProvider(Protocol):
    """TTS 提供方协议。"""

    name: str

    @property
    def enabled(self) -> bool: ...

    async def synthesize(self, text: str, *, voice: str | None = None, response_format: str = "mp3") -> TTSResult: ...


class DisabledTTSProvider:
    """未配置 TTS 时的安全空实现。"""

    name = "none"

    @property
    def enabled(self) -> bool:
        return False

    async def synthesize(self, text: str, *, voice: str | None = None, response_format: str = "mp3") -> TTSResult:
        del text, voice, response_format
        raise RuntimeError("TTS provider is disabled (set TTS_PROVIDER=openai to enable)")


class OpenAICompatibleTTSProvider:
    """OpenAI `/v1/audio/speech` 协议兼容适配器（支持 OpenAI / Fish-Speech / Kokoro-FastAPI / Edge-TTS 网关）。"""

    name = "openai"

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str = "tts-1",
        default_voice: str = "alloy",
        timeout: float = 30.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.default_voice = default_voice
        self.timeout = timeout

    @property
    def enabled(self) -> bool:
        return bool(self.base_url and self.api_key)

    async def synthesize(self, text: str, *, voice: str | None = None, response_format: str = "mp3") -> TTSResult:
        cleaned = " ".join((text or "").split()).strip()[:_MAX_TTS_CHARS]
        if not cleaned:
            raise ValueError("TTS text cannot be empty")
        fmt = response_format.lower() if response_format.lower() in ("mp3", "opus", "wav", "aac", "flac") else "mp3"
        chosen_voice = (voice or "").strip() or self.default_voice
        endpoint = f"{self.base_url}/audio/speech"

        client = _get_shared_http_client()
        resp = await client.post(
            endpoint,
            json={
                "model": self.model,
                "input": cleaned,
                "voice": chosen_voice,
                "response_format": fmt,
            },
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            timeout=self.timeout,
        )
        resp.raise_for_status()
        if not resp.content:
            raise RuntimeError("TTS upstream returned empty audio payload")
        content_type = (resp.headers.get("content-type") or f"audio/{'mpeg' if fmt == 'mp3' else fmt}").strip()
        if content_type.lower().startswith(("application/json", "text/")):
            raise RuntimeError(f"TTS upstream returned non-audio response ({content_type})")
        logger.info(
            "tts_synthesized",
            provider=self.name,
            voice=chosen_voice,
            chars=len(cleaned),
            bytes=len(resp.content),
        )
        return TTSResult(
            audio_bytes=resp.content,
            content_type=content_type,
            voice=chosen_voice,
            provider=self.name,
        )


def get_tts_provider() -> TTSProvider:
    """按当前配置返回生效的 TTS 适配器实例。"""
    provider = (settings.tts_provider or "none").strip().lower()
    if provider == "openai":
        base_url = (settings.tts_base_url or settings.openai_base_url).strip()
        api_key = (settings.tts_api_key or settings.openai_api_key).strip()
        return OpenAICompatibleTTSProvider(
            base_url=base_url,
            api_key=api_key,
            model=settings.tts_model,
            default_voice=settings.tts_default_voice,
            timeout=settings.tts_timeout_seconds,
        )
    return DisabledTTSProvider()


async def synthesize_character_speech(
    text: str,
    *,
    voice_preset: str | None = None,
    response_format: str = "mp3",
) -> TTSResult:
    """使用角色配置的 voice_preset 合成语音；未启用 TTS 时抛出 RuntimeError。"""
    provider = get_tts_provider()
    if not provider.enabled:
        raise RuntimeError("TTS provider is not enabled")
    return await provider.synthesize(text, voice=voice_preset, response_format=response_format)
