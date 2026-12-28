from __future__ import annotations

from dataclasses import dataclass

# Pinned revision of the upstream voice repository (rhasspy/piper-voices).
# Pinning makes download URLs reproducible and keeps SHA-256 checksums stable.
HF_REPO = "rhasspy/piper-voices"
HF_REVISION = "6992629d6fdfcf57cbf19cae34e747a532a390f6"
HF_BASE_URL = f"https://huggingface.co/{HF_REPO}/resolve/{HF_REVISION}"


def _voice_url(
    *, lang_family: str, locale: str, name: str, quality: str, filename: str
) -> str:
    return (
        f"{HF_BASE_URL}/{lang_family}/{locale}/{name}/{quality}/{filename}"
    )


@dataclass(frozen=True, slots=True)
class ModelFile:
    filename: str
    url: str
    sha256: str
    size_bytes: int


@dataclass(frozen=True, slots=True)
class VoiceInfo:
    """Metadata for a curated voice model that VoiceBridge knows how to fetch."""

    name: str
    language: str  # ISO 639-1-ish family used by settings.tts.language ("ru")
    locale: str  # e.g. "ru_RU"
    quality: str
    num_speakers: int
    sample_rate: int
    license: str
    license_notes: str
    source_url: str
    files: tuple[ModelFile, ...]

    def file(self, filename: str) -> ModelFile | None:
        for item in self.files:
            if item.filename == filename:
                return item
        return None

    @property
    def model_filename(self) -> str:
        return f"{self.name}.onnx"

    @property
    def config_filename(self) -> str:
        return f"{self.name}.onnx.json"


def _build_voice(
    *,
    name: str,
    voice: str,
    quality: str,
    onnx_sha256: str,
    onnx_size: int,
    json_sha256: str,
    json_size: int,
    license: str,
    license_notes: str,
) -> VoiceInfo:
    locale = "ru_RU"
    lang_family = "ru"
    model_filename = f"{name}.onnx"
    config_filename = f"{name}.onnx.json"
    return VoiceInfo(
        name=name,
        language=lang_family,
        locale=locale,
        quality=quality,
        num_speakers=1,
        sample_rate=22050,
        license=license,
        license_notes=license_notes,
        source_url=(
            f"https://huggingface.co/{HF_REPO}/tree/{HF_REVISION}/"
            f"{lang_family}/{locale}/{voice}/{quality}"
        ),
        files=(
            ModelFile(
                filename=model_filename,
                url=_voice_url(
                    lang_family=lang_family,
                    locale=locale,
                    name=voice,
                    quality=quality,
                    filename=model_filename,
                ),
                sha256=onnx_sha256,
                size_bytes=onnx_size,
            ),
            ModelFile(
                filename=config_filename,
                url=_voice_url(
                    lang_family=lang_family,
                    locale=locale,
                    name=voice,
                    quality=quality,
                    filename=config_filename,
                ),
                sha256=json_sha256,
                size_bytes=json_size,
            ),
        ),
    )


DENIS_VOICE = _build_voice(
    name="ru_RU-denis-medium",
    voice="denis",
    quality="medium",
    onnx_sha256="879bc365cb14d1380e3f5ed6044162ccf54c99f6161871569b7f830aec3ce841",
    onnx_size=63221984,
    json_sha256="5891b94580ae739a8cdc5d17591db6800333f85164d13599aca893883d99b9eb",
    json_size=6196,
    license="CC0-1.0",
    license_notes=(
        "Russian voice; dataset OHF-Voice/voice-datasets (CC0). Fine-tuned from the "
        "rdh base model (CC0)."
    ),
)

DMITRI_VOICE = _build_voice(
    name="ru_RU-dmitri-medium",
    voice="dmitri",
    quality="medium",
    onnx_sha256="9ed9941bac7373f2ec1be36627e0e71a349a59ca5522d4363fd50701db05193a",
    onnx_size=63221984,
    json_sha256="c3741c9c1558fc38e902fd80d39155c32a7d019d7d17e3a43eac66b7bd3fbe09",
    json_size=6197,
    license="CC0-1.0",
    license_notes=(
        "Russian voice; dataset OHF-Voice/voice-datasets (CC0). Fine-tuned from the "
        "U.S. English Hi-Fi TTS base model hi-fi_tts_92 (Hi-Fi TTS, CC BY 4.0, "
        "reader Cori Samuel): attribution to Hi-Fi TTS / Cori Samuel is required."
    ),
)

CATALOG: dict[str, VoiceInfo] = {
    DENIS_VOICE.name: DENIS_VOICE,
    DMITRI_VOICE.name: DMITRI_VOICE,
}

DEFAULT_VOICE = DENIS_VOICE.name
CURATED_VOICES: tuple[str, ...] = tuple(CATALOG)

__all__ = [
    "CATALOG",
    "CURATED_VOICES",
    "DEFAULT_VOICE",
    "DENIS_VOICE",
    "DMITRI_VOICE",
    "HF_REVISION",
    "ModelFile",
    "VoiceInfo",
]
