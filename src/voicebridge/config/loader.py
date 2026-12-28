from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml
from pydantic import SecretStr, ValidationError

from voicebridge.config.settings import AppSettings, Secrets

ENV_CONFIG_PATH = "VOICEBRIDGE_CONFIG"
_FORBIDDEN_TOP_LEVEL_KEYS = {"token", "discord_token", "secrets"}
_FALLBACK_USER_TOKEN_ENV = "DISCORD_USER_TOKEN"
_FALLBACK_BOT_TOKEN_ENV = "DISCORD_BOT_TOKEN"


class ConfigError(Exception):
    """Raised when configuration files or environment values are invalid."""


def resolve_config_path(config_path: str | os.PathLike[str] | None = None) -> Path | None:
    """Resolve the YAML config path.

    Priority: explicit argument > VOICEBRIDGE_CONFIG env > /app/config/config.yaml
    (Bothost repo mount) > ./config/config.yaml (local/container CWD).
    Returns None when no config file is configured or found.
    """
    if config_path is not None:
        path = Path(config_path)
        if not path.is_file():
            raise ConfigError(f"Config file not found: {path}")
        return path

    env_path = os.environ.get(ENV_CONFIG_PATH)
    if env_path:
        path = Path(env_path)
        if not path.is_file():
            raise ConfigError(f"Config file from {ENV_CONFIG_PATH} not found: {path}")
        return path

    candidates = [Path("/app/config/config.yaml"), Path("config/config.yaml")]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _read_yaml(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise ConfigError(f"Cannot read config file {path}: {exc}") from exc
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {path}: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"Config file {path} must contain a YAML mapping at the top level")
    for key in data:
        if not isinstance(key, str):
            raise ConfigError(f"Config file {path}: top-level keys must be strings, got {key!r}")
        if key.lower() in _FORBIDDEN_TOP_LEVEL_KEYS:
            raise ConfigError(
                f"Config file {path}: secrets must not be stored in YAML (found key '{key}'). "
                "Use environment variables instead."
            )
    return data


def format_validation_error(exc: ValidationError) -> str:
    parts: list[str] = []
    for error in exc.errors():
        location = ".".join(str(item) for item in error.get("loc", ())) or "<root>"
        parts.append(f"{location}: {error.get('msg', 'invalid value')}")
    return "; ".join(parts)


def load_settings(config_path: str | os.PathLike[str] | None = None) -> AppSettings:
    """Load YAML config and apply environment overrides on top of it."""
    path = resolve_config_path(config_path)
    yaml_data = _read_yaml(path) if path is not None else {}
    try:
        return AppSettings(**yaml_data)
    except ValidationError as exc:
        where = f" ({path})" if path is not None else ""
        raise ConfigError(f"Invalid configuration{where}: {format_validation_error(exc)}") from exc


def load_secrets() -> Secrets:
    """Load secrets from environment variables (with legacy/panel fallbacks)."""
    try:
        secrets = Secrets()
    except ValidationError as exc:
        raise ConfigError(f"Invalid secret configuration: {format_validation_error(exc)}") from exc

    updates: dict[str, SecretStr] = {}
    if secrets.discord_user_token is None and os.environ.get(_FALLBACK_USER_TOKEN_ENV):
        updates["discord_user_token"] = SecretStr(os.environ[_FALLBACK_USER_TOKEN_ENV])
    if secrets.discord_bot_token is None and os.environ.get(_FALLBACK_BOT_TOKEN_ENV):
        updates["discord_bot_token"] = SecretStr(os.environ[_FALLBACK_BOT_TOKEN_ENV])
    if updates:
        secrets = secrets.model_copy(update=updates)
    return secrets
