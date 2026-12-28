"""Download curated Piper voices with SHA-256 verification.

Only voices and URLs pinned in :mod:`voicebridge.tts.catalog` can be fetched;
nothing is downloaded automatically at runtime. Existing files are never
overwritten unless ``--force`` is given, and downloads become visible only
after their size and SHA-256 match the manifest.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
import tempfile
import urllib.request
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from voicebridge.tts.catalog import CATALOG, ModelFile, VoiceInfo
from voicebridge.tts.registry import VoiceRegistry, sha256_file

Opener = Callable[..., AbstractContextManager[BinaryIO]]
_CHUNK_SIZE = 1024 * 1024
DEFAULT_TIMEOUT_S = 60.0


class FetchError(Exception):
    """Raised when a voice cannot be downloaded or fails verification."""


@dataclass(frozen=True, slots=True)
class FetchResult:
    voice: str
    files: tuple[Path, ...]
    downloaded: tuple[Path, ...]
    skipped: tuple[Path, ...]


def _default_opener(url: str, timeout: float = DEFAULT_TIMEOUT_S) -> Any:
    request = urllib.request.Request(
        url, headers={"User-Agent": "voicebridge-fetch-model/1.0"}
    )
    return urllib.request.urlopen(request, timeout=timeout)


def _matches_manifest(path: Path, model_file: ModelFile) -> bool:
    if not path.is_file():
        return False
    if path.stat().st_size != model_file.size_bytes:
        return False
    try:
        return sha256_file(path) == model_file.sha256
    except OSError:
        return False


def _download_file(
    model_file: ModelFile,
    target: Path,
    *,
    opener: Opener,
    timeout: float,
) -> None:
    """Download to a temp file, verify size + SHA-256, then atomically replace target."""
    output_dir = target.parent
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{model_file.filename}.", suffix=".part", dir=output_dir
    )
    os.close(fd)
    temp_path = Path(temp_name)
    digest = hashlib.sha256()
    written = 0
    try:
        try:
            with opener(model_file.url, timeout=timeout) as response:
                with temp_path.open("wb") as out:
                    while True:
                        chunk = response.read(_CHUNK_SIZE)
                        if not chunk:
                            break
                        digest.update(chunk)
                        out.write(chunk)
                        written += len(chunk)
        except FetchError:
            raise
        except Exception as exc:  # noqa: BLE001 - network errors are reported uniformly
            raise FetchError(
                f"failed to download {model_file.filename}: {type(exc).__name__}: {exc}"
            ) from exc

        if written != model_file.size_bytes:
            raise FetchError(
                f"size mismatch for {model_file.filename}: "
                f"expected {model_file.size_bytes} bytes, got {written}"
            )
        actual_sha = digest.hexdigest()
        if actual_sha != model_file.sha256:
            raise FetchError(
                f"checksum mismatch for {model_file.filename}: "
                f"expected {model_file.sha256}, got {actual_sha}"
            )
        os.replace(temp_path, target)
        # mkstemp creates 0600 files; voice models must stay readable for
        # non-root runtime users (containers) and other local accounts.
        os.chmod(target, 0o644)
    finally:
        if temp_path.exists():
            try:
                temp_path.unlink()
            except OSError:
                pass


def _validate_downloaded(
    voice: str,
    output_dir: Path,
    info: VoiceInfo,
    catalog: dict[str, VoiceInfo],
) -> None:
    registry = VoiceRegistry(
        output_dir, output_dir / ".no-user-models", language=info.language, catalog=catalog
    )
    resolved = registry.resolve(voice)
    if resolved.sample_rate != info.sample_rate or resolved.num_speakers != info.num_speakers:
        raise FetchError(
            f"voice '{voice}': model config does not match the catalog metadata "
            f"(sample_rate={resolved.sample_rate}, num_speakers={resolved.num_speakers})"
        )


def fetch_voice(
    voice: str,
    output_dir: Path,
    *,
    force: bool = False,
    check_only: bool = False,
    opener: Opener | None = None,
    catalog: dict[str, VoiceInfo] | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> FetchResult:
    voices = CATALOG if catalog is None else catalog
    info = voices.get(voice)
    if info is None:
        available = ", ".join(sorted(voices))
        raise FetchError(f"unknown voice '{voice}' (curated voices: {available})")

    target_dir = Path(output_dir)
    if target_dir.exists() and not target_dir.is_dir():
        raise FetchError(f"output path {target_dir} exists and is not a directory")
    if not check_only:
        target_dir.mkdir(parents=True, exist_ok=True)
    use_opener: Opener = opener or _default_opener

    files: list[Path] = []
    downloaded: list[Path] = []
    skipped: list[Path] = []
    for model_file in info.files:
        target = target_dir / model_file.filename
        if (check_only or not force) and _matches_manifest(target, model_file):
            files.append(target)
            skipped.append(target)
            continue
        if check_only:
            if not target.is_file():
                raise FetchError(f"missing file: {target}")
            raise FetchError(
                f"verification failed for {target.name}: size or SHA-256 does not match"
            )
        if target.exists() and not force:
            raise FetchError(
                f"existing file {target} does not match the expected SHA-256; "
                "remove it or pass --force to replace it"
            )
        _download_file(model_file, target, opener=use_opener, timeout=timeout)
        files.append(target)
        downloaded.append(target)

    try:
        _validate_downloaded(voice, target_dir, info, voices)
    except FetchError:
        raise
    except Exception as exc:  # noqa: BLE001 - TTSError from registry
        raise FetchError(f"downloaded voice '{voice}' failed validation: {exc}") from exc

    return FetchResult(
        voice=voice,
        files=tuple(files),
        downloaded=tuple(downloaded),
        skipped=tuple(skipped),
    )


def _print_catalog(catalog: dict[str, VoiceInfo]) -> None:
    for name in sorted(catalog):
        info = catalog[name]
        print(
            f"{info.name}  language={info.language}  quality={info.quality}  "
            f"license={info.license}"
        )
        print(f"  {info.license_notes}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fetch_model.py",
        description=(
            "Download curated Piper voice models with SHA-256 verification. "
            "Only voices pinned in the VoiceBridge catalog are supported."
        ),
    )
    parser.add_argument("voices", nargs="*", help="voice names, e.g. ru_RU-denis-medium")
    parser.add_argument(
        "--all", action="store_true", help="fetch every curated voice"
    )
    parser.add_argument(
        "-o",
        "--output",
        default="models",
        help="destination directory for model files (default: ./models)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="re-download files even if a valid copy already exists",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="verify existing files without downloading anything",
    )
    parser.add_argument(
        "--list", action="store_true", help="list curated voices and exit"
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    opener: Opener | None = None,
    catalog: dict[str, VoiceInfo] | None = None,
) -> int:
    voices_catalog = CATALOG if catalog is None else catalog
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.list:
        _print_catalog(voices_catalog)
        return 0

    selected: list[str] = list(dict.fromkeys(args.voices))
    if args.all:
        for name in sorted(voices_catalog):
            if name not in selected:
                selected.append(name)
    if not selected:
        parser.error("specify at least one voice or --all (use --list to see voices)")

    output_dir = Path(args.output)
    failures = 0
    for voice in selected:
        try:
            result = fetch_voice(
                voice,
                output_dir,
                force=args.force,
                check_only=args.check,
                opener=opener,
                catalog=voices_catalog,
            )
        except FetchError as exc:
            failures += 1
            print(f"ERROR: {voice}: {exc}", file=sys.stderr)
            continue
        if args.check:
            print(f"OK: {voice}: {len(result.files)} file(s) verified in {output_dir}")
        elif result.downloaded:
            names = ", ".join(path.name for path in result.downloaded)
            print(f"Downloaded {voice}: {names} -> {output_dir}")
        else:
            print(f"Up to date: {voice} in {output_dir}")
    return 1 if failures else 0


if __name__ == "__main__":  # pragma: no cover - exercised through scripts/fetch_model.py
    raise SystemExit(main())
