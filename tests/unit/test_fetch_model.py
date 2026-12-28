from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import urllib.error
from pathlib import Path
from typing import Any

import pytest

import voicebridge.tts.fetch_model as fetch_model_module
from voicebridge.tts.catalog import CATALOG, CURATED_VOICES, ModelFile, VoiceInfo
from voicebridge.tts.fetch_model import FetchError, fetch_voice, main
from voicebridge.tts.registry import sha256_file


def sample_config() -> dict[str, Any]:
    return {
        "audio": {"sample_rate": 22050},
        "espeak": {"voice": "ru"},
        "phoneme_type": "espeak",
        "language": {"code": "ru_RU", "family": "ru"},
        "num_symbols": 100,
        "num_speakers": 1,
        "phoneme_id_map": {"_": [0], "^": [1]},
    }


class FakeOpener:
    """Serves in-memory payloads per URL and records requested URLs."""

    def __init__(self, payloads: dict[str, bytes] | None = None) -> None:
        self.payloads: dict[str, bytes] = dict(payloads or {})
        self.calls: list[tuple[str, float]] = []
        self.error: Exception | None = None

    def __call__(self, url: str, timeout: float = 60.0) -> io.BytesIO:
        self.calls.append((url, timeout))
        if self.error is not None:
            raise self.error
        if url not in self.payloads:
            raise urllib.error.URLError(f"no payload for {url}")
        return io.BytesIO(self.payloads[url])


def build_catalog(
    *,
    name: str = "ru_RU-test-medium",
    model_bytes: bytes = b"ONNX-MODEL-PAYLOAD",
    config_bytes: bytes | None = None,
    license: str = "CC0-1.0",
    license_notes: str = "test voice",
    language: str = "ru",
) -> tuple[dict[str, VoiceInfo], bytes, bytes]:
    cfg = (
        json.dumps(sample_config()).encode("utf-8")
        if config_bytes is None
        else config_bytes
    )
    base = f"https://example.invalid/{name}"
    info = VoiceInfo(
        name=name,
        language=language,
        locale="ru_RU",
        quality="medium",
        num_speakers=1,
        sample_rate=22050,
        license=license,
        license_notes=license_notes,
        source_url="https://example.invalid/tree",
        files=(
            ModelFile(
                filename=f"{name}.onnx",
                url=f"{base}/{name}.onnx",
                sha256=hashlib.sha256(model_bytes).hexdigest(),
                size_bytes=len(model_bytes),
            ),
            ModelFile(
                filename=f"{name}.onnx.json",
                url=f"{base}/{name}.onnx.json",
                sha256=hashlib.sha256(cfg).hexdigest(),
                size_bytes=len(cfg),
            ),
        ),
    )
    return {name: info}, model_bytes, cfg


def opener_from_files(
    catalog: dict[str, VoiceInfo], files: dict[str, bytes]
) -> FakeOpener:
    return FakeOpener(payload_map(catalog, files))


def payload_map(
    catalog: dict[str, VoiceInfo], files: dict[str, bytes]
) -> dict[str, bytes]:
    result: dict[str, bytes] = {}
    for info in catalog.values():
        for model_file in info.files:
            if model_file.filename in files:
                result[model_file.url] = files[model_file.filename]
    return result


def remaining_files(directory: Path) -> list[str]:
    if not directory.exists():
        return []
    return sorted(p.name for p in directory.iterdir())


# ---- catalog sanity --------------------------------------------------------
def test_real_catalog_entries_have_consistent_keys_and_pinned_urls() -> None:
    assert set(CURATED_VOICES) <= set(CATALOG)
    for name in CURATED_VOICES:
        info = CATALOG[name]
        assert info.name == name
        assert info.language == "ru"
        assert info.license == "CC0-1.0"
        assert info.num_speakers == 1 and info.sample_rate == 22050
        assert [f.filename for f in info.files] == [
            f"{name}.onnx",
            f"{name}.onnx.json",
        ]


# ---- fetch_voice -----------------------------------------------------------
def test_fetch_downloads_verifies_and_reports_files(tmp_path: Path) -> None:
    catalog, model, cfg = build_catalog()
    name = "ru_RU-test-medium"
    opener = FakeOpener(payload_map(catalog, {f"{name}.onnx": model, f"{name}.onnx.json": cfg}))
    out = tmp_path / "models"

    result = fetch_voice(name, out, opener=opener, catalog=catalog, timeout=12.5)

    assert result.voice == name
    assert [p.name for p in result.files] == [f"{name}.onnx", f"{name}.onnx.json"]
    assert result.downloaded == result.files
    assert result.skipped == ()
    assert [url for url, _ in opener.calls] == [f.url for f in catalog[name].files]
    assert all(timeout == 12.5 for _, timeout in opener.calls)
    assert remaining_files(out) == [f"{name}.onnx", f"{name}.onnx.json"]
    assert (out / f"{name}.onnx").read_bytes() == model
    assert (out / f"{name}.onnx.json").read_bytes() == cfg
    assert sha256_file(out / f"{name}.onnx") == catalog[name].files[0].sha256


def test_downloaded_voice_files_are_world_readable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # mkstemp creates 0600 temp files; after os.replace the models must become
    # 0644 so non-root users (e.g. uid 10001 in Docker/Bothost) can read them.
    catalog, model, cfg = build_catalog()
    name = "ru_RU-test-medium"
    opener = FakeOpener(payload_map(catalog, {f"{name}.onnx": model, f"{name}.onnx.json": cfg}))
    out = tmp_path / "models"
    real_chmod = os.chmod
    calls: list[tuple[str, int]] = []

    def spy(path: Any, mode: int, *args: Any, **kwargs: Any) -> None:
        calls.append((Path(path).name, mode))
        real_chmod(path, mode, *args, **kwargs)

    monkeypatch.setattr(fetch_model_module.os, "chmod", spy)

    fetch_voice(name, out, opener=opener, catalog=catalog)

    assert calls == [(f"{name}.onnx", 0o644), (f"{name}.onnx.json", 0o644)]
    if os.name == "posix":
        for filename in (f"{name}.onnx", f"{name}.onnx.json"):
            assert stat.S_IMODE((out / filename).stat().st_mode) == 0o644


def test_second_fetch_skips_valid_files_without_network(tmp_path: Path) -> None:
    catalog, model, cfg = build_catalog()
    name = "ru_RU-test-medium"
    out = tmp_path / "models"
    out.mkdir()
    (out / f"{name}.onnx").write_bytes(model)
    (out / f"{name}.onnx.json").write_bytes(cfg)
    opener = FakeOpener()

    result = fetch_voice(name, out, opener=opener, catalog=catalog)

    assert result.downloaded == ()
    assert result.skipped == result.files
    assert opener.calls == []


def test_fetch_replaces_only_the_missing_file(tmp_path: Path) -> None:
    catalog, model, cfg = build_catalog()
    name = "ru_RU-test-medium"
    out = tmp_path / "models"
    out.mkdir()
    (out / f"{name}.onnx").write_bytes(model)
    opener = FakeOpener(payload_map(catalog, {f"{name}.onnx.json": cfg}))

    result = fetch_voice(name, out, opener=opener, catalog=catalog)

    assert [p.name for p in result.downloaded] == [f"{name}.onnx.json"]
    assert [p.name for p in result.skipped] == [f"{name}.onnx"]
    assert len(opener.calls) == 1
    assert remaining_files(out) == [f"{name}.onnx", f"{name}.onnx.json"]


def test_checksum_mismatch_fails_and_leaves_no_partial_files(tmp_path: Path) -> None:
    catalog, model, _ = build_catalog()
    name = "ru_RU-test-medium"
    corrupted = bytes([model[0] ^ 0xFF]) + model[1:]
    opener = opener_from_files(
        catalog,
        {
            f"{name}.onnx": corrupted,
            f"{name}.onnx.json": json.dumps(sample_config()).encode("utf-8"),
        },
    )
    out = tmp_path / "models"

    with pytest.raises(FetchError, match="checksum mismatch"):
        fetch_voice(name, out, opener=opener, catalog=catalog)

    assert remaining_files(out) == []


def test_size_mismatch_fails_before_checksum(tmp_path: Path) -> None:
    catalog, model, _ = build_catalog()
    name = "ru_RU-test-medium"
    opener = opener_from_files(
        catalog, {f"{name}.onnx": model + b"extra", f"{name}.onnx.json": b"{}"}
    )
    out = tmp_path / "models"

    with pytest.raises(FetchError, match="size mismatch"):
        fetch_voice(name, out, opener=opener, catalog=catalog)
    assert remaining_files(out) == []


def test_bad_config_payload_fails_validation_and_cleans_up(tmp_path: Path) -> None:
    bad_cfg = b'{"audio": {"sample_rate": 22050}}'
    catalog, model, bad_cfg = build_catalog(config_bytes=bad_cfg)
    name = "ru_RU-test-medium"
    opener = opener_from_files(
        catalog, {f"{name}.onnx": model, f"{name}.onnx.json": bad_cfg}
    )
    out = tmp_path / "models"

    with pytest.raises(FetchError, match="failed validation"):
        fetch_voice(name, out, opener=opener, catalog=catalog)

    # Both files matched their pinned hashes but the config is not Piper-compatible.
    # The config is rejected by VoiceRegistry validation after download.
    assert (out / f"{name}.onnx").is_file()
    assert not any(p.name.endswith(".part") for p in out.iterdir())


def test_existing_modified_file_requires_force(tmp_path: Path) -> None:
    catalog, model, cfg = build_catalog()
    name = "ru_RU-test-medium"
    out = tmp_path / "models"
    out.mkdir()
    (out / f"{name}.onnx").write_bytes(b"TAMPERED")
    (out / f"{name}.onnx.json").write_bytes(cfg)
    opener = FakeOpener(
        payload_map(catalog, {f"{name}.onnx": model, f"{name}.onnx.json": cfg})
    )

    with pytest.raises(FetchError, match="does not match the expected SHA-256"):
        fetch_voice(name, out, opener=opener, catalog=catalog)
    assert opener.calls == []
    assert (out / f"{name}.onnx").read_bytes() == b"TAMPERED"

    result = fetch_voice(name, out, force=True, opener=opener, catalog=catalog)
    assert [p.name for p in result.downloaded] == [f"{name}.onnx", f"{name}.onnx.json"]
    assert (out / f"{name}.onnx").read_bytes() == model
    assert remaining_files(out) == [f"{name}.onnx", f"{name}.onnx.json"]


def test_network_errors_are_wrapped_and_temp_removed(tmp_path: Path) -> None:
    catalog, _, _ = build_catalog()
    name = "ru_RU-test-medium"
    opener = FakeOpener()
    opener.error = urllib.error.URLError("connection reset")
    out = tmp_path / "models"

    with pytest.raises(FetchError, match="failed to download"):
        fetch_voice(name, out, opener=opener, catalog=catalog)
    assert remaining_files(out) == []


def test_check_only_verifies_without_network(tmp_path: Path) -> None:
    catalog, model, cfg = build_catalog()
    name = "ru_RU-test-medium"
    out = tmp_path / "models"
    opener = FakeOpener()

    with pytest.raises(FetchError, match="missing file"):
        fetch_voice(name, out, check_only=True, opener=opener, catalog=catalog)
    assert not out.exists()

    out.mkdir()
    (out / f"{name}.onnx").write_bytes(model)
    (out / f"{name}.onnx.json").write_bytes(cfg)
    result = fetch_voice(name, out, check_only=True, opener=opener, catalog=catalog)
    assert result.files == (out / f"{name}.onnx", out / f"{name}.onnx.json")
    assert result.downloaded == ()
    assert opener.calls == []

    (out / f"{name}.onnx").write_bytes(b"TAMPERED")
    with pytest.raises(FetchError, match="verification failed"):
        fetch_voice(name, out, check_only=True, opener=opener, catalog=catalog)
    assert opener.calls == []


def test_unknown_voice_and_bad_output_path(tmp_path: Path) -> None:
    catalog, _, _ = build_catalog()
    with pytest.raises(FetchError, match="unknown voice 'ru_RU-unknown-medium'") as exc_info:
        fetch_voice("ru_RU-unknown-medium", tmp_path / "out", catalog=catalog)
    assert "ru_RU-test-medium" in str(exc_info.value)

    target = tmp_path / "not-a-dir"
    target.write_text("file", encoding="utf-8")
    with pytest.raises(FetchError, match="not a directory"):
        fetch_voice("ru_RU-test-medium", target, catalog=catalog)


def test_voice_config_mismatch_with_catalog_metadata(tmp_path: Path) -> None:
    cfg = json.dumps(sample_config()).encode("utf-8")
    catalog, model, cfg = build_catalog(config_bytes=cfg)
    # Lie about sample rate in the catalog metadata; config itself is valid.
    info = catalog["ru_RU-test-medium"]
    catalog["ru_RU-test-medium"] = VoiceInfo(
        name=info.name,
        language=info.language,
        locale=info.locale,
        quality=info.quality,
        num_speakers=2,
        sample_rate=info.sample_rate,
        license=info.license,
        license_notes=info.license_notes,
        source_url=info.source_url,
        files=info.files,
    )
    name = "ru_RU-test-medium"
    opener = opener_from_files(catalog, {f"{name}.onnx": model, f"{name}.onnx.json": cfg})
    with pytest.raises(FetchError, match="does not match the catalog metadata"):
        fetch_voice(name, tmp_path / "out", opener=opener, catalog=catalog)


# ---- CLI -------------------------------------------------------------------
def test_cli_list_prints_catalog(capsys: pytest.CaptureFixture[str]) -> None:
    catalog, _, _ = build_catalog(license="CC0-1.0", license_notes="zero restrictions")
    assert main(["--list"], catalog=catalog) == 0
    out = capsys.readouterr().out
    assert "ru_RU-test-medium" in out
    assert "language=ru" in out
    assert "license=CC0-1.0" in out
    assert "zero restrictions" in out


def test_cli_requires_voice_selection(capsys: pytest.CaptureFixture[str]) -> None:
    catalog, _, _ = build_catalog()
    with pytest.raises(SystemExit) as exc_info:
        main([], catalog=catalog)
    assert exc_info.value.code == 2
    assert "specify at least one voice or --all" in capsys.readouterr().err


def test_cli_downloads_all_and_handles_check_and_up_to_date(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cat_a, model_a, cfg_a = build_catalog(name="ru_RU-alpha-medium", model_bytes=b"ALPHA")
    cat_b, model_b, cfg_b = build_catalog(name="ru_RU-beta-medium", model_bytes=b"BETA")
    catalog = {**cat_a, **cat_b}
    files = {
        "ru_RU-alpha-medium.onnx": model_a,
        "ru_RU-alpha-medium.onnx.json": cfg_a,
        "ru_RU-beta-medium.onnx": model_b,
        "ru_RU-beta-medium.onnx.json": cfg_b,
    }
    opener = FakeOpener(payload_map(catalog, files))
    out = tmp_path / "voices"

    assert main(["--all", "--output", str(out)], opener=opener, catalog=catalog) == 0
    printed = capsys.readouterr().out
    assert "Downloaded ru_RU-alpha-medium" in printed
    assert "Downloaded ru_RU-beta-medium" in printed
    assert len(opener.calls) == 4

    # Second run is a no-op.
    assert main(["--all", "--output", str(out)], opener=opener, catalog=catalog) == 0
    assert "Up to date: ru_RU-alpha-medium" in capsys.readouterr().out
    assert len(opener.calls) == 4

    # --check verifies existing files without downloading.
    assert main(["--all", "--output", str(out), "--check"], opener=opener, catalog=catalog) == 0
    checked = capsys.readouterr().out
    assert "OK: ru_RU-alpha-medium: 2 file(s) verified" in checked
    assert len(opener.calls) == 4

    # --force re-downloads.
    assert main(
        ["ru_RU-beta-medium", "--output", str(out), "--force"],
        opener=opener,
        catalog=catalog,
    ) == 0
    assert "Downloaded ru_RU-beta-medium" in capsys.readouterr().out
    assert len(opener.calls) == 6


def test_cli_reports_failures_and_continues_with_exit_code_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cat_a, model_a, cfg_a = build_catalog(name="ru_RU-alpha-medium", model_bytes=b"ALPHA")
    cat_b, model_b, cfg_b = build_catalog(name="ru_RU-beta-medium", model_bytes=b"BETA")
    catalog = {**cat_a, **cat_b}
    files = {
        "ru_RU-alpha-medium.onnx": model_a,
        "ru_RU-alpha-medium.onnx.json": cfg_a,
        "ru_RU-beta-medium.onnx": model_b,
        "ru_RU-beta-medium.onnx.json": cfg_b,
    }
    # Corrupt the first voice only; the second must still be fetched.
    payloads = payload_map(catalog, files)
    payloads[cat_a["ru_RU-alpha-medium"].files[0].url] = b"CORRUPTED"
    opener = FakeOpener(payloads)
    out = tmp_path / "voices"

    assert main(
        ["ru_RU-alpha-medium", "ru_RU-beta-medium", "--output", str(out)],
        opener=opener,
        catalog=catalog,
    ) == 1
    captured = capsys.readouterr()
    assert "ERROR: ru_RU-alpha-medium" in captured.err
    assert "Downloaded ru_RU-beta-medium" in captured.out
    assert (out / "ru_RU-beta-medium.onnx").is_file()
    assert not (out / "ru_RU-alpha-medium.onnx").exists()


def test_cli_check_failure_reports_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    catalog, _, _ = build_catalog()
    out = tmp_path / "voices"
    out.mkdir()
    assert main(
        ["ru_RU-test-medium", "--output", str(out), "--check"],
        opener=FakeOpener(),
        catalog=catalog,
    ) == 1
    assert "ERROR: ru_RU-test-medium: missing file" in capsys.readouterr().err


def test_duplicate_voice_arguments_are_processed_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    catalog, model, cfg = build_catalog()
    name = "ru_RU-test-medium"
    opener = FakeOpener(payload_map(catalog, {f"{name}.onnx": model, f"{name}.onnx.json": cfg}))
    out = tmp_path / "voices"
    assert main(
        [name, name, "--output", str(out)], opener=opener, catalog=catalog
    ) == 0
    assert len(opener.calls) == 2
    assert capsys.readouterr().out.count("Downloaded") == 1
