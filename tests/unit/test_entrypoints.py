from __future__ import annotations

import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path

import pytest
from pydantic import SecretStr

from voicebridge import __version__
from voicebridge.config.loader import ConfigError, load_settings
from voicebridge.config.settings import AppSettings, DiscordSettings, Secrets, TTSSettings
from voicebridge.core.bootstrap import build_application
from voicebridge.discord.factory import AdapterNotAvailableError, create_adapter
from voicebridge.discord.mock import MockDiscordAdapter
from voicebridge.discord.selfbot import SelfbotDiscordAdapter
from voicebridge.main import main
from voicebridge.tts.engines import MockTTSEngine, create_tts_engine
from voicebridge.tts.interface import SynthesisRequest, TTSError, TTSErrorCode

REPO_ROOT = Path(__file__).resolve().parents[2]


# ---- mock TTS engine -------------------------------------------------------
async def test_mock_tts_engine_writes_valid_silent_wav(tmp_path: Path) -> None:
    engine = MockTTSEngine(silence_s=0.1)
    await engine.validate()
    await engine.warmup()
    output = tmp_path / "nested" / "out.wav"

    result = await engine.synthesize(SynthesisRequest(text="привет", output_path=output))

    assert result.path == output
    assert result.sample_rate == 22050
    assert result.duration_ms == 100
    assert output.is_file()
    with wave.open(str(output), "rb") as wav:
        assert wav.getnchannels() == 1
        assert wav.getsampwidth() == 2
        assert wav.getframerate() == 22050
        assert wav.getnframes() == int(22050 * 0.1)
        assert wav.readframes(wav.getnframes()) == b"\x00\x00" * int(22050 * 0.1)
    await engine.close()


async def test_mock_tts_engine_rejects_empty_text(tmp_path: Path) -> None:
    engine = MockTTSEngine()
    with pytest.raises(TTSError) as exc_info:
        await engine.synthesize(SynthesisRequest(text="   ", output_path=tmp_path / "x.wav"))
    assert exc_info.value.code is TTSErrorCode.INVALID_REQUEST
    assert not (tmp_path / "x.wav").exists()


# ---- factories -------------------------------------------------------------
def test_create_tts_engine_mock_piper_and_unknown(tmp_path: Path) -> None:
    engine = create_tts_engine(TTSSettings(engine="mock"))
    assert isinstance(engine, MockTTSEngine)

    from voicebridge.tts.engines.piper import PiperTTSEngine

    piper = create_tts_engine(
        TTSSettings(
            engine="piper",
            voice="ru_RU-dmitri-medium",
            speed=1.25,
            models_dir=tmp_path / "m",
            user_models_dir=tmp_path / "u",
            language="ru",
        )
    )
    assert isinstance(piper, PiperTTSEngine)
    assert piper.voice == "ru_RU-dmitri-medium"
    assert piper.speed == 1.25
    assert piper.registry.models_dir == tmp_path / "m"
    assert piper.registry.user_models_dir == tmp_path / "u"

    with pytest.raises(TTSError) as exc_info:
        create_tts_engine(TTSSettings(engine="espeak"))
    assert exc_info.value.code is TTSErrorCode.ENGINE_NOT_FOUND
    assert "espeak" in exc_info.value.message
    assert "piper" in exc_info.value.message


def test_create_adapter_mock_selfbot_and_unknown() -> None:
    adapter = create_adapter(DiscordSettings(adapter="mock"), Secrets())
    assert isinstance(adapter, MockDiscordAdapter)

    with pytest.raises(AdapterNotAvailableError, match="token"):
        create_adapter(DiscordSettings(adapter="selfbot"), Secrets())
    with pytest.raises(AdapterNotAvailableError, match="token"):
        create_adapter(
            DiscordSettings(adapter="selfbot"),
            Secrets(discord_user_token=SecretStr("   ")),
        )

    selfbot = create_adapter(
        DiscordSettings(
            adapter="selfbot",
            target_user_id="123456789012345678",
            connect_timeout_s=11,
            leave_timeout_s=7,
            ready_timeout_s=44,
            ffmpeg_executable="/usr/bin/ffmpeg",
            self_deaf=True,
            self_mute=True,
        ),
        Secrets(discord_user_token=SecretStr("user-token-value")),
    )
    assert isinstance(selfbot, SelfbotDiscordAdapter)
    assert selfbot._target_user_id == "123456789012345678"
    assert selfbot._connect_timeout_s == 11
    assert selfbot._leave_timeout_s == 7
    assert selfbot._ready_timeout_s == 44
    assert selfbot._ffmpeg_executable == "/usr/bin/ffmpeg"
    assert selfbot._self_deaf is True
    assert selfbot._self_mute is True
    assert "user-token-value" not in repr(selfbot)

    with pytest.raises(AdapterNotAvailableError):
        create_adapter(DiscordSettings.model_construct(adapter="bot"), Secrets())
    with pytest.raises(AdapterNotAvailableError):
        create_adapter(DiscordSettings.model_construct(adapter="unknown"), Secrets())


async def test_build_application_from_settings(tmp_path: Path) -> None:
    from tests.helpers import make_settings

    settings = make_settings(tmp_path)
    secrets = Secrets()
    app = await build_application(settings, secrets)
    assert isinstance(app.adapter, MockDiscordAdapter)
    assert isinstance(app.tts, MockTTSEngine)
    assert app.secrets is secrets

    disabled = make_settings(tmp_path, discord={"enabled": False})
    with pytest.raises(ConfigError, match="discord.enabled"):
        await build_application(disabled, secrets)

    selfbot = make_settings(tmp_path, discord={"adapter": "selfbot"})
    with pytest.raises(AdapterNotAvailableError, match="token"):
        await build_application(selfbot, secrets)

    selfbot_with_token = make_settings(tmp_path, discord={"adapter": "selfbot"})
    app = await build_application(
        selfbot_with_token, Secrets(discord_user_token=SecretStr("test-token"))
    )
    assert isinstance(app.adapter, SelfbotDiscordAdapter)
    assert isinstance(app.tts, MockTTSEngine)


# ---- config files ----------------------------------------------------------
def test_example_config_is_valid_and_uses_selfbot_by_default() -> None:
    settings = load_settings(REPO_ROOT / "config" / "config.example.yaml")
    assert settings.discord.adapter == "selfbot"
    assert settings.discord.command_prefix == "!!!"
    assert settings.discord.target_user_id == ""
    assert settings.tts.engine == "piper"
    assert settings.tts.voice == "ru_RU-denis-medium"
    assert settings.storage.history_retention_hours == 24
    assert settings.api.enabled is False
    assert settings.logging.format == "json"


def test_env_example_lists_required_variables_and_has_no_values() -> None:
    text = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    for key in (
        "VOICEBRIDGE_DISCORD_USER_TOKEN=",
        "DISCORD_USER_TOKEN=",
        "VOICEBRIDGE_CONFIG=",
        "VOICEBRIDGE_DISCORD__TARGET_USER_ID=",
        "VOICEBRIDGE_HEARTBEAT_FILE=",
    ):
        assert key in text
    for line in text.splitlines():
        if line.startswith("VOICEBRIDGE_DISCORD_USER_TOKEN="):
            assert line.strip() == "VOICEBRIDGE_DISCORD_USER_TOKEN="


# ---- CLI -------------------------------------------------------------------
def test_main_version(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--version"]) == 0
    assert capsys.readouterr().out.strip() == __version__


def test_main_check_config_valid(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "discord:\n  adapter: mock\n  target_user_id: '123'\ntts:\n  engine: mock\n",
        encoding="utf-8",
    )
    assert main(["--config", str(cfg), "--check-config"]) == 0
    assert "Configuration is valid" in capsys.readouterr().out


def test_main_check_config_invalid_lists_field(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("tts:\n  speed: 9.0\n", encoding="utf-8")
    assert main(["--config", str(cfg), "--check-config"]) == 2
    captured = capsys.readouterr()
    assert "Configuration error" in captured.err
    assert "tts.speed" in captured.err


def test_main_rejects_secret_in_yaml_without_echoing_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("discord:\n  token: SUPER-SECRET-TOKEN\n", encoding="utf-8")
    assert main(["--config", str(cfg), "--check-config"]) == 2
    captured = capsys.readouterr()
    assert "Configuration error" in captured.err
    assert "SUPER-SECRET-TOKEN" not in captured.err
    assert "SUPER-SECRET-TOKEN" not in captured.out


def test_main_missing_config_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--config", str(tmp_path / "nope.yaml")]) == 2
    err = capsys.readouterr().err
    assert "Configuration error" in err
    assert "not found" in err


def test_main_with_env_overrides_from_check_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("discord:\n  adapter: mock\n", encoding="utf-8")
    monkeypatch.setenv("VOICEBRIDGE_LOGGING__LEVEL", "debug")
    assert main(["--config", str(cfg), "--check-config"]) == 0
    assert "Configuration is valid" in capsys.readouterr().out


# ---- real subprocess: startup and graceful shutdown ------------------------
def _write_service_config(tmp_path: Path) -> tuple[Path, Path, Path]:
    cfg = tmp_path / "config.yaml"
    hb = tmp_path / "data" / ".heartbeat"
    db = tmp_path / "data" / "voicebridge.db"
    tmp_dir = tmp_path / "data" / "tmp"
    cfg.write_text(
        "\n".join(
            [
                "discord:",
                "  adapter: mock",
                '  target_user_id: "100"',
                "tts:",
                "  engine: mock",
                "storage:",
                f'  database_path: "{db.as_posix()}"',
                f'  temp_dir: "{tmp_dir.as_posix()}"',
                "  cleanup_interval_s: 3600",
                "health:",
                f'  heartbeat_file: "{hb.as_posix()}"',
                "  heartbeat_interval_s: 0.5",
                "  heartbeat_max_age_s: 5",
                "logging:",
                "  level: INFO",
                "  format: json",
                "",
            ]
        ),
        encoding="utf-8",
    )
    return cfg, hb, db


def test_service_runs_and_shuts_down_gracefully_on_signal(tmp_path: Path) -> None:
    cfg, hb, db = _write_service_config(tmp_path)
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("VOICEBRIDGE_")}
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    popen_kwargs: dict[str, object] = {}
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(
        [sys.executable, "-m", "voicebridge", "--config", str(cfg)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        **popen_kwargs,  # type: ignore[arg-type]
    )
    assert proc.stdout is not None
    lines: queue.Queue[str] = queue.Queue()

    def _reader() -> None:
        assert proc.stdout is not None
        for raw in proc.stdout:
            lines.put(raw)

    thread = threading.Thread(target=_reader, daemon=True)
    thread.start()
    events: list[dict[str, object]] = []

    def _drain(timeout: float) -> bool:
        try:
            raw = lines.get(timeout=timeout)
        except queue.Empty:
            return False
        if raw.strip():
            events.append(json.loads(raw))
        return True

    try:
        deadline = time.monotonic() + 25
        started = False
        while time.monotonic() < deadline and proc.poll() is None:
            if _drain(0.1) and events[-1].get("event") == "SERVICE_STARTED":
                started = True
                break
        assert started, f"service did not start; events={events}"
        assert hb.is_file()

        if os.name == "nt":
            proc.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            proc.send_signal(signal.SIGINT)
        returncode = proc.wait(timeout=25)
        while _drain(0.3):
            pass
        thread.join(timeout=2)

        names = [event.get("event") for event in events]
        assert returncode == 0, f"events={names}"
        assert "SHUTDOWN_SIGNAL_RECEIVED" in names, names
        assert "SERVICE_STOPPING" in names, names
        assert names.index("SERVICE_STARTED") < names.index("SERVICE_STOPPING")
        assert any(
            event.get("event") == "STATE_CHANGED" and event.get("current") == "STOPPING"
            for event in events
        )
        assert not hb.exists()
        assert db.is_file()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
        if proc.stdout is not None and not proc.stdout.closed:
            proc.stdout.close()
        thread.join(timeout=2)
