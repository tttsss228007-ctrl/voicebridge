"""Static contract tests for the stage 5 Docker/Bothost deployment assets.

Docker is not available in the development environment, so these tests guard
the invariants of the Dockerfile, entrypoint, .dockerignore, compose helper and
container-oriented configuration without building an image.
"""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path

import pytest
import yaml

from voicebridge.config.loader import load_secrets, load_settings
from voicebridge.config.settings import DiscordSettings
from voicebridge.core.bootstrap import build_application
from voicebridge.discord.factory import AdapterNotAvailableError, create_adapter
from voicebridge.discord.selfbot import SelfbotDiscordAdapter
from voicebridge.healthcheck import DEFAULT_HEARTBEAT_FILE, DEFAULT_MAX_AGE_S
from voicebridge.tts.engines.piper import PiperTTSEngine

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = REPO_ROOT / "Dockerfile"
ENTRYPOINT = REPO_ROOT / "docker-entrypoint.sh"
DOCKERIGNORE = REPO_ROOT / ".dockerignore"
COMPOSE = REPO_ROOT / "docker-compose.yml"
EXAMPLE_CONFIG = REPO_ROOT / "config" / "config.example.yaml"


def _logical_instructions(text: str) -> list[str]:
    """Join Dockerfile line continuations and drop comments/blank lines."""
    instructions: list[str] = []
    current: list[str] = []
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.endswith("\\"):
            current.append(stripped[:-1].rstrip())
            continue
        current.append(stripped)
        instructions.append(" ".join(part for part in current if part))
        current = []
    assert not current, "dangling line continuation in Dockerfile"
    return instructions


def _stages(instructions: list[str]) -> dict[str, list[str]]:
    stages: dict[str, list[str]] = {}
    current: list[str] | None = None
    for instruction in instructions:
        if instruction.upper().startswith("FROM "):
            match = re.search(r"\bAS\s+(\w+)\s*$", instruction, re.IGNORECASE)
            assert match is not None, f"unexpected FROM without AS: {instruction}"
            current = []
            stages[match.group(1).lower()] = current
        else:
            assert current is not None, "instruction before first FROM"
            current.append(instruction)
    return stages


def _normalize_dockerignore(lines: list[str]) -> list[str]:
    patterns: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        patterns.append(stripped.rstrip("/"))
    return patterns


def _is_ignored(relative_path: str, patterns: list[str]) -> bool:
    name = Path(relative_path).name
    for pattern in patterns:
        if (
            relative_path == pattern
            or relative_path.startswith(pattern + "/")
            or fnmatch.fnmatch(relative_path, pattern)
            or fnmatch.fnmatch(name, pattern)
        ):
            return True
    return False


def test_dockerfile_installs_runtime_dependencies_and_bundles_verified_models() -> None:
    instructions = _logical_instructions(DOCKERFILE.read_text(encoding="utf-8"))
    stages = _stages(instructions)
    assert list(stages) == ["builder", "runtime"]

    builder = stages["builder"]
    runtime = stages["runtime"]

    assert any(
        line.startswith("FROM python:3.12-slim-bookworm AS builder") for line in instructions
    )
    assert any(line.startswith("FROM python:3.12-slim-bookworm AS runtime") for line in instructions)
    assert any(line == "ARG FETCH_MODELS=1" for line in builder)
    assert any(
        line.startswith("RUN pip install") and '".[piper,selfbot]"' in line for line in builder
    )

    model_run = [line for line in builder if "voicebridge.tts.fetch_model" in line]
    assert len(model_run) == 1
    assert "--all --output /opt/voicebridge/models" in model_run[0]
    assert "--check" in model_run[0]
    assert 'if [ "$FETCH_MODELS" = "1" ]' in model_run[0]
    assert any(
        line
        == "COPY --from=builder /opt/voicebridge/models/ /opt/voicebridge/models/"
        for line in runtime
    )

    apt_line = next(line for line in runtime if line.startswith("RUN apt-get update"))
    for package in ("ca-certificates", "ffmpeg", "libopus0", "tini", "gosu"):
        assert re.search(rf"(?<![\w-]){re.escape(package)}(?![\w-])", apt_line), package

    assert any(
        line == "COPY config/config.example.yaml /app/config/config.yaml" for line in runtime
    )
    assert any(
        line == "COPY config/config.example.yaml /opt/voicebridge/config.example.yaml"
        for line in runtime
    )
    assert any(
        line == "COPY docker-entrypoint.sh /usr/local/bin/voicebridge-entrypoint"
        for line in runtime
    )
    assert any(line == "RUN chmod 0755 /usr/local/bin/voicebridge-entrypoint" for line in runtime)
    # Models are downloaded with mkstemp (0600); the image must relax their
    # mode so the unprivileged runtime user can read them.
    assert any("chmod -R a+rX /opt/voicebridge/models" in line for line in runtime)
    assert any("chmod 0644 /app/config/config.yaml /opt/voicebridge/config.example.yaml" in line for line in runtime)
    assert any(line == "WORKDIR /usr/src/app" for line in runtime)
    assert any(line == "EXPOSE 8080" for line in runtime)
    assert any(
        line == 'ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/voicebridge-entrypoint"]'
        for line in runtime
    )
    assert any(line == 'CMD ["python", "-m", "voicebridge"]' for line in runtime)


def test_dockerfile_healthcheck_and_container_env_contract() -> None:
    stages = _stages(_logical_instructions(DOCKERFILE.read_text(encoding="utf-8")))
    runtime = stages["runtime"]
    env_lines = [line for line in runtime if line.startswith("ENV ")]
    env_text = " ".join(env_lines).replace('"', "")
    for expected in (
        "VOICEBRIDGE_CONFIG=/app/config/config.yaml",
        "VOICEBRIDGE_HEARTBEAT_FILE=/app/data/.heartbeat",
        "VOICEBRIDGE_HEARTBEAT_MAX_AGE_S=30",
        "HOME=/home/voicebridge",
        "PATH=/opt/venv/bin:$PATH",
    ):
        assert expected in env_text

    healthcheck = next(line for line in runtime if line.startswith("HEALTHCHECK "))
    assert 'CMD ["python", "-m", "voicebridge.healthcheck"]' in healthcheck
    assert "--interval=30s" in healthcheck
    assert "--timeout=5s" in healthcheck
    assert "--retries=3" in healthcheck
    start_period = re.search(r"--start-period=(\d+)s", healthcheck)
    assert start_period is not None
    assert int(start_period.group(1)) >= 60

    # Runtime container defaults must match the healthcheck module defaults.
    assert DEFAULT_HEARTBEAT_FILE == "/app/data/.heartbeat"
    assert DEFAULT_MAX_AGE_S == 30.0


def test_dockerfile_does_not_copy_secrets_or_local_state() -> None:
    instructions = _logical_instructions(DOCKERFILE.read_text(encoding="utf-8"))
    copy_sources: list[str] = []
    for line in instructions:
        if line.startswith("COPY ") and "--from=" not in line:
            # COPY src1 src2 ... destination
            copy_sources.extend(line.split()[1:-1])
    assert copy_sources == [
        "pyproject.toml",
        "README.md",
        "src",
        "config/config.example.yaml",
        "config/config.example.yaml",
        "docker-entrypoint.sh",
    ]
    assert not any(line.startswith("COPY . ") or line == "COPY . ." for line in instructions)
    assert ".env" not in [source for source in copy_sources]


def test_dockerignore_excludes_secrets_state_and_tests_but_keeps_build_inputs() -> None:
    patterns = _normalize_dockerignore(DOCKERIGNORE.read_text(encoding="utf-8").splitlines())

    for excluded in (
        ".env",
        ".env.local",
        ".venv/bin/python",
        "data/voicebridge.db",
        "models/ru_RU-denis-medium.onnx",
        "voicebridge.db",
        "voicebridge.db-wal",
        "data/.heartbeat",
        "tests/unit/test_docker_assets.py",
        "docker-compose.yml",
    ):
        assert _is_ignored(excluded, patterns), excluded

    for kept in (
        "pyproject.toml",
        "README.md",
        "src/voicebridge/main.py",
        "config/config.example.yaml",
        "docker-entrypoint.sh",
    ):
        assert not _is_ignored(kept, patterns), kept


def test_entrypoint_selects_readable_config_and_drops_privileges_when_possible() -> None:
    raw = ENTRYPOINT.read_bytes()
    assert b"\r\n" not in raw, "entrypoint must use LF line endings for /bin/sh"
    text = raw.decode("utf-8")
    assert text.startswith("#!/bin/sh\n")
    for fragment in (
        "set -eu",
        'DATA_DIR="/app/data"',
        'RUNTIME_USER="voicebridge"',
        'BUNDLED_CONFIG="/opt/voicebridge/config.example.yaml"',
        'DEFAULT_CONFIG_PATH="/app/config/config.yaml"',
        'if [ "$(id -u)" = "0" ]; then',
        'mkdir -p "$DATA_DIR/tmp" "$DATA_DIR/models"',
        'chown -R "$RUNTIME_USER:$RUNTIME_USER" "$DATA_DIR"',
        'gosu "$RUNTIME_USER" test -r "$CONFIG_PATH"',
        'gosu "$RUNTIME_USER" test -w "$DATA_DIR/tmp"',
        'MODELS_DIR="${VOICEBRIDGE_TTS__MODELS_DIR:-/opt/voicebridge/models}"',
        "models_readable() {",
        '&& models_readable; then',
        'export VOICEBRIDGE_CONFIG="$CONFIG_PATH"',
        'exec gosu "$RUNTIME_USER" "$@"',
        # Bothost bind mount of /app may be unreadable for uid 10001:
        # the entrypoint must fall back to root instead of crash-looping.
        "cannot access config/data; staying root",
        'exec "$@"',
    ):
        assert fragment in text, fragment
    assert "cp /app/config/config.example.yaml /app/config/config.yaml" not in text
    # The bundled fallback must live outside /app (hidden by the bind mount).
    assert 'BUNDLED_CONFIG="/opt/voicebridge/' in text


def test_compose_is_local_helper_with_persistent_data_volume() -> None:
    text = COMPOSE.read_text(encoding="utf-8")
    assert "Bothost" in text
    assert "does NOT use docker-compose.yml" in text
    data = yaml.safe_load(text)
    service = data["services"]["voicebridge"]
    assert service["build"]["context"] == "."
    assert service["build"]["args"]["FETCH_MODELS"] == "1"
    assert service["image"] == "voicebridge:latest"
    assert service["restart"] == "unless-stopped"
    env_files = service["env_file"]
    if isinstance(env_files, str):
        env_files = [env_files]
    assert ".env" in env_files
    assert "voicebridge_data:/app/data" in service["volumes"]
    assert "voicebridge_data" in data["volumes"]


def test_docker_paths_match_example_config() -> None:
    settings = load_settings(EXAMPLE_CONFIG)
    assert settings.discord.adapter == "selfbot"
    assert settings.tts.engine == "piper"
    assert settings.tts.models_dir.as_posix() == "/opt/voicebridge/models"
    assert settings.tts.user_models_dir.as_posix() == "/app/data/models"
    assert settings.storage.database_path.as_posix() == "/app/data/voicebridge.db"
    assert settings.storage.temp_dir.as_posix() == "/app/data/tmp"
    assert settings.health.heartbeat_file.as_posix() == "/app/data/.heartbeat"
    assert settings.health.heartbeat_max_age_s == DEFAULT_MAX_AGE_S
    assert settings.api.enabled is False


async def test_bothost_style_env_only_configuration_builds_application(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VOICEBRIDGE_CONFIG", str(EXAMPLE_CONFIG))
    monkeypatch.setenv("VOICEBRIDGE_DISCORD_USER_TOKEN", "test-user-token")
    monkeypatch.setenv("VOICEBRIDGE_DISCORD__TARGET_USER_ID", "123456789012345678")
    monkeypatch.setenv("VOICEBRIDGE_STORAGE__DATABASE_PATH", str(tmp_path / "voicebridge.db"))
    monkeypatch.setenv("VOICEBRIDGE_STORAGE__TEMP_DIR", str(tmp_path / "tmp"))
    monkeypatch.setenv("VOICEBRIDGE_HEALTH__HEARTBEAT_FILE", str(tmp_path / "heartbeat"))

    settings = load_settings()
    secrets = load_secrets()
    assert settings.discord.adapter == "selfbot"
    assert settings.discord.target_user_id == "123456789012345678"
    assert secrets.user_token() == "test-user-token"

    app = await build_application(settings, secrets)
    try:
        assert isinstance(app.adapter, SelfbotDiscordAdapter)
        assert app.adapter._target_user_id == "123456789012345678"
        assert isinstance(app.tts, PiperTTSEngine)
        assert app.tts.registry.models_dir.as_posix() == "/opt/voicebridge/models"
        assert app.tts.registry.user_models_dir.as_posix() == "/app/data/models"
        assert app.settings.storage.database_path == tmp_path / "voicebridge.db"
    finally:
        await app.adapter.close()


def test_platform_bot_token_is_not_used_as_selfbot_user_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Bothost injects DISCORD_BOT_TOKEN on its own; the selfbot adapter must
    # still require an explicit user token.
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "platform-bot-token")
    secrets = load_secrets()
    assert secrets.user_token() is None
    with pytest.raises(AdapterNotAvailableError, match="VOICEBRIDGE_DISCORD_USER_TOKEN"):
        create_adapter(DiscordSettings(adapter="selfbot", target_user_id="1"), secrets)
