from __future__ import annotations

import logging
from dataclasses import dataclass

from voicebridge.config.settings import TTSSettings
from voicebridge.storage.repositories import SettingsRepository
from voicebridge.tts.interface import TTSError, validate_speed

log = logging.getLogger(__name__)

KEY_ENGINE = "tts.engine"
KEY_VOICE = "tts.voice"
KEY_SPEED = "tts.speed"
TTS_SETTING_KEYS: tuple[str, ...] = (KEY_ENGINE, KEY_VOICE, KEY_SPEED)


@dataclass(frozen=True, slots=True)
class EffectiveTTSSettings:
    engine: str
    voice: str
    speed: float

    def as_dict(self) -> dict[str, object]:
        return {"engine": self.engine, "voice": self.voice, "speed": self.speed}


class TTSSettingsStore:
    """Voice preferences persisted in SQLite.

    On first start the values are seeded from the YAML/ENV configuration. After
    that the persisted voice and speed take priority over the config file; the
    engine is a deployment concern (the required package must be installed) so
    the configured engine always wins and the stored value mirrors it.
    """

    def __init__(self, repo: SettingsRepository, defaults: TTSSettings) -> None:
        self._repo = repo
        self._defaults = defaults

    @property
    def defaults(self) -> TTSSettings:
        return self._defaults

    async def load_or_seed(self) -> EffectiveTTSSettings:
        stored = await self._repo.get_many(TTS_SETTING_KEYS)
        engine = await self._resolve_engine(stored)
        voice = await self._resolve_voice(stored)
        speed = await self._resolve_speed(stored)
        return EffectiveTTSSettings(engine=engine, voice=voice, speed=speed)

    async def _resolve_engine(self, stored: dict[str, object]) -> str:
        configured = self._defaults.engine.strip()
        if KEY_ENGINE not in stored:
            await self._repo.set(KEY_ENGINE, configured)
            return configured
        raw = stored[KEY_ENGINE]
        if not isinstance(raw, str) or not raw.strip():
            log.warning("Persisted setting %s is invalid; resetting to %r", KEY_ENGINE, configured)
            await self._repo.set(KEY_ENGINE, configured)
            return configured
        persisted = raw.strip()
        if persisted.lower() != configured.lower():
            log.warning(
                "Persisted %s=%r differs from configured engine %r; using configured engine",
                KEY_ENGINE,
                persisted,
                configured,
            )
            await self._repo.set(KEY_ENGINE, configured)
        elif persisted != configured:
            await self._repo.set(KEY_ENGINE, configured)
        return configured

    async def _resolve_voice(self, stored: dict[str, object]) -> str:
        default_voice = self._defaults.voice.strip()
        if KEY_VOICE not in stored:
            await self._repo.set(KEY_VOICE, default_voice)
            return default_voice
        raw = stored[KEY_VOICE]
        if not isinstance(raw, str) or not raw.strip():
            log.warning("Persisted setting %s is invalid; resetting to %r", KEY_VOICE, default_voice)
            await self._repo.set(KEY_VOICE, default_voice)
            return default_voice
        voice = raw.strip()
        if voice != raw:
            await self._repo.set(KEY_VOICE, voice)
        return voice

    async def _resolve_speed(self, stored: dict[str, object]) -> float:
        default_speed = float(self._defaults.speed)
        if KEY_SPEED not in stored:
            await self._repo.set(KEY_SPEED, default_speed)
            return default_speed
        raw = stored[KEY_SPEED]
        try:
            speed = validate_speed(raw)
        except TTSError:
            log.warning("Persisted setting %s is invalid; resetting to %r", KEY_SPEED, default_speed)
            await self._repo.set(KEY_SPEED, default_speed)
            return default_speed
        if isinstance(raw, int) and not isinstance(raw, bool):
            await self._repo.set(KEY_SPEED, speed)
        return speed

    # ---- explicit updates (future commands/API) -------------------------
    async def set_voice(self, voice: str) -> None:
        cleaned = voice.strip()
        if not cleaned:
            raise ValueError("voice must not be empty")
        await self._repo.set(KEY_VOICE, cleaned)

    async def set_speed(self, speed: float) -> None:
        await self._repo.set(KEY_SPEED, validate_speed(speed))

    async def set_engine(self, engine: str) -> None:
        cleaned = engine.strip()
        if not cleaned:
            raise ValueError("engine must not be empty")
        await self._repo.set(KEY_ENGINE, cleaned)


__all__ = [
    "KEY_ENGINE",
    "KEY_SPEED",
    "KEY_VOICE",
    "TTS_SETTING_KEYS",
    "EffectiveTTSSettings",
    "TTSSettingsStore",
]
