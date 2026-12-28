from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class _Section(BaseModel):
    """Base for config sections: unknown keys are rejected (secrets never live in YAML)."""

    model_config = ConfigDict(extra="forbid")


class DiscordSettings(_Section):
    enabled: bool = True
    adapter: Literal["selfbot", "bot", "mock"] = "selfbot"
    target_user_id: str = ""
    command_prefix: str = "!!!"
    connect_timeout_s: float = Field(default=15.0, gt=0, le=120)
    leave_timeout_s: float = Field(default=10.0, gt=0, le=60)
    ready_timeout_s: float = Field(default=60.0, gt=0, le=300)
    ffmpeg_executable: str = "ffmpeg"
    self_deaf: bool = False
    self_mute: bool = False

    @field_validator("target_user_id", mode="before")
    @classmethod
    def _coerce_user_id(cls, value: Any) -> Any:
        if value is None:
            return ""
        if isinstance(value, int) and not isinstance(value, bool):
            return str(value)
        return value

    @field_validator("target_user_id")
    @classmethod
    def _validate_user_id(cls, value: str) -> str:
        value = value.strip()
        if value and not value.isdigit():
            raise ValueError("target_user_id must be a numeric Discord snowflake")
        return value

    @field_validator("command_prefix")
    @classmethod
    def _validate_prefix(cls, value: str) -> str:
        if not value:
            raise ValueError("command_prefix must not be empty")
        if any(ch.isspace() for ch in value):
            raise ValueError("command_prefix must not contain whitespace")
        return value

    @field_validator("ffmpeg_executable")
    @classmethod
    def _validate_ffmpeg_executable(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("ffmpeg_executable must not be empty")
        return value


class TTSSettings(_Section):
    engine: str = "piper"
    language: str = "ru"
    voice: str = "ru_RU-denis-medium"
    speed: float = Field(default=1.0, ge=0.5, le=2.0)
    models_dir: Path = Path("models")
    user_models_dir: Path = Path("data/models")
    synthesis_timeout_s: float = Field(default=60.0, gt=0, le=600)

    @field_validator("engine", "voice", "language")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be empty")
        return value


class QueueSettings(_Section):
    max_size: int = Field(default=30, ge=1, le=1000)
    max_message_length: int = Field(default=500, ge=1, le=2000)


class SessionSettings(_Section):
    initial_delay_ms: int = Field(default=500, ge=0, le=60000)
    connect_max_retries: int = Field(default=3, ge=1, le=10)
    reconnect_backoff_ms: int = Field(default=1000, ge=0, le=60000)
    error_cooldown_ms: int = Field(default=10000, ge=0, le=3600000)


class StorageSettings(_Section):
    history_retention_hours: int = Field(default=24, ge=1, le=24 * 365)
    database_path: Path = Path("data/voicebridge.db")
    temp_dir: Path = Path("data/tmp")
    cleanup_interval_s: float = Field(default=3600.0, ge=1, le=86400)


class ApiSettings(_Section):
    enabled: bool = False
    host: str = "0.0.0.0"
    port: int = Field(default=8080, ge=1, le=65535)


class LoggingSettings(_Section):
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    format: Literal["json", "console"] = "json"

    @field_validator("level", mode="before")
    @classmethod
    def _upper_level(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.upper()
        return value


class HealthSettings(_Section):
    heartbeat_file: Path = Path("data/.heartbeat")
    heartbeat_interval_s: float = Field(default=10.0, ge=0.5, le=300)
    heartbeat_max_age_s: float = Field(default=30.0, ge=1, le=3600)


class AppSettings(BaseSettings):
    """Application settings: ENV (VOICEBRIDGE__-style nested) > .env > YAML > defaults."""

    model_config = SettingsConfigDict(
        env_prefix="VOICEBRIDGE_",
        env_nested_delimiter="__",
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="forbid",
        case_sensitive=False,
    )

    discord: DiscordSettings = Field(default_factory=DiscordSettings)
    tts: TTSSettings = Field(default_factory=TTSSettings)
    queue: QueueSettings = Field(default_factory=QueueSettings)
    session: SessionSettings = Field(default_factory=SessionSettings)
    storage: StorageSettings = Field(default_factory=StorageSettings)
    api: ApiSettings = Field(default_factory=ApiSettings)
    logging: LoggingSettings = Field(default_factory=LoggingSettings)
    health: HealthSettings = Field(default_factory=HealthSettings)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: Any,
        env_settings: Any,
        dotenv_settings: Any,
        file_secret_settings: Any,
    ) -> tuple[Any, ...]:
        # Highest priority first: real env > .env > YAML/init kwargs > defaults.
        return (env_settings, dotenv_settings, init_settings, file_secret_settings)


class Secrets(BaseSettings):
    """Secrets are read only from environment variables (or a local .env file)."""

    model_config = SettingsConfigDict(
        env_prefix="VOICEBRIDGE_",
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
        case_sensitive=False,
    )

    discord_user_token: SecretStr | None = None
    discord_bot_token: SecretStr | None = None

    def user_token(self) -> str | None:
        value = self.discord_user_token
        return value.get_secret_value() if value is not None else None

    def bot_token(self) -> str | None:
        value = self.discord_bot_token
        return value.get_secret_value() if value is not None else None
