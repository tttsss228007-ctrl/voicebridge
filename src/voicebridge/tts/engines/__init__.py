from __future__ import annotations

from voicebridge.config.settings import TTSSettings
from voicebridge.tts.engines.mock import MockTTSEngine
from voicebridge.tts.interface import TTSEngine, TTSError, TTSErrorCode


def create_tts_engine(settings: TTSSettings) -> TTSEngine:
    """Create the configured TTS engine (mock or piper)."""
    name = settings.engine.lower()
    if name == "mock":
        return MockTTSEngine()
    if name == "piper":
        # Imported lazily so ``voicebridge`` works without the optional piper extra.
        from voicebridge.tts.engines.piper import PiperTTSEngine

        return PiperTTSEngine(
            default_voice=settings.voice,
            voices_dir=settings.models_dir,
            user_voices_dir=settings.user_models_dir,
            language=settings.language,
            default_speed=settings.speed,
        )
    raise TTSError(
        TTSErrorCode.ENGINE_NOT_FOUND,
        f"TTS engine '{settings.engine}' is not registered (available: mock, piper)",
    )


__all__ = ["MockTTSEngine", "create_tts_engine"]
