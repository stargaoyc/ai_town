"""语音合成（TTS）可插拔适配层，激活角色卡中的 voice_preset 配置。"""

from src.voice.tts import (
    DisabledTTSProvider,
    OpenAICompatibleTTSProvider,
    TTSResult,
    close_tts_client,
    get_tts_provider,
    synthesize_character_speech,
)

__all__ = [
    "DisabledTTSProvider",
    "OpenAICompatibleTTSProvider",
    "TTSResult",
    "close_tts_client",
    "get_tts_provider",
    "synthesize_character_speech",
]
