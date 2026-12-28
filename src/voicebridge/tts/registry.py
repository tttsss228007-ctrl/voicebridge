from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from voicebridge.tts.catalog import CATALOG, VoiceInfo
from voicebridge.tts.interface import TTSError, TTSErrorCode

_VOICE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_KNOWN_PHONEME_TYPES = frozenset(
    {"espeak", "text", "pinyin", "hebrew", "japanese", "thai", "lithuanian", "rules"}
)
_MIN_SAMPLE_RATE = 4000
_MAX_SAMPLE_RATE = 192000
_HASH_CHUNK_SIZE = 1024 * 1024


def sha256_file(path: Path) -> str:
    """Return the hex SHA-256 digest of a file (streamed)."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        while True:
            chunk = handle.read(_HASH_CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def validate_voice_name(name: str) -> str:
    """Reject empty names, path separators and traversal attempts."""
    if not isinstance(name, str):
        raise TTSError(TTSErrorCode.INVALID_REQUEST, "voice name must be a string")
    cleaned = name.strip()
    if not cleaned or not _VOICE_NAME_RE.match(cleaned):
        raise TTSError(
            TTSErrorCode.INVALID_REQUEST,
            f"invalid voice name {name!r}: expected letters, digits, '.', '_' or '-'",
        )
    return cleaned


@dataclass(frozen=True, slots=True)
class ResolvedVoice:
    name: str
    model_path: Path
    config_path: Path
    source: str  # "bundled" | "user"
    config: dict[str, Any]
    info: VoiceInfo | None = None

    @property
    def sample_rate(self) -> int:
        return int(self.config["audio"]["sample_rate"])

    @property
    def num_speakers(self) -> int:
        return int(self.config.get("num_speakers", 1))


@dataclass(frozen=True, slots=True)
class VoiceListing:
    name: str
    source: str
    model_path: Path
    config_path: Path
    info: VoiceInfo | None

    @property
    def license(self) -> str:
        return self.info.license if self.info is not None else "unknown"


def _parse_config(config_path: Path) -> dict[str, Any]:
    try:
        raw = config_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise TTSError(
            TTSErrorCode.MODEL_INCOMPATIBLE,
            f"cannot read voice config {config_path.name}: {type(exc).__name__}",
        ) from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise TTSError(
            TTSErrorCode.MODEL_INCOMPATIBLE,
            f"voice config {config_path.name} is not valid JSON: {exc.msg}",
        ) from exc
    if not isinstance(data, dict):
        raise TTSError(
            TTSErrorCode.MODEL_INCOMPATIBLE,
            f"voice config {config_path.name} must be a JSON object",
        )
    return data


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise TTSError(TTSErrorCode.MODEL_INCOMPATIBLE, message)


def validate_voice_config(config: dict[str, Any], *, filename: str = "voice config") -> None:
    """Structural compatibility checks before handing a voice to Piper."""
    audio = config.get("audio")
    _require(isinstance(audio, dict), f"{filename}: missing 'audio' section")
    sample_rate = audio.get("sample_rate")  # type: ignore[union-attr]
    _require(
        isinstance(sample_rate, int)
        and not isinstance(sample_rate, bool)
        and _MIN_SAMPLE_RATE <= sample_rate <= _MAX_SAMPLE_RATE,
        f"{filename}: 'audio.sample_rate' must be an integer between "
        f"{_MIN_SAMPLE_RATE} and {_MAX_SAMPLE_RATE}",
    )

    num_symbols = config.get("num_symbols")
    _require(
        isinstance(num_symbols, int) and not isinstance(num_symbols, bool) and num_symbols > 0,
        f"{filename}: 'num_symbols' must be a positive integer",
    )
    num_speakers = config.get("num_speakers", 1)
    _require(
        isinstance(num_speakers, int)
        and not isinstance(num_speakers, bool)
        and num_speakers >= 1,
        f"{filename}: 'num_speakers' must be a positive integer",
    )

    espeak = config.get("espeak")
    _require(
        isinstance(espeak, dict)
        and isinstance(espeak.get("voice"), str)  # type: ignore[union-attr]
        and bool(espeak["voice"].strip()),  # type: ignore[index]
        f"{filename}: 'espeak.voice' must be a non-empty string",
    )

    phoneme_id_map = config.get("phoneme_id_map")
    _require(
        isinstance(phoneme_id_map, dict) and bool(phoneme_id_map),
        f"{filename}: 'phoneme_id_map' must be a non-empty object",
    )

    phoneme_type = config.get("phoneme_type", "espeak")
    _require(
        isinstance(phoneme_type, str) and phoneme_type in _KNOWN_PHONEME_TYPES,
        f"{filename}: unsupported 'phoneme_type' {phoneme_type!r}",
    )


def detect_voice_language(name: str, config: dict[str, Any]) -> str | None:
    """Best-effort language family (e.g. 'ru') derived from config or voice name."""
    language = config.get("language")
    if isinstance(language, dict):
        for key in ("family", "code"):
            value = language.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip().split("_")[0].split("-")[0].lower()
    elif isinstance(language, str) and language.strip():
        return language.strip().split("_")[0].split("-")[0].lower()
    espeak = config.get("espeak")
    if isinstance(espeak, dict):
        voice = espeak.get("voice")
        if isinstance(voice, str) and voice.strip():
            return voice.strip().split("_")[0].split("-")[0].lower()
    if "_" in name:
        return name.split("_", 1)[0].lower()
    return None


class VoiceRegistry:
    """Resolves voice names to validated model/config file pairs.

    Search order: bundled ``models_dir`` first (trusted, checksum-verified when
    listed in the catalog), then ``user_models_dir`` for custom voices.
    Models are never downloaded automatically.
    """

    def __init__(
        self,
        models_dir: Path,
        user_models_dir: Path,
        *,
        language: str = "ru",
        catalog: dict[str, VoiceInfo] | None = None,
    ) -> None:
        self.models_dir = Path(models_dir)
        self.user_models_dir = Path(user_models_dir)
        self.language = language
        self._catalog = CATALOG if catalog is None else catalog
        self._expected_language = language.strip().split("_")[0].lower()

    @property
    def search_dirs(self) -> tuple[tuple[str, Path], ...]:
        return (("bundled", self.models_dir), ("user", self.user_models_dir))

    def catalog_info(self, name: str) -> VoiceInfo | None:
        return self._catalog.get(name)

    def resolve(self, name: str) -> ResolvedVoice:
        cleaned = validate_voice_name(name)
        for source, base_dir in self.search_dirs:
            model_path = base_dir / f"{cleaned}.onnx"
            config_path = base_dir / f"{cleaned}.onnx.json"
            model_exists = model_path.is_file()
            config_exists = config_path.is_file()
            if not model_exists and not config_exists:
                continue
            if not model_exists:
                raise TTSError(
                    TTSErrorCode.MODEL_INCOMPATIBLE,
                    f"voice '{cleaned}' is incomplete: missing {model_path.name}",
                )
            if not config_exists:
                raise TTSError(
                    TTSErrorCode.MODEL_INCOMPATIBLE,
                    f"voice '{cleaned}' is incomplete: missing {config_path.name}",
                )
            if model_path.stat().st_size == 0:
                raise TTSError(
                    TTSErrorCode.MODEL_INCOMPATIBLE,
                    f"voice '{cleaned}': model file {model_path.name} is empty",
                )
            config = _parse_config(config_path)
            try:
                validate_voice_config(config, filename=config_path.name)
            except TTSError as exc:
                raise TTSError(
                    TTSErrorCode.MODEL_INCOMPATIBLE,
                    f"voice '{cleaned}': {exc.message}",
                ) from exc
            detected = detect_voice_language(cleaned, config)
            if detected is not None and detected != self._expected_language:
                raise TTSError(
                    TTSErrorCode.MODEL_INCOMPATIBLE,
                    f"voice '{cleaned}' language '{detected}' does not match "
                    f"configured language '{self._expected_language}'",
                )
            return ResolvedVoice(
                name=cleaned,
                model_path=model_path,
                config_path=config_path,
                source=source,
                config=config,
                info=self._catalog.get(cleaned),
            )
        searched = ", ".join(str(path) for _, path in self.search_dirs)
        raise TTSError(
            TTSErrorCode.MODEL_NOT_FOUND,
            f"voice '{cleaned}' not found in: {searched}",
        )

    def verify_checksum(self, resolved: ResolvedVoice) -> None:
        """Verify files of a cataloged voice against the pinned SHA-256 manifest."""
        info = resolved.info
        if info is None:
            return
        for model_file in info.files:
            path = resolved.model_path.parent / model_file.filename
            if not path.is_file():
                raise TTSError(
                    TTSErrorCode.MODEL_NOT_FOUND,
                    f"voice '{resolved.name}': missing {model_file.filename}",
                )
            size = path.stat().st_size
            if size != model_file.size_bytes:
                raise TTSError(
                    TTSErrorCode.MODEL_INCOMPATIBLE,
                    f"voice '{resolved.name}': size mismatch for {model_file.filename} "
                    f"(expected {model_file.size_bytes}, got {size})",
                )
            actual = sha256_file(path)
            if actual != model_file.sha256:
                raise TTSError(
                    TTSErrorCode.MODEL_INCOMPATIBLE,
                    f"voice '{resolved.name}': checksum mismatch for {model_file.filename}",
                )

    def list_available(self) -> list[VoiceListing]:
        """List model files present on disk (bundled shadows user on name clash)."""
        seen: set[str] = set()
        listings: list[VoiceListing] = []
        for source, base_dir in self.search_dirs:
            if not base_dir.is_dir():
                continue
            try:
                candidates = sorted(base_dir.glob("*.onnx"), key=lambda p: p.name)
            except OSError:
                continue
            for model_path in candidates:
                name = model_path.name[: -len(".onnx")]
                if name in seen:
                    continue
                try:
                    cleaned = validate_voice_name(name)
                except TTSError:
                    continue
                config_path = base_dir / f"{cleaned}.onnx.json"
                if not config_path.is_file():
                    continue
                seen.add(cleaned)
                listings.append(
                    VoiceListing(
                        name=cleaned,
                        source=source,
                        model_path=model_path,
                        config_path=config_path,
                        info=self._catalog.get(cleaned),
                    )
                )
        return listings

    def list_catalog(self) -> list[VoiceInfo]:
        return [self._catalog[name] for name in sorted(self._catalog)]


__all__ = [
    "ResolvedVoice",
    "VoiceListing",
    "VoiceRegistry",
    "detect_voice_language",
    "sha256_file",
    "validate_voice_config",
    "validate_voice_name",
]
