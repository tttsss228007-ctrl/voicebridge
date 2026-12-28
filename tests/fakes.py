from __future__ import annotations

import asyncio
from pathlib import Path

from voicebridge.tts.interface import AudioResult, SynthesisRequest, TTSEngine, TTSError, TTSErrorCode


class FakeTTSEngine(TTSEngine):
    """Controllable in-memory TTS engine for tests (writes a tiny placeholder file)."""

    name = "fake"

    def __init__(self) -> None:
        self.texts: list[str] = []
        self.requests: list[SynthesisRequest] = []
        self.fail_exc: Exception | None = None
        self.fail_texts: set[str] = set()
        self.validate_error: Exception | None = None
        self.warmup_error: Exception | None = None
        self.validated = 0
        self.warmed_up = 0
        self.closed = 0
        self.closed_flag = False
        self.configured: list[tuple[str | None, float | None]] = []
        self.configured_voice: str | None = None
        self.configured_speed: float | None = None
        self.lifecycle: list[str] = []

        self._synth_started = asyncio.Event()
        self._synth_release = asyncio.Event()
        self._synth_release.set()
        self._hold_next = False

    # ---- test controls -------------------------------------------------
    def hold_next_synthesis(self) -> None:
        """Make the next synthesize() call block until release_synthesis() is called."""
        self._hold_next = True
        self._synth_started = asyncio.Event()
        self._synth_release = asyncio.Event()

    async def wait_synthesis_started(self, timeout: float = 3.0) -> None:
        await asyncio.wait_for(self._synth_started.wait(), timeout)

    def release_synthesis(self) -> None:
        self._synth_release.set()

    def reset_signals(self) -> None:
        self._synth_started = asyncio.Event()
        self._synth_release = asyncio.Event()
        self._synth_release.set()
        self._hold_next = False

    # ---- TTSEngine -----------------------------------------------------
    async def configure(self, *, voice: str | None = None, speed: float | None = None) -> None:
        self.lifecycle.append("configure")
        self.configured.append((voice, speed))
        if voice is not None:
            self.configured_voice = voice
        if speed is not None:
            self.configured_speed = speed

    async def validate(self) -> None:
        self.lifecycle.append("validate")
        self.validated += 1
        if self.validate_error is not None:
            raise self.validate_error

    async def warmup(self) -> None:
        self.lifecycle.append("warmup")
        self.warmed_up += 1
        if self.warmup_error is not None:
            raise self.warmup_error

    async def synthesize(self, request: SynthesisRequest) -> AudioResult:
        self.requests.append(request)
        self.texts.append(request.text)
        if self._hold_next:
            self._hold_next = False
            self._synth_started.set()
            await self._synth_release.wait()
        if self.fail_exc is not None:
            raise self.fail_exc
        if request.text in self.fail_texts:
            raise TTSError(TTSErrorCode.SYNTHESIS_FAILED, "fake synthesis failure")
        path = Path(request.output_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"RIFFfake-wav-data")
        return AudioResult(path=path, sample_rate=22050, duration_ms=100)

    async def close(self) -> None:
        self.lifecycle.append("close")
        self.closed += 1
        self.closed_flag = True
