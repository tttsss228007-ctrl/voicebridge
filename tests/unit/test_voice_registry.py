from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

import pytest

from voicebridge.tts.catalog import (
    CATALOG,
    CURATED_VOICES,
    DEFAULT_VOICE,
    DENIS_VOICE,
    DMITRI_VOICE,
    HF_REVISION,
    ModelFile,
    VoiceInfo,
)
from voicebridge.tts.interface import TTSError, TTSErrorCode
from voicebridge.tts.registry import VoiceRegistry, sha256_file, validate_voice_config


def sample_config(**overrides: Any) -> dict[str, Any]:
    config: dict[str, Any] = {
        "audio": {"sample_rate": 22050},
        "espeak": {"voice": "ru"},
        "phoneme_type": "espeak",
        "language": {"code": "ru_RU", "family": "ru"},
        "num_symbols": 100,
        "num_speakers": 1,
        "phoneme_id_map": {"_": [0], "^": [1]},
        "inference": {"noise_scale": 0.5, "length_scale": 1.0, "noise_w": 0.333},
    }
    for key, value in overrides.items():
        config[key] = value
    return config


def write_voice(
    directory: Path,
    name: str = "ru_RU-test-medium",
    *,
    model_bytes: bytes = b"ONNX-MODEL-DATA",
    config: dict[str, Any] | None = None,
    config_text: str | None = None,
    write_model: bool = True,
    write_config: bool = True,
) -> tuple[Path, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    model_path = directory / f"{name}.onnx"
    config_path = directory / f"{name}.onnx.json"
    if write_model:
        model_path.write_bytes(model_bytes)
    if write_config:
        if config_text is not None:
            config_path.write_text(config_text, encoding="utf-8")
        else:
            config_path.write_text(
                json.dumps(sample_config() if config is None else config), encoding="utf-8"
            )
    return model_path, config_path


def tiny_catalog_voice(
    directory: Path,
    name: str = "ru_RU-test-medium",
    *,
    license: str = "CC0-1.0",
    model_bytes: bytes = b"ONNX-MODEL-DATA",
    config: dict[str, Any] | None = None,
) -> tuple[dict[str, VoiceInfo], bytes, bytes]:
    cfg_bytes = json.dumps(sample_config() if config is None else config).encode("utf-8")
    model_path, config_path = write_voice(
        directory, name, model_bytes=model_bytes, config_text=cfg_bytes.decode("utf-8")
    )
    info = VoiceInfo(
        name=name,
        language="ru",
        locale="ru_RU",
        quality="medium",
        num_speakers=1,
        sample_rate=22050,
        license=license,
        license_notes="test voice",
        source_url="https://example.invalid/voice",
        files=(
            ModelFile(
                filename=f"{name}.onnx",
                url="https://example.invalid/model.onnx",
                sha256=sha256_file(model_path),
                size_bytes=len(model_bytes),
            ),
            ModelFile(
                filename=f"{name}.onnx.json",
                url="https://example.invalid/config.json",
                sha256=hashlib.sha256(cfg_bytes).hexdigest(),
                size_bytes=len(cfg_bytes),
            ),
        ),
    )
    return {name: info}, model_bytes, cfg_bytes


# ---- catalog ---------------------------------------------------------------
def test_catalog_contains_two_curated_russian_voices() -> None:
    assert CURATED_VOICES == ("ru_RU-denis-medium", "ru_RU-dmitri-medium")
    assert DEFAULT_VOICE == "ru_RU-denis-medium"
    assert set(CATALOG) == set(CURATED_VOICES)
    for info in CATALOG.values():
        assert info.language == "ru"
        assert info.locale == "ru_RU"
        assert info.quality == "medium"
        assert info.sample_rate == 22050
        assert info.num_speakers == 1
        assert info.license == "CC0-1.0"
        assert len(info.files) == 2
        names = {item.filename for item in info.files}
        assert names == {f"{info.name}.onnx", f"{info.name}.onnx.json"}
        for item in info.files:
            assert re.fullmatch(r"[0-9a-f]{64}", item.sha256)
            assert item.size_bytes > 0
            assert item.url.startswith(
                f"https://huggingface.co/rhasspy/piper-voices/resolve/{HF_REVISION}/"
            )
            assert item.url.endswith(item.filename)
        model = info.file(f"{info.name}.onnx")
        assert model is not None and model.size_bytes > 60_000_000


def test_catalog_licenses_and_attribution() -> None:
    assert "CC0" in DENIS_VOICE.license_notes
    assert "hi-fi_tts_92" in DMITRI_VOICE.license_notes
    assert "CC BY 4.0" in DMITRI_VOICE.license_notes
    assert "Cori Samuel" in DMITRI_VOICE.license_notes
    # No non-commercial or unknown-license voices are curated.
    for info in CATALOG.values():
        assert "NC" not in info.license
        assert info.license != "unknown"


# ---- name validation -------------------------------------------------------
@pytest.mark.parametrize(
    "name",
    ["", "   ", "../evil", "a/b", "a\\b", "..", ".hidden", "voice name", "голос", "x\ny"],
)
def test_invalid_voice_names_are_rejected(tmp_path: Path, name: str) -> None:
    registry = VoiceRegistry(tmp_path / "m", tmp_path / "u")
    with pytest.raises(TTSError) as exc_info:
        registry.resolve(name)
    assert exc_info.value.code is TTSErrorCode.INVALID_REQUEST


def test_valid_voice_name_is_trimmed(tmp_path: Path) -> None:
    write_voice(tmp_path / "m", "ru_RU-test-medium")
    registry = VoiceRegistry(tmp_path / "m", tmp_path / "u")
    resolved = registry.resolve("  ru_RU-test-medium  ")
    assert resolved.name == "ru_RU-test-medium"


# ---- resolution ------------------------------------------------------------
def test_resolve_prefers_bundled_over_user_and_falls_back_to_user(tmp_path: Path) -> None:
    bundled = tmp_path / "bundled"
    user = tmp_path / "user"
    b_model, _ = write_voice(bundled, "ru_RU-test-medium", model_bytes=b"BUNDLED")
    u_model, _ = write_voice(user, "ru_RU-test-medium", model_bytes=b"USER")
    registry = VoiceRegistry(bundled, user, catalog={})

    resolved = registry.resolve("ru_RU-test-medium")
    assert resolved.source == "bundled"
    assert resolved.model_path == b_model
    assert resolved.sample_rate == 22050
    assert resolved.num_speakers == 1
    assert resolved.info is None

    # A custom user voice is found in the user directory.
    custom_dir = user
    write_voice(custom_dir, "ru_RU-custom-low", model_bytes=b"CUSTOM")
    custom = registry.resolve("ru_RU-custom-low")
    assert custom.source == "user"
    assert custom.model_path == custom_dir / "ru_RU-custom-low.onnx"

    # Without bundled files the user copy is used.
    b_model.unlink()
    (bundled / "ru_RU-test-medium.onnx.json").unlink()
    fallback = registry.resolve("ru_RU-test-medium")
    assert fallback.source == "user"
    assert fallback.model_path == u_model


def test_resolve_missing_voice_mentions_search_directories(tmp_path: Path) -> None:
    registry = VoiceRegistry(tmp_path / "m", tmp_path / "u")
    with pytest.raises(TTSError) as exc_info:
        registry.resolve("ru_RU-absent-medium")
    assert exc_info.value.code is TTSErrorCode.MODEL_NOT_FOUND
    assert str(tmp_path / "m") in exc_info.value.message
    assert str(tmp_path / "u") in exc_info.value.message


def test_resolve_rejects_incomplete_voice(tmp_path: Path) -> None:
    registry = VoiceRegistry(tmp_path / "m", tmp_path / "u")
    write_voice(tmp_path / "m", "ru_RU-noconfig-medium", write_config=False)
    with pytest.raises(TTSError) as exc_info:
        registry.resolve("ru_RU-noconfig-medium")
    assert exc_info.value.code is TTSErrorCode.MODEL_INCOMPATIBLE
    assert "missing ru_RU-noconfig-medium.onnx.json" in exc_info.value.message

    write_voice(tmp_path / "m", "ru_RU-nomodel-medium", write_model=False)
    with pytest.raises(TTSError) as exc_info:
        registry.resolve("ru_RU-nomodel-medium")
    assert exc_info.value.code is TTSErrorCode.MODEL_INCOMPATIBLE
    assert "missing ru_RU-nomodel-medium.onnx" in exc_info.value.message

    write_voice(tmp_path / "m", "ru_RU-empty-medium", model_bytes=b"")
    with pytest.raises(TTSError) as exc_info:
        registry.resolve("ru_RU-empty-medium")
    assert exc_info.value.code is TTSErrorCode.MODEL_INCOMPATIBLE
    assert "empty" in exc_info.value.message


def test_resolve_rejects_invalid_json_and_non_object_config(tmp_path: Path) -> None:
    registry = VoiceRegistry(tmp_path / "m", tmp_path / "u")
    write_voice(tmp_path / "m", "ru_RU-badjson-medium", config_text="{not json")
    with pytest.raises(TTSError) as exc_info:
        registry.resolve("ru_RU-badjson-medium")
    assert exc_info.value.code is TTSErrorCode.MODEL_INCOMPATIBLE
    assert "not valid JSON" in exc_info.value.message

    write_voice(tmp_path / "m", "ru_RU-listjson-medium", config_text="[1, 2, 3]")
    with pytest.raises(TTSError) as exc_info:
        registry.resolve("ru_RU-listjson-medium")
    assert exc_info.value.code is TTSErrorCode.MODEL_INCOMPATIBLE
    assert "JSON object" in exc_info.value.message


@pytest.mark.parametrize(
    ("override", "expected"),
    [
        ({"audio": "loud"}, "audio"),
        ({"audio": {"sample_rate": 0}}, "audio.sample_rate"),
        ({"audio": {"sample_rate": "22050"}}, "audio.sample_rate"),
        ({"audio": {"sample_rate": 999999}}, "audio.sample_rate"),
        ({"num_symbols": 0}, "num_symbols"),
        ({"num_symbols": "100"}, "num_symbols"),
        ({"num_speakers": 0}, "num_speakers"),
        ({"num_speakers": True}, "num_speakers"),
        ({"espeak": {"voice": ""}}, "espeak.voice"),
        ({"espeak": "ru"}, "espeak.voice"),
        ({"phoneme_id_map": {}}, "phoneme_id_map"),
        ({"phoneme_id_map": ["_"]}, "phoneme_id_map"),
        ({"phoneme_type": "telepathy"}, "phoneme_type"),
    ],
)
def test_resolve_rejects_incompatible_config(
    tmp_path: Path, override: dict[str, Any], expected: str
) -> None:
    registry = VoiceRegistry(tmp_path / "m", tmp_path / "u")
    write_voice(tmp_path / "m", "ru_RU-broken-medium", config=sample_config(**override))
    with pytest.raises(TTSError) as exc_info:
        registry.resolve("ru_RU-broken-medium")
    assert exc_info.value.code is TTSErrorCode.MODEL_INCOMPATIBLE
    assert expected in exc_info.value.message


def test_missing_optional_config_fields_use_defaults(tmp_path: Path) -> None:
    config = sample_config()
    del config["phoneme_type"]
    del config["num_speakers"]
    validate_voice_config(config)  # does not raise


def test_resolve_rejects_wrong_language_and_accepts_match(tmp_path: Path) -> None:
    registry = VoiceRegistry(tmp_path / "m", tmp_path / "u", language="ru")
    write_voice(
        tmp_path / "m",
        "ru_RU-english-medium",
        config=sample_config(espeak={"voice": "en"}, language={"family": "en", "code": "en_US"}),
    )
    with pytest.raises(TTSError) as exc_info:
        registry.resolve("ru_RU-english-medium")
    assert exc_info.value.code is TTSErrorCode.MODEL_INCOMPATIBLE
    assert "language 'en'" in exc_info.value.message
    assert "'ru'" in exc_info.value.message

    # Name without a locale prefix: language is taken from the model config.
    write_voice(
        tmp_path / "m",
        "customvoice",
        config=sample_config(espeak={"voice": "en"}, language={"family": "en"}),
    )
    with pytest.raises(TTSError) as exc_info:
        registry.resolve("customvoice")
    assert exc_info.value.code is TTSErrorCode.MODEL_INCOMPATIBLE

    # Config without language/espeak language hints falls back to the name prefix.
    config = sample_config()
    del config["language"]
    config["espeak"] = {"voice": "ru"}
    write_voice(tmp_path / "m", "customvoice_ru", config=config)
    # "customvoice" prefix is not "ru" -> mismatch? detect_voice_language prefers espeak "ru".
    resolved = registry.resolve("customvoice_ru")
    assert resolved.source == "bundled"


def test_resolve_accepts_other_language_when_configured(tmp_path: Path) -> None:
    registry = VoiceRegistry(tmp_path / "m", tmp_path / "u", language="en")
    write_voice(
        tmp_path / "m",
        "en_US-test-medium",
        config=sample_config(espeak={"voice": "en-us"}, language={"family": "en"}),
    )
    resolved = registry.resolve("en_US-test-medium")
    assert resolved.source == "bundled"


# ---- checksum verification -------------------------------------------------
def test_verify_checksum_passes_for_matching_catalog_voice(tmp_path: Path) -> None:
    bundled = tmp_path / "m"
    catalog, _, _ = tiny_catalog_voice(bundled, "ru_RU-test-medium")
    registry = VoiceRegistry(bundled, tmp_path / "u", catalog=catalog)
    resolved = registry.resolve("ru_RU-test-medium")
    assert resolved.info is catalog["ru_RU-test-medium"]
    registry.verify_checksum(resolved)


def test_verify_checksum_detects_content_and_size_mismatch(tmp_path: Path) -> None:
    bundled = tmp_path / "m"
    catalog, model_bytes, _ = tiny_catalog_voice(bundled, "ru_RU-test-medium")
    registry = VoiceRegistry(bundled, tmp_path / "u", catalog=catalog)
    model_path = bundled / "ru_RU-test-medium.onnx"

    # Same size, different content -> checksum mismatch.
    model_path.write_bytes(bytes(reversed(model_bytes)))
    with pytest.raises(TTSError) as exc_info:
        registry.verify_checksum(registry.resolve("ru_RU-test-medium"))
    assert exc_info.value.code is TTSErrorCode.MODEL_INCOMPATIBLE
    assert "checksum mismatch" in exc_info.value.message

    # Different size -> size mismatch (reported before hashing).
    model_path.write_bytes(b"short")
    with pytest.raises(TTSError) as exc_info:
        registry.verify_checksum(registry.resolve("ru_RU-test-medium"))
    assert exc_info.value.code is TTSErrorCode.MODEL_INCOMPATIBLE
    assert "size mismatch" in exc_info.value.message

    # Config file mismatch is detected too.
    model_path.write_bytes(model_bytes)
    config_path = bundled / "ru_RU-test-medium.onnx.json"
    original = config_path.read_bytes()
    modified = original.replace(b"22050", b"22050", 1) + b" "
    config_path.write_bytes(modified)
    with pytest.raises(TTSError) as exc_info:
        registry.verify_checksum(registry.resolve("ru_RU-test-medium"))
    assert exc_info.value.code is TTSErrorCode.MODEL_INCOMPATIBLE
    config_path.write_bytes(original)
    registry.verify_checksum(registry.resolve("ru_RU-test-medium"))


def test_verify_checksum_is_skipped_for_unknown_user_voice(tmp_path: Path) -> None:
    write_voice(tmp_path / "u", "ru_RU-user-medium")
    registry = VoiceRegistry(tmp_path / "m", tmp_path / "u", catalog=CATALOG)
    resolved = registry.resolve("ru_RU-user-medium")
    assert resolved.info is None
    registry.verify_checksum(resolved)  # no manifest -> no error


# ---- listing ---------------------------------------------------------------
def test_list_available_discovers_valid_pairs_and_ignores_junk(tmp_path: Path) -> None:
    bundled = tmp_path / "m"
    user = tmp_path / "u"
    write_voice(bundled, "ru_RU-denis-medium")
    write_voice(bundled, "ru_RU-noconfig-medium", write_config=False)
    write_voice(user, "ru_RU-denis-medium", model_bytes=b"SHADOWED")
    write_voice(user, "ru_RU-custom-low")
    write_voice(user, "..", write_config=True)  # invalid name, must be ignored
    (user / "notes.txt").write_text("junk", encoding="utf-8")

    registry = VoiceRegistry(bundled, user)
    listings = registry.list_available()
    assert [(item.name, item.source) for item in listings] == [
        ("ru_RU-denis-medium", "bundled"),
        ("ru_RU-custom-low", "user"),
    ]
    by_name = {item.name: item for item in listings}
    assert by_name["ru_RU-denis-medium"].license == "CC0-1.0"
    assert by_name["ru_RU-denis-medium"].info is DENIS_VOICE
    assert by_name["ru_RU-custom-low"].license == "unknown"
    assert by_name["ru_RU-custom-low"].info is None


def test_list_available_handles_missing_directories(tmp_path: Path) -> None:
    registry = VoiceRegistry(tmp_path / "absent-1", tmp_path / "absent-2")
    assert registry.list_available() == []


def test_list_catalog_returns_curated_voices_sorted(tmp_path: Path) -> None:
    registry = VoiceRegistry(tmp_path / "m", tmp_path / "u")
    names = [info.name for info in registry.list_catalog()]
    assert names == ["ru_RU-denis-medium", "ru_RU-dmitri-medium"]
    assert registry.catalog_info("ru_RU-dmitri-medium") is DMITRI_VOICE
    assert registry.catalog_info("missing") is None
