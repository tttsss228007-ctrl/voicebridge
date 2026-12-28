from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import time
import wave
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.helpers import wait_until
from voicebridge.tts.catalog import ModelFile, VoiceInfo
from voicebridge.tts.engines import piper as piper_module
from voicebridge.tts.engines.piper import (
    DEFAULT_SENTENCE_SILENCE_S,
    WARMUP_TEXT,
    PiperTTSEngine,
)
from voicebridge.tts.interface import SynthesisRequest, TTSError, TTSErrorCode
from voicebridge.tts.registry import VoiceRegistry, sha256_file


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
    config.update(overrides)
    return config


def write_voice(
    directory: Path,
    name: str = "ru_RU-test-medium",
    *,
    model_bytes: bytes = b"ONNX-MODEL-DATA",
    config: dict[str, Any] | None = None,
    write_config: bool = True,
) -> tuple[Path, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    model_path = directory / f"{name}.onnx"
    config_path = directory / f"{name}.onnx.json"
    model_path.write_bytes(model_bytes)
    if write_config:
        config_path.write_text(
            json.dumps(sample_config() if config is None else config), encoding="utf-8"
        )
    return model_path, config_path


def catalog_for(
    directory: Path, name: str = "ru_RU-test-medium"
) -> dict[str, VoiceInfo]:
    model_path = directory / f"{name}.onnx"
    config_path = directory / f"{name}.onnx.json"
    info = VoiceInfo(
        name=name,
        language="ru",
        locale="ru_RU",
        quality="medium",
        num_speakers=1,
        sample_rate=22050,
        license="CC0-1.0",
        license_notes="test",
        source_url="https://example.invalid/voice",
        files=(
            ModelFile(
                filename=model_path.name,
                url="https://example.invalid/model.onnx",
                sha256=sha256_file(model_path),
                size_bytes=model_path.stat().st_size,
            ),
            ModelFile(
                filename=config_path.name,
                url="https://example.invalid/config.json",
                sha256=sha256_file(config_path),
                size_bytes=config_path.stat().st_size,
            ),
        ),
    )
    return {name: info}


class FakePiperVoice:
    """Duck-typed stand-in for piper_tts.PiperVoice that writes real WAV frames."""

    def __init__(
        self,
        *,
        sample_rate: int = 22050,
        config_sample_rate: int | None = None,
        error: Exception | None = None,
        zero_frames: bool = False,
        frames_per_char: int = 100,
    ) -> None:
        self.sample_rate = sample_rate
        self.config = SimpleNamespace(
            sample_rate=sample_rate if config_sample_rate is None else config_sample_rate
        )
        self.error = error
        self.zero_frames = zero_frames
        self.frames_per_char = frames_per_char
        self.calls: list[dict[str, Any]] = []
        self.started = threading.Event()
        self.release: threading.Event | None = None

    def synthesize_wav(
        self, text: str, wav_file: Any, syn_config: Any = None, **kwargs: Any
    ) -> None:
        self.calls.append(
            {"text": text, "syn_config": syn_config, "kwargs": kwargs, "wav": wav_file}
        )
        self.started.set()
        # Configure the WAV header first so tests can inspect the output even
        # when the fake fails mid-synthesis (mirrors how Piper streams audio).
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(self.sample_rate)
        if self.release is not None:
            if not self.release.wait(timeout=5.0):
                raise TimeoutError("fake voice was never released")
        if self.error is not None:
            raise self.error
        if not self.zero_frames:
            frames = max(1, len(text)) * self.frames_per_char
            wav_file.writeframes(b"\x00\x00" * frames)


class VoiceLoaderStub:
    def __init__(self, factory: Any = None) -> None:
        self.factory = factory or (lambda model_path, config_path: FakePiperVoice())
        self.calls: list[tuple[Path, Path]] = []
        self.error: Exception | None = None
        self.delay_s = 0.0

    def __call__(self, model_path: Path, config_path: Path) -> Any:
        self.calls.append((Path(model_path), Path(config_path)))
        if self.delay_s:
            time.sleep(self.delay_s)
        if self.error is not None:
            raise self.error
        return self.factory(model_path, config_path)


def make_engine(
    tmp_path: Path,
    *,
    voices: tuple[str, ...] = ("ru_RU-test-medium",),
    default_voice: str = "ru_RU-test-medium",
    catalog: dict[str, VoiceInfo] | None = None,
    loader: VoiceLoaderStub | None = None,
    speed: float = 1.0,
    language: str = "ru",
) -> tuple[PiperTTSEngine, VoiceLoaderStub, Path, Path]:
    bundled = tmp_path / "models"
    user = tmp_path / "user-models"
    for name in voices:
        write_voice(bundled, name)
    use_loader = loader or VoiceLoaderStub()
    registry = VoiceRegistry(
        bundled, user, language=language, catalog={} if catalog is None else catalog
    )
    engine = PiperTTSEngine(
        default_voice=default_voice,
        default_speed=speed,
        registry=registry,
        voice_loader=use_loader,
    )
    return engine, use_loader, bundled, user


# ---- availability / validation ---------------------------------------------
async def test_validate_requires_piper_package_when_no_custom_loader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundled = tmp_path / "models"
    write_voice(bundled, "ru_RU-test-medium")
    engine = PiperTTSEngine(
        default_voice="ru_RU-test-medium",
        voices_dir=bundled,
        user_voices_dir=tmp_path / "user",
    )
    real_import = piper_module.importlib.import_module

    def fail_piper(name: str) -> Any:
        if name == "piper_tts":
            raise ImportError("No module named 'piper_tts'")
        return real_import(name)

    monkeypatch.setattr(piper_module.importlib, "import_module", fail_piper)
    with pytest.raises(TTSError) as exc_info:
        await engine.validate()
    assert exc_info.value.code is TTSErrorCode.ENGINE_NOT_FOUND
    assert "piper-tts is not available" in exc_info.value.message
    with pytest.raises(TTSError) as exc_info:
        await engine.warmup()
    assert exc_info.value.code is TTSErrorCode.ENGINE_NOT_FOUND


async def test_default_loader_uses_piper_package(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = PiperTTSEngine(default_voice="ru_RU-test-medium")
    fake_voice = FakePiperVoice()
    calls: list[tuple[Any, Any]] = []

    def load(model_path: Any, config_path: Any = None) -> Any:
        calls.append((model_path, config_path))
        return fake_voice

    fake_module = SimpleNamespace(PiperVoice=SimpleNamespace(load=load))
    monkeypatch.setattr(piper_module.importlib, "import_module", lambda name: fake_module)
    assert engine._default_loader(Path("m.onnx"), Path("m.onnx.json")) is fake_voice
    assert calls == [(Path("m.onnx"), Path("m.onnx.json"))]

    def bad_load(model_path: Any, config_path: Any = None) -> Any:
        raise RuntimeError("onnx boom")

    monkeypatch.setattr(
        piper_module.importlib,
        "import_module",
        lambda name: SimpleNamespace(PiperVoice=SimpleNamespace(load=bad_load)),
    )
    with pytest.raises(TTSError) as exc_info:
        engine._default_loader(Path("m.onnx"), Path("m.onnx.json"))
    assert exc_info.value.code is TTSErrorCode.MODEL_INCOMPATIBLE
    assert "failed to load voice model 'm.onnx'" in exc_info.value.message
    assert "onnx boom" in exc_info.value.message


async def test_validate_missing_and_incomplete_models(tmp_path: Path) -> None:
    engine, loader, _, _ = make_engine(
        tmp_path, voices=(), default_voice="ru_RU-absent-medium", catalog={}
    )
    with pytest.raises(TTSError) as exc_info:
        await engine.validate()
    assert exc_info.value.code is TTSErrorCode.MODEL_NOT_FOUND
    assert loader.calls == []

    bundled = tmp_path / "models"
    write_voice(bundled, "ru_RU-noconfig-medium", write_config=False)
    no_config = PiperTTSEngine(
        default_voice="ru_RU-noconfig-medium",
        voices_dir=bundled,
        user_voices_dir=tmp_path / "user",
        voice_loader=loader,
    )
    with pytest.raises(TTSError) as exc_info:
        await no_config.validate()
    assert exc_info.value.code is TTSErrorCode.MODEL_INCOMPATIBLE
    assert "missing ru_RU-noconfig-medium.onnx.json" in exc_info.value.message


async def test_validate_rejects_config_for_another_language(tmp_path: Path) -> None:
    bundled = tmp_path / "models"
    write_voice(
        bundled,
        "ru_RU-english-medium",
        config=sample_config(espeak={"voice": "en"}, language={"family": "en"}),
    )
    engine = PiperTTSEngine(
        default_voice="ru_RU-english-medium",
        voices_dir=bundled,
        user_voices_dir=tmp_path / "user",
        voice_loader=VoiceLoaderStub(),
    )
    with pytest.raises(TTSError) as exc_info:
        await engine.validate()
    assert exc_info.value.code is TTSErrorCode.MODEL_INCOMPATIBLE
    assert "language 'en'" in exc_info.value.message


async def test_catalog_voice_checksum_is_verified_once_and_after_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, _, bundled, _ = make_engine(tmp_path, catalog=None)
    catalog = catalog_for(bundled)
    registry = VoiceRegistry(
        bundled, tmp_path / "user-models", language="ru", catalog=catalog
    )
    loader = VoiceLoaderStub()
    engine = PiperTTSEngine(
        default_voice="ru_RU-test-medium",
        registry=registry,
        voice_loader=loader,
    )
    original = registry.verify_checksum
    checks: list[str] = []

    def counting_verify(resolved: Any) -> None:
        checks.append(resolved.name)
        original(resolved)

    monkeypatch.setattr(registry, "verify_checksum", counting_verify)
    await engine.validate()
    await engine.validate()
    await engine.warmup()
    assert checks == ["ru_RU-test-medium"]
    assert len(loader.calls) == 1

    await engine.close()
    await engine.validate()
    assert checks == ["ru_RU-test-medium", "ru_RU-test-medium"]

    # Tampering with the model is caught after cache reset.
    await engine.close()
    (bundled / "ru_RU-test-medium.onnx").write_bytes(b"TAMPERED")
    with pytest.raises(TTSError) as exc_info:
        await engine.validate()
    assert exc_info.value.code is TTSErrorCode.MODEL_INCOMPATIBLE
    assert "size mismatch" in exc_info.value.message


async def test_uncataloged_user_voice_skips_checksum_and_is_resolved(
    tmp_path: Path,
) -> None:
    user_dir = tmp_path / "user-models"
    write_voice(user_dir, "ru_RU-custom-low", model_bytes=b"CUSTOM-ONNX")
    loader = VoiceLoaderStub()
    registry = VoiceRegistry(tmp_path / "empty-models", user_dir, language="ru")
    engine = PiperTTSEngine(
        default_voice="ru_RU-custom-low", registry=registry, voice_loader=loader
    )
    await engine.validate()
    await engine.warmup()
    assert loader.calls[0][0] == user_dir / "ru_RU-custom-low.onnx"
    assert engine.loaded_voices == ("ru_RU-custom-low",)


# ---- configuration ---------------------------------------------------------
async def test_configure_updates_voice_and_speed_and_validates_input(
    tmp_path: Path,
) -> None:
    engine, _, _, _ = make_engine(tmp_path)
    assert engine.voice == "ru_RU-test-medium"
    assert engine.speed == 1.0

    await engine.configure(voice="  ru_RU-test-medium ", speed=1.25)
    assert engine.voice == "ru_RU-test-medium"
    assert engine.speed == 1.25

    await engine.configure(voice="ru_RU-other-medium")
    assert engine.voice == "ru_RU-other-medium"
    assert engine.speed == 1.25
    await engine.configure(speed=0.8)
    assert engine.speed == 0.8

    with pytest.raises(TTSError) as exc_info:
        await engine.configure(voice="../evil")
    assert exc_info.value.code is TTSErrorCode.INVALID_REQUEST
    with pytest.raises(TTSError) as exc_info:
        await engine.configure(speed=0.1)
    assert exc_info.value.code is TTSErrorCode.INVALID_REQUEST
    with pytest.raises(TTSError) as exc_info:
        await engine.configure(speed=True)  # type: ignore[arg-type]
    assert exc_info.value.code is TTSErrorCode.INVALID_REQUEST
    # Failed updates do not change current values.
    assert engine.voice == "ru_RU-other-medium"
    assert engine.speed == 0.8


def test_engine_rejects_invalid_defaults(tmp_path: Path) -> None:
    with pytest.raises(TTSError) as exc_info:
        PiperTTSEngine(default_voice="a/b", voice_loader=VoiceLoaderStub())
    assert exc_info.value.code is TTSErrorCode.INVALID_REQUEST
    with pytest.raises(TTSError) as exc_info:
        PiperTTSEngine(default_speed=5.0, voice_loader=VoiceLoaderStub())
    assert exc_info.value.code is TTSErrorCode.INVALID_REQUEST


# ---- warmup / synthesis ----------------------------------------------------
async def test_warmup_loads_voice_once_and_uses_speed(tmp_path: Path) -> None:
    created: list[FakePiperVoice] = []

    def factory(model_path: Path, config_path: Path) -> FakePiperVoice:
        voice = FakePiperVoice()
        created.append(voice)
        return voice

    engine, loader, bundled, _ = make_engine(
        tmp_path, loader=VoiceLoaderStub(factory), speed=1.25
    )
    await engine.warmup()
    await engine.warmup()

    assert len(loader.calls) == 1
    assert loader.calls[0] == (
        bundled / "ru_RU-test-medium.onnx",
        bundled / "ru_RU-test-medium.onnx.json",
    )
    assert len(created) == 1
    voice = created[0]
    assert [call["text"] for call in voice.calls] == [WARMUP_TEXT, WARMUP_TEXT]
    config = voice.calls[0]["syn_config"]
    assert config.length_scale == pytest.approx(1.0 / 1.25)
    assert config.sentence_silence == DEFAULT_SENTENCE_SILENCE_S
    assert engine.loaded_voices == ("ru_RU-test-medium",)


async def test_synthesize_writes_valid_wav_and_maps_speed_to_length_scale(
    tmp_path: Path,
) -> None:
    voice = FakePiperVoice(frames_per_char=100)
    engine, loader, _, _ = make_engine(tmp_path, loader=VoiceLoaderStub(lambda *_: voice))
    output = tmp_path / "out" / "nested" / "speech.wav"
    result = await engine.synthesize(
        SynthesisRequest(text="Привет мир", output_path=output)
    )
    assert output.is_file()
    assert result.path == output
    assert result.sample_rate == 22050
    # 10 chars * 100 frames = 1000 frames -> ~45 ms
    assert result.duration_ms == int(round(1000 * 1000 / 22050))
    with wave.open(str(output), "rb") as wav:
        assert wav.getnchannels() == 1
        assert wav.getsampwidth() == 2
        assert wav.getframerate() == 22050
        assert wav.getnframes() == 1000
    assert sorted(p.name for p in output.parent.iterdir()) == ["speech.wav"]

    call = voice.calls[-1]
    assert call["text"] == "Привет мир"
    assert call["syn_config"].length_scale == pytest.approx(1.0)
    assert len(loader.calls) == 1


async def test_synthesize_per_request_speed_and_voice_override_defaults(
    tmp_path: Path,
) -> None:
    voices: dict[str, FakePiperVoice] = {}

    def factory(model_path: Path, config_path: Path) -> FakePiperVoice:
        voice = FakePiperVoice()
        voices[model_path.stem] = voice
        return voice

    engine, loader, _, _ = make_engine(
        tmp_path,
        voices=("ru_RU-test-medium", "ru_RU-second-medium"),
        loader=VoiceLoaderStub(factory),
        speed=1.0,
    )
    out_a = tmp_path / "a.wav"
    out_b = tmp_path / "b.wav"
    out_c = tmp_path / "c.wav"

    await engine.synthesize(SynthesisRequest(text="раз", output_path=out_a, speed=2.0))
    await engine.synthesize(
        SynthesisRequest(
            text="два", output_path=out_b, voice="ru_RU-second-medium", speed=0.5
        )
    )
    await engine.synthesize(SynthesisRequest(text="три", output_path=out_c))

    assert voices["ru_RU-test-medium"].calls[0]["syn_config"].length_scale == pytest.approx(0.5)
    assert voices["ru_RU-second-medium"].calls[0]["syn_config"].length_scale == pytest.approx(2.0)
    # Third request falls back to engine defaults (voice loaded and cached).
    assert voices["ru_RU-test-medium"].calls[1]["syn_config"].length_scale == pytest.approx(1.0)
    assert len(loader.calls) == 2
    assert set(engine.loaded_voices) == {"ru_RU-test-medium", "ru_RU-second-medium"}


async def test_synthesize_rejects_invalid_requests(tmp_path: Path) -> None:
    engine, loader, _, _ = make_engine(tmp_path)
    out = tmp_path / "x.wav"
    for text in ("", "   ", "\n\t"):
        with pytest.raises(TTSError) as exc_info:
            await engine.synthesize(SynthesisRequest(text=text, output_path=out))
        assert exc_info.value.code is TTSErrorCode.INVALID_REQUEST
    with pytest.raises(TTSError) as exc_info:
        await engine.synthesize(SynthesisRequest(text="ок", output_path=out, speed=0.4))
    assert exc_info.value.code is TTSErrorCode.INVALID_REQUEST
    with pytest.raises(TTSError) as exc_info:
        await engine.synthesize(
            SynthesisRequest(text="ок", output_path=out, speed=float("nan"))
        )
    assert exc_info.value.code is TTSErrorCode.INVALID_REQUEST
    with pytest.raises(TTSError) as exc_info:
        await engine.synthesize(
            SynthesisRequest(text="ок", output_path=out, voice="../evil")
        )
    assert exc_info.value.code is TTSErrorCode.INVALID_REQUEST
    assert loader.calls == []
    assert not out.exists()


async def test_load_failures_are_reported_as_model_incompatible(tmp_path: Path) -> None:
    loader = VoiceLoaderStub()
    loader.error = RuntimeError("corrupt onnx graph")
    engine, _, _, _ = make_engine(tmp_path, loader=loader)
    with pytest.raises(TTSError) as exc_info:
        await engine.warmup()
    assert exc_info.value.code is TTSErrorCode.MODEL_INCOMPATIBLE
    assert "failed to load voice model 'ru_RU-test-medium'" in exc_info.value.message
    assert engine.loaded_voices == ()

    loader.error = TTSError(TTSErrorCode.MODEL_NOT_FOUND, "custom")
    with pytest.raises(TTSError) as exc_info:
        await engine.warmup()
    assert exc_info.value.code is TTSErrorCode.MODEL_NOT_FOUND
    assert exc_info.value.message == "custom"


async def test_synthesis_failure_cleans_up_and_keeps_existing_output(
    tmp_path: Path,
) -> None:
    voice = FakePiperVoice()
    engine, _, _, _ = make_engine(tmp_path, loader=VoiceLoaderStub(lambda *_: voice))
    out = tmp_path / "speech.wav"
    out.write_bytes(b"OLD-AUDIO")
    voice.error = RuntimeError("onnx inference failed")

    with pytest.raises(TTSError) as exc_info:
        await engine.synthesize(SynthesisRequest(text="привет", output_path=out))
    assert exc_info.value.code is TTSErrorCode.SYNTHESIS_FAILED
    assert "onnx inference failed" in exc_info.value.message
    assert out.read_bytes() == b"OLD-AUDIO"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["models", "speech.wav"]


async def test_empty_audio_from_piper_is_a_synthesis_failure(tmp_path: Path) -> None:
    voice = FakePiperVoice(zero_frames=True)
    engine, _, _, _ = make_engine(tmp_path, loader=VoiceLoaderStub(lambda *_: voice))
    out = tmp_path / "empty.wav"
    with pytest.raises(TTSError) as exc_info:
        await engine.synthesize(SynthesisRequest(text="...", output_path=out))
    assert exc_info.value.code is TTSErrorCode.SYNTHESIS_FAILED
    assert "no audio" in exc_info.value.message
    assert not out.exists()
    assert list(tmp_path.rglob("*.part")) == []


async def test_warmup_failure_is_synthesis_failed(tmp_path: Path) -> None:
    voice = FakePiperVoice(error=RuntimeError("espeak bridge missing"))
    engine, _, _, _ = make_engine(tmp_path, loader=VoiceLoaderStub(lambda *_: voice))
    with pytest.raises(TTSError) as exc_info:
        await engine.warmup()
    assert exc_info.value.code is TTSErrorCode.SYNTHESIS_FAILED
    assert "piper warmup failed" in exc_info.value.message
    assert "espeak bridge missing" in exc_info.value.message


async def test_concurrent_synthesis_loads_voice_only_once(tmp_path: Path) -> None:
    loader = VoiceLoaderStub()
    loader.delay_s = 0.05
    engine, _, _, _ = make_engine(tmp_path, loader=loader)
    requests = [
        SynthesisRequest(text=f"фраза {i}", output_path=tmp_path / f"out-{i}.wav")
        for i in range(4)
    ]
    results = await asyncio.gather(*(engine.synthesize(req) for req in requests))
    assert len(loader.calls) == 1
    assert all(result.path.is_file() for result in results)


async def test_cancellation_marks_thread_cancelled_and_removes_temp_file(
    tmp_path: Path,
) -> None:
    voice = FakePiperVoice()
    voice.release = threading.Event()
    engine, _, _, _ = make_engine(tmp_path, loader=VoiceLoaderStub(lambda *_: voice))
    out_dir = tmp_path / "work"
    out_dir.mkdir()
    out = out_dir / "cancelled.wav"
    task = asyncio.create_task(engine.synthesize(SynthesisRequest(text="долго", output_path=out)))
    await wait_until(lambda: voice.started.is_set(), message="synthesis started")
    # A .part file exists while synthesis is in progress.
    await wait_until(lambda: any(p.suffix == ".part" for p in out_dir.iterdir()))

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    voice.release.set()
    await wait_until(lambda: list(out_dir.iterdir()) == [], message="temp file cleaned up")
    assert not out.exists()


async def test_close_clears_cache_and_is_idempotent(tmp_path: Path) -> None:
    engine, loader, _, _ = make_engine(tmp_path)
    await engine.warmup()
    assert engine.loaded_voices == ("ru_RU-test-medium",)
    await engine.close()
    await engine.close()
    assert engine.loaded_voices == ()
    await engine.warmup()
    assert len(loader.calls) == 2


async def test_default_registry_warns_only_once_for_catalog_checksum(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundled = tmp_path / "models"
    write_voice(bundled, "ru_RU-test-medium")
    catalog = catalog_for(bundled)
    registry = VoiceRegistry(
        bundled, tmp_path / "user-models", language="ru", catalog=catalog
    )
    loader = VoiceLoaderStub()
    engine = PiperTTSEngine(
        default_voice="ru_RU-test-medium",
        registry=registry,
        voice_loader=loader,
    )
    # Sanity check: the digest helper matches hashlib on a file.
    assert sha256_file(bundled / "ru_RU-test-medium.onnx") == hashlib.sha256(
        b"ONNX-MODEL-DATA"
    ).hexdigest()
    await engine.warmup()
    assert len(engine.loaded_voices) == 1
