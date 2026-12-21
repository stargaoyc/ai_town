"""开放互操作与语音扩展 API（A2A Agent Card + 可插拔 TTS 语音端点）。

提供：
- GET /.well-known/agent.json：符合 A2A 规范的小镇发现卡片（公开只读）
- GET /api/v1/characters/{character_id}/agent-card：单角色 A2A Agent Card
- GET /api/v1/voice/status：TTS 适配器就绪状态
- POST /api/v1/characters/{character_id}/speak：基于角色 voice_preset 合成语音音频流
"""

from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from structlog import get_logger

from src.auth import get_current_user
from src.config import settings
from src.db.repositories import CharacterRepository
from src.db.session import db as db
from src.security.rate_limit_dep import rate_limit
from src.voice import get_tts_provider, synthesize_character_speech

logger = get_logger(__name__)

router = APIRouter(tags=["interop"])

CurrentUser = Annotated[dict[str, Any], Depends(get_current_user)]


class SpeakRequest(BaseModel):
    """角色语音合成请求。"""

    text: str = Field(..., min_length=1, max_length=500)
    format: str = Field(default="mp3", pattern="^(mp3|opus|wav|aac|flac)$")


def _build_character_card(base_url: str, char: Any, tts_enabled: bool) -> dict[str, Any]:
    cid = str(char.id)
    traits = char.traits if isinstance(char.traits, dict) else {}
    personality = traits.get("personality", [])
    tags = [str(p) for p in personality] if isinstance(personality, list) else []
    output_modes = ["text", "audio"] if tts_enabled else ["text"]
    return {
        "schemaVersion": "0.2.0",
        "name": char.name,
        "description": (char.backstory or f"{char.occupation or '小镇居民'}，生活在 AI Town 虚拟世界中。")[:240],
        "url": f"{base_url}/api/v1/characters/{cid}",
        "version": "0.2.0",
        "capabilities": {
            "streaming": True,
            "pushNotifications": True,
            "stateTransitionHistory": True,
        },
        "defaultInputModes": ["text"],
        "defaultOutputModes": output_modes,
        "skills": [
            {
                "id": "companion-chat",
                "name": f"与 {char.name} 对话",
                "description": f"基于 {char.name} 的真实小镇经历与双时态长期记忆进行连续陪伴对话。",
                "tags": ["companion", "memory", *tags[:4]],
            },
            {
                "id": "world-observation",
                "name": "实时状态与轨迹查询",
                "description": "查询角色在小镇中的实时场景、情绪、计划与近期动态。",
                "tags": ["simulation", "world-state"],
            },
        ],
        "extensions": {
            "characterId": cid,
            "occupation": char.occupation,
            "voicePreset": char.voice_preset or settings.tts_default_voice,
            "endpoints": {
                "restSend": f"{base_url}/api/v1/messages/send",
                "sseStream": f"{base_url}/api/v1/messages/send/stream",
                "wsChat": f"/ws/chat/{cid}",
                "speak": f"{base_url}/api/v1/characters/{cid}/speak" if tts_enabled else None,
            },
        },
    }


@router.get("/.well-known/agent.json", dependencies=[Depends(rate_limit("agent_card", 60, 60))])
async def get_town_agent_card(request: Request) -> dict[str, Any]:
    """A2A 标准服务发现端点：暴露 AI Town 能力矩阵与活跃角色技能目录。"""
    if not settings.a2a_enabled:
        raise HTTPException(status_code=404, detail="A2A discovery is disabled")
    base_url = str(request.base_url).rstrip("/")
    tts = get_tts_provider()
    characters: list[Any] = []
    try:
        async with db.session() as session:
            characters = await CharacterRepository(session).get_active_characters()
    except Exception as exc:
        logger.warning("agent_card_load_characters_failed", error=str(exc))

    return {
        "schemaVersion": "0.2.0",
        "name": "AI Town Multi-Agent Companion World",
        "description": (
            "Event-driven multi-agent virtual town powered by PostgreSQL 18 + pgvector, "
            "Virtual Actor sharding, System 1/2 cognition, bi-temporal memory, and streaming chat."
        ),
        "url": base_url,
        "version": "0.2.0",
        "documentationUrl": f"{base_url}/docs",
        "capabilities": {
            "streaming": True,
            "pushNotifications": True,
            "stateTransitionHistory": True,
        },
        "authentication": {
            "schemes": ["bearer", "apiKey"],
        },
        "defaultInputModes": ["text"],
        "defaultOutputModes": ["text", "audio"] if tts.enabled else ["text"],
        "skills": [
            {
                "id": f"character:{c.id}",
                "name": c.name,
                "description": (c.occupation or "小镇居民") + (f" — {(c.backstory or '')[:80]}" if c.backstory else ""),
                "tags": ["character", "companion"],
            }
            for c in characters[:30]
        ],
        "extensions": {
            "townMap": f"{base_url}/api/v1/town/map",
            "townReplay": f"{base_url}/api/v1/town/replay",
            "activeCharacters": len(characters),
            "ttsEnabled": tts.enabled,
            "ttsProvider": tts.name,
        },
    }


@router.get("/api/v1/characters/{character_id}/agent-card")
async def get_character_agent_card(character_id: str, request: Request) -> dict[str, Any]:
    """获取单个角色的标准化 A2A Agent Card。"""
    if not settings.a2a_enabled:
        raise HTTPException(status_code=404, detail="A2A discovery is disabled")
    try:
        cid = UUID(character_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid UUID format") from None

    async with db.session() as session:
        char = await CharacterRepository(session).get_by_id(cid)
    if char is None:
        raise HTTPException(status_code=404, detail="Character not found")

    base_url = str(request.base_url).rstrip("/")
    return _build_character_card(base_url, char, tts_enabled=get_tts_provider().enabled)


@router.get("/api/v1/voice/status")
async def get_voice_status() -> dict[str, Any]:
    """查询可插拔 TTS 适配器配置与可用状态。"""
    tts = get_tts_provider()
    return {
        "enabled": tts.enabled,
        "provider": tts.name,
        "model": settings.tts_model if tts.enabled else None,
        "default_voice": settings.tts_default_voice,
    }


@router.post(
    "/api/v1/characters/{character_id}/speak",
    dependencies=[Depends(rate_limit("tts_speak", 30, 60))],
)
async def speak_as_character(
    character_id: str,
    _principal: CurrentUser,
    body: Annotated[SpeakRequest, Body(...)],
) -> Response:
    """使用角色卡配置的 voice_preset 将文本合成为音频流（需启用 TTS_PROVIDER）。"""
    try:
        cid = UUID(character_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid UUID format") from None

    provider = get_tts_provider()
    if not provider.enabled:
        raise HTTPException(status_code=503, detail="TTS provider is disabled (configure TTS_PROVIDER=openai)")

    async with db.session() as session:
        char = await CharacterRepository(session).get_by_id(cid)
    if char is None:
        raise HTTPException(status_code=404, detail="Character not found")

    try:
        result = await synthesize_character_speech(
            body.text,
            voice_preset=char.voice_preset,
            response_format=body.format,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except Exception as exc:
        logger.warning("tts_synthesis_failed", character_id=character_id, error=str(exc))
        raise HTTPException(status_code=502, detail="TTS synthesis failed") from None

    return Response(
        content=result.audio_bytes,
        media_type=result.content_type,
        headers={
            "X-Voice-Preset": result.voice,
            "X-TTS-Provider": result.provider,
        },
    )
