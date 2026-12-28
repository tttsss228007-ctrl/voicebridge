from __future__ import annotations

from pathlib import Path

import pytest

from voicebridge.config.loader import ConfigError, load_secrets, load_settings, resolve_config_path
from voicebridge.config.settings import AppSettings, Secrets, TTSSettings


def _yaml(tmp_path: Path, text: str, name: str = "config.yaml") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def test_defaults_without_config_file() -> None:
    settings = load_settings()
    assert settings.discord.adapter == "selfbot"
    assert settings.discord.command_prefix == "!!!"
    assert settings.tts.engine == "piper"
    assert settings.tts.voice == "ru_RU-denis-medium"
    assert settings.tts.speed == 1.0
    assert settings.queue.max_size == 30
    assert settings.queue.max_message_length == 500
    assert settings.storage.history_retention_hours == 24
    assert settings.api.enabled is False
    assert settings.logging.format == "json"


def test_yaml_values_are_loaded(tmp_path: Path) -> None:
    path = _yaml(
        tmp_path,
        """
discord:
  adapter: mock
  target_user_id: "123456789012345678"
  command_prefix: "?"
tts:
  voice: ru_RU-dmitri-medium
  speed: 1.25
queue:
  max_size: 10
  max_message_length: 200
storage:
  database_path: data/custom.db
  temp_dir: data/custom_tmp
  history_retention_hours: 12
logging:
  level: debug
""",
    )
    settings = load_settings(path)
    assert settings.discord.adapter == "mock"
    assert settings.discord.target_user_id == "123456789012345678"
    assert settings.discord.command_prefix == "?"
    assert settings.tts.voice == "ru_RU-dmitri-medium"
    assert settings.tts.speed == 1.25
    assert settings.tts.engine == "piper"  # default preserved
    assert settings.queue.max_size == 10
    assert settings.storage.database_path == Path("data/custom.db")
    assert settings.storage.history_retention_hours == 12
    assert settings.logging.level == "DEBUG"


def test_discord_selfbot_settings_defaults_loading_and_validation(tmp_path: Path) -> None:
    defaults = AppSettings().discord
    assert defaults.ready_timeout_s == 60.0
    assert defaults.ffmpeg_executable == "ffmpeg"
    assert defaults.self_deaf is False
    assert defaults.self_mute is False

    path = _yaml(
        tmp_path,
        """
discord:
  ready_timeout_s: 45
  ffmpeg_executable: " /usr/bin/ffmpeg "
  self_deaf: true
  self_mute: true
""",
    )
    settings = load_settings(path)
    assert settings.discord.ready_timeout_s == 45.0
    assert settings.discord.ffmpeg_executable == "/usr/bin/ffmpeg"
    assert settings.discord.self_deaf is True
    assert settings.discord.self_mute is True

    for yaml_text, fragment in (
        ("discord:\n  ready_timeout_s: 0\n", "discord.ready_timeout_s"),
        ("discord:\n  ready_timeout_s: 301\n", "discord.ready_timeout_s"),
        ("discord:\n  ffmpeg_executable: '  '\n", "discord.ffmpeg_executable"),
    ):
        with pytest.raises(ConfigError) as exc_info:
            load_settings(_yaml(tmp_path, yaml_text, name="bad.yaml"))
        assert fragment in str(exc_info.value)


def test_env_overrides_yaml_without_dropping_other_yaml_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _yaml(
        tmp_path,
        """
tts:
  engine: piper
  voice: ru_RU-dmitri-medium
  speed: 1.1
discord:
  adapter: mock
""",
    )
    monkeypatch.setenv("VOICEBRIDGE_TTS__SPEED", "1.5")
    monkeypatch.setenv("VOICEBRIDGE_QUEUE__MAX_SIZE", "7")
    settings = load_settings(path)
    assert settings.tts.speed == 1.5
    assert settings.tts.voice == "ru_RU-dmitri-medium"  # from YAML
    assert settings.tts.engine == "piper"  # from YAML
    assert settings.queue.max_size == 7  # env over default
    assert settings.discord.adapter == "mock"  # from YAML


def test_dotenv_is_lower_priority_than_real_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".env").write_text(
        "VOICEBRIDGE_DISCORD__COMMAND_PREFIX=??\nVOICEBRIDGE_TTS__SPEED=1.3\n",
        encoding="utf-8",
    )
    path = _yaml(tmp_path, "discord:\n  command_prefix: '!'\n")
    settings = load_settings(path)
    assert settings.discord.command_prefix == "??"  # .env beats YAML
    assert settings.tts.speed == 1.3
    monkeypatch.setenv("VOICEBRIDGE_TTS__SPEED", "1.8")
    assert load_settings(path).tts.speed == 1.8  # real env beats .env


def test_voicbridge_config_env_selects_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _yaml(tmp_path, "queue:\n  max_size: 3\n", name="custom.yaml")
    monkeypatch.setenv("VOICEBRIDGE_CONFIG", str(path))
    assert resolve_config_path() == path
    assert load_settings().queue.max_size == 3


def test_explicit_missing_config_raises(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_settings(tmp_path / "missing.yaml")
    with pytest.raises(ConfigError, match="not found"):
        resolve_config_path(tmp_path / "missing.yaml")


def test_invalid_yaml_raises_config_error(tmp_path: Path) -> None:
    path = _yaml(tmp_path, "discord: [unclosed\n")
    with pytest.raises(ConfigError, match="Invalid YAML"):
        load_settings(path)
    non_mapping = _yaml(tmp_path, "- just\n- a list\n", name="list.yaml")
    with pytest.raises(ConfigError, match="mapping"):
        load_settings(non_mapping)


def test_secrets_are_forbidden_in_yaml(tmp_path: Path) -> None:
    for yaml_text in (
        "secrets:\n  discord_user_token: SUPERSECRETTOKEN\n",
        "token: SUPERSECRETTOKEN\n",
        "discord:\n  token: SUPERSECRETTOKEN\n",
    ):
        path = _yaml(tmp_path, yaml_text)
        with pytest.raises(ConfigError) as exc_info:
            load_settings(path)
        assert "SUPERSECRETTOKEN" not in str(exc_info.value)


def test_unknown_keys_are_rejected(tmp_path: Path) -> None:
    path = _yaml(tmp_path, "discord:\n  unknown_option: 1\n")
    with pytest.raises(ConfigError, match="discord.unknown_option"):
        load_settings(path)


@pytest.mark.parametrize(
    ("yaml_text", "fragment"),
    [
        ("tts:\n  speed: 0.4\n", "tts.speed"),
        ("tts:\n  speed: 2.5\n", "tts.speed"),
        ("queue:\n  max_size: 0\n", "queue.max_size"),
        ("queue:\n  max_message_length: 5000\n", "queue.max_message_length"),
        ("discord:\n  command_prefix: ''\n", "discord.command_prefix"),
        ("discord:\n  command_prefix: '! !'\n", "discord.command_prefix"),
        ("discord:\n  target_user_id: 'not-a-number'\n", "discord.target_user_id"),
        ("storage:\n  history_retention_hours: 0\n", "storage.history_retention_hours"),
        ("session:\n  connect_max_retries: 0\n", "session.connect_max_retries"),
        ("logging:\n  level: LOUD\n", "logging.level"),
    ],
)
def test_validation_errors(tmp_path: Path, yaml_text: str, fragment: str) -> None:
    path = _yaml(tmp_path, yaml_text)
    with pytest.raises(ConfigError) as exc_info:
        load_settings(path)
    assert fragment in str(exc_info.value)


def test_numeric_target_user_id_is_coerced() -> None:
    settings = AppSettings(discord={"target_user_id": 123456789012345678})
    assert settings.discord.target_user_id == "123456789012345678"


def test_secrets_loaded_from_primary_env_and_masked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VOICEBRIDGE_DISCORD_USER_TOKEN", "primary-token-value")
    secrets = load_secrets()
    assert secrets.user_token() == "primary-token-value"
    assert "primary-token-value" not in repr(secrets)
    assert "primary-token-value" not in str(secrets)
    assert "primary-token-value" not in str(secrets.model_dump())
    assert "primary-token-value" not in str(AppSettings())


def test_secrets_fallback_env_names(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DISCORD_USER_TOKEN", "fallback-user-token")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "platform-bot-token")
    secrets = load_secrets()
    assert secrets.user_token() == "fallback-user-token"
    assert secrets.bot_token() == "platform-bot-token"


def test_primary_secret_env_wins_over_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VOICEBRIDGE_DISCORD_USER_TOKEN", "primary")
    monkeypatch.setenv("DISCORD_USER_TOKEN", "fallback")
    assert load_secrets().user_token() == "primary"


def test_secretstr_used_for_token_fields() -> None:
    secrets = Secrets(discord_user_token="abc")  # type: ignore[arg-type]
    assert secrets.user_token() == "abc"
    assert "abc" not in repr(secrets)


def test_tts_settings_paths_and_defaults() -> None:
    tts = TTSSettings()
    assert tts.models_dir == Path("models")
    assert tts.user_models_dir == Path("data/models")
    assert tts.language == "ru"
