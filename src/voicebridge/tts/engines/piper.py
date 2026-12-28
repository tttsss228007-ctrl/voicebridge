from __future__ import annotations

import asyncio
import importlib
import io
import logging
import os
import threading
import uuid
import wave
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from voicebridge.tts.catalog import DEFAULT_VOICE
from voicebridge.tts.interface import (
    AudioResult,
    SynthesisRequest,
    TTSEngine,
    TTSError,
    TTSErrorCode,
    validate_speed,
)
from voicebridge.tts.registry import ResolvedVoice, VoiceRegistry, validate_voice_name

log = logging.getLogger(__name__)

DEFAULT_SENTENCE_SILENCE_S = 0.2
WARMUP_TEXT = "Проверка связи."


@dataclass(frozen=True, slots=True)
class _SynthesisConfig:
    """Duck-typed equivalent of piper_tts.SynthesisConfig.

    Passing our own object keeps this module importable (and testable without
    real ONNX models) even when the optional ``piper-tts`` package is missing.
    """

    length_scale: float
    sentence_silence: float = DEFAULT_SENTENCE_SILENCE_S
    speaker_id: int | None = None
    noise_scale: float | None = None
    noise_w_scale: float | None = None
    normalize_audio: bool = True
    volume: float = 1.0


@dataclass(frozen=True, slots=True)
class _LoadedVoice:
    voice: Any
    sample_rate: int
    model_path: Path


VoiceLoader = Callable[[Path, Path], Any]


class PiperTTSEngine(TTSEngine):
    """Local Russian TTS backed by Piper (piper-tts, ONNX Runtime, espeak-ng).

    - Voice models are resolved by :class:`VoiceRegistry` from the bundled
      directory first, then the user models directory; nothing is downloaded.
    - Cataloged voices are verified against the pinned SHA-256 manifest.
    - Loaded models are cached; synthesis runs in a worker thread.
    - ``speed`` maps to Piper's ``length_scale = 1 / speed`` (speed > 1 is faster).
    """

    name = "piper"

    def __init__(
        self,
        *,
        default_voice: str = DEFAULT_VOICE,
        voices_dir: Path = Path("models"),
        user_voices_dir: Path = Path("data/models"),
        language: str = "ru",
        default_speed: float = 1.0,
        registry: VoiceRegistry | None = None,
        voice_loader: VoiceLoader | None = None,
    ) -> None:
        self._voice = validate_voice_name(default_voice)
        self._speed = validate_speed(default_speed)
        self._registry = registry or VoiceRegistry(
            voices_dir, user_voices_dir, language=language
        )
        self._voice_loader = voice_loader
        self._voices: dict[str, _LoadedVoice] = {}
        self._verified: set[str] = set()
        self._load_lock = asyncio.Lock()

    # ---- introspection -------------------------------------------------
    @property
    def voice(self) -> str:
        return self._voice

    @property
    def speed(self) -> float:
        return self._speed

    @property
    def loaded_voices(self) -> tuple[str, ...]:
        return tuple(sorted(self._voices))

    @property
    def registry(self) -> VoiceRegistry:
        return self._registry

    # ---- configuration -------------------------------------------------
    async def configure(self, *, voice: str | None = None, speed: float | None = None) -> None:
        if voice is not None:
            self._voice = validate_voice_name(voice)
        if speed is not None:
            self._speed = validate_speed(speed)

    # ---- validation / warmup -------------------------------------------
    def _ensure_piper_available(self) -> None:
        if self._voice_loader is not None:
            return
        try:
            importlib.import_module("piper_tts")
        except Exception as exc:  # noqa: BLE001 - missing package or native library error
            raise TTSError(
                TTSErrorCode.ENGINE_NOT_FOUND,
                f"piper-tts is not available: {type(exc).__name__}: {exc}",
            ) from exc

    def _validate_voice_sync(self, voice_name: str) -> ResolvedVoice:
        resolved = self._registry.resolve(voice_name)
        if voice_name not in self._verified:
            self._registry.verify_checksum(resolved)
            self._verified.add(voice_name)
        return resolved

    async def validate(self) -> None:
        self._ensure_piper_available()
        await asyncio.to_thread(self._validate_voice_sync, self._voice)

    def _default_loader(self, model_path: Path, config_path: Path) -> Any:
        try:
            piper_tts = importlib.import_module("piper_tts")
        except Exception as exc:  # noqa: BLE001
            raise TTSError(
                TTSErrorCode.ENGINE_NOT_FOUND,
                f"piper-tts is not available: {type(exc).__name__}",
            ) from exc
        try:
            return piper_tts.PiperVoice.load(model_path, config_path=config_path)
        except TTSError:
            raise
        except Exception as exc:  # noqa: BLE001 - ONNX Runtime / config errors
            raise TTSError(
                TTSErrorCode.MODEL_INCOMPATIBLE,
                f"failed to load voice model '{model_path.name}': "
                f"{type(exc).__name__}: {exc}",
            ) from exc

    def _load_voice_sync(self, voice_name: str) -> _LoadedVoice:
        resolved = self._validate_voice_sync(voice_name)
        loader = self._voice_loader or self._default_loader
        try:
            voice = loader(resolved.model_path, resolved.config_path)
        except TTSError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise TTSError(
                TTSErrorCode.MODEL_INCOMPATIBLE,
                f"failed to load voice model '{voice_name}': {type(exc).__name__}: {exc}",
            ) from exc
        sample_rate = resolved.sample_rate
        voice_config = getattr(voice, "config", None)
        config_rate = getattr(voice_config, "sample_rate", None)
        if (
            isinstance(config_rate, int)
            and not isinstance(config_rate, bool)
            and config_rate > 0
        ):
            sample_rate = config_rate
        return _LoadedVoice(voice=voice, sample_rate=sample_rate, model_path=resolved.model_path)

    async def _get_voice(self, voice_name: str) -> _LoadedVoice:
        cached = self._voices.get(voice_name)
        if cached is not None:
            return cached
        async with self._load_lock:
            cached = self._voices.get(voice_name)
            if cached is not None:
                return cached
            loaded = await asyncio.to_thread(self._load_voice_sync, voice_name)
            self._voices[voice_name] = loaded
            return loaded

    def _warmup_sync(self, loaded: _LoadedVoice, speed: float) -> None:
        buffer = io.BytesIO()
        syn_config = _SynthesisConfig(length_scale=1.0 / speed)
        try:
            with wave.open(buffer, "wb") as wav:
                loaded.voice.synthesize_wav(WARMUP_TEXT, wav, syn_config=syn_config)
        except TTSError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise TTSError(
                TTSErrorCode.SYNTHESIS_FAILED,
                f"piper warmup failed: {type(exc).__name__}: {exc}",
            ) from exc

    async def warmup(self) -> None:
        loaded = await self._get_voice(self._voice)
        await asyncio.to_thread(self._warmup_sync, loaded, self._speed)

    # ---- synthesis -----------------------------------------------------
    async def synthesize(self, request: SynthesisRequest) -> AudioResult:
        if not isinstance(request.text, str) or not request.text.strip():
            raise TTSError(TTSErrorCode.INVALID_REQUEST, "text is empty")
        speed = validate_speed(self._speed if request.speed is None else request.speed)
        voice_name = (
            self._voice if request.voice is None else validate_voice_name(request.voice)
        )
        loaded = await self._get_voice(voice_name)
        output_path = Path(request.output_path)
        try:
            output_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise TTSError(
                TTSErrorCode.SYNTHESIS_FAILED,
                f"cannot create output directory: {type(exc).__name__}",
            ) from exc
        cancel_event = threading.Event()
        try:
            result = await asyncio.to_thread(
                self._synthesize_sync, loaded, request.text, speed, output_path, cancel_event
            )
        except asyncio.CancelledError:
            cancel_event.set()
            raise
        if result is None:
            raise TTSError(TTSErrorCode.SYNTHESIS_FAILED, "synthesis was cancelled")
        return result

    def _synthesize_sync(
        self,
        loaded: _LoadedVoice,
        text: str,
        speed: float,
        output_path: Path,
        cancel_event: threading.Event,
    ) -> AudioResult | None:
        temp_path = output_path.with_name(
            f".{output_path.name}.{uuid.uuid4().hex}.part"
        )
        try:
            syn_config = _SynthesisConfig(length_scale=1.0 / speed)
            with wave.open(str(temp_path), "wb") as wav:
                loaded.voice.synthesize_wav(text, wav, syn_config=syn_config)
            if cancel_event.is_set():
                return None
            with wave.open(str(temp_path), "rb") as wav:
                frames = wav.getnframes()
                sample_rate = wav.getframerate()
            if frames <= 0 or sample_rate <= 0:
                raise TTSError(
                    TTSErrorCode.SYNTHESIS_FAILED,
                    "piper produced no audio (empty text or unsupported symbols)",
                )
            if cancel_event.is_set():
                return None
            os.replace(temp_path, output_path)
            duration_ms = int(round(frames * 1000 / sample_rate))
            return AudioResult(
                path=output_path, sample_rate=sample_rate, duration_ms=duration_ms
            )
        except TTSError:
            raise
        except Exception as exc:  # noqa: BLE001 - any engine error is a synthesis failure
            raise TTSError(
                TTSErrorCode.SYNTHESIS_FAILED,
                f"piper synthesis failed: {type(exc).__name__}: {exc}",
            ) from exc
        finally:
            if temp_path.exists():
                try:
                    temp_path.unlink()
                except OSError:
                    pass

    async def close(self) -> None:
        self._voices.clear()
        self._verified.clear()


__all__ = ["DEFAULT_SENTENCE_SILENCE_S", "PiperTTSEngine", "WARMUP_TEXT"]
