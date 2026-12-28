from __future__ import annotations

import asyncio
import math
import wave
from pathlib import Path

from voicebridge.tts.interface import AudioResult, SynthesisRequest, TTSEngine, TTSError, TTSErrorCode


class MockTTSEngine(TTSEngine):
    """Development engine: writes a short silent 22.05 kHz mono WAV without external models."""

    name = "mock"
    sample_rate = 22050

    def __init__(self, *, silence_s: float = 0.2) -> None:
        self._silence_s = silence_s

    async def validate(self) -> None:
        return None

    async def warmup(self) -> None:
        return None

    async def synthesize(self, request: SynthesisRequest) -> AudioResult:
        if not request.text.strip():
            raise TTSError(TTSErrorCode.INVALID_REQUEST, "text is empty")
        return await asyncio.to_thread(self._write_silence, request)

    def _write_silence(self, request: SynthesisRequest) -> AudioResult:
        path = Path(request.output_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        frames = int(self.sample_rate * self._silence_s)
        with wave.open(str(path), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(self.sample_rate)
            wav.writeframes(b"\x00\x00" * frames)
        duration_ms = int(math.ceil(self._silence_s * 1000))
        return AudioResult(path=path, sample_rate=self.sample_rate, duration_ms=duration_ms)
