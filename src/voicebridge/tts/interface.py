from __future__ import annotations

import math
from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

MIN_SPEED = 0.5
MAX_SPEED = 2.0


class TTSErrorCode(StrEnum):
    MODEL_NOT_FOUND = "MODEL_NOT_FOUND"
    MODEL_INCOMPATIBLE = "MODEL_INCOMPATIBLE"
    ENGINE_NOT_FOUND = "ENGINE_NOT_FOUND"
    SYNTHESIS_FAILED = "SYNTHESIS_FAILED"
    TIMEOUT = "TIMEOUT"
    INVALID_REQUEST = "INVALID_REQUEST"
    NOT_CONFIGURED = "NOT_CONFIGURED"


class TTSError(Exception):
    """Unified TTS error carrying a machine-readable code."""

    def __init__(self, code: TTSErrorCode, message: str = "") -> None:
        self.code = code
        self.message = message or code.value
        super().__init__(f"{code.value}: {self.message}" if message else code.value)


def validate_speed(value: object) -> float:
    """Validate a speech speed multiplier (1.0 = normal). Raises TTSError."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TTSError(TTSErrorCode.INVALID_REQUEST, "speed must be a number")
    speed = float(value)
    if not math.isfinite(speed) or speed < MIN_SPEED or speed > MAX_SPEED:
        raise TTSError(
            TTSErrorCode.INVALID_REQUEST,
            f"speed must be between {MIN_SPEED} and {MAX_SPEED}",
        )
    return speed


@dataclass(frozen=True, slots=True)
class SynthesisRequest:
    text: str
    output_path: Path
    voice: str | None = None
    speed: float | None = None


@dataclass(frozen=True, slots=True)
class AudioResult:
    path: Path
    sample_rate: int | None = None
    duration_ms: int | None = None


class TTSEngine(ABC):
    """Interface implemented by every TTS engine (and by TTSManager as a facade)."""

    name: str = "base"

    async def configure(self, *, voice: str | None = None, speed: float | None = None) -> None:
        """Apply runtime voice preferences persisted in SQLite.

        Engines that support multiple voices/speeds override this; simple engines
        receive per-request values through :class:`SynthesisRequest` anyway.
        """
        return None

    @abstractmethod
    async def validate(self) -> None:
        """Check engine availability, model presence and compatibility. Raises TTSError."""

    @abstractmethod
    async def warmup(self) -> None:
        """Preload resources so the first synthesis is not delayed. Raises TTSError."""

    @abstractmethod
    async def synthesize(self, request: SynthesisRequest) -> AudioResult:
        """Synthesize speech into ``request.output_path``. Raises TTSError."""

    async def close(self) -> None:
        """Release resources. Must be idempotent."""
