"""Opt-in live scenario against a real Discord test server and real voice playback.

This test is skipped during the normal ``pytest`` run. To run it manually on a
test account/server (see README, section "Live-проверка"):

    $env:VB_LIVE_TEST = "1"
    $env:DISCORD_USER_TOKEN = "<user token of the selfbot account>"
    $env:VB_LIVE_TARGET_USER_ID = "<numeric id of the separate target account>"
    $env:VB_LIVE_VOICE_CHANNEL_ID = "<optional expected voice channel id>"
    # optional: VB_LIVE_MODELS_DIR, VB_LIVE_VOICE, VB_LIVE_SPEED, VB_LIVE_FFMPEG, VB_LIVE_TIMEOUT_S
    .\\.venv\\Scripts\\python.exe -m pytest tests/live -m live -s

The operator drives the *target* account: joins a voice channel after READY,
sends ``!!! Проверка связи`` in that channel's text chat, listens for the phrase
(subjective audio check cannot be automated) and leaves the channel.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest
from pydantic import SecretStr

from tests.conftest import EventCollector
from tests.helpers import make_settings, wait_until
from voicebridge.config.settings import Secrets
from voicebridge.core.bootstrap import build_application
from voicebridge.core.events import (
    QueueItemCompleted,
    QueueItemFailed,
    TargetDetected,
    TTSGenerationStarted,
    VoiceSessionEnded,
    VoiceSessionStarted,
)
from voicebridge.core.state_machine import State

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("VB_LIVE_TEST") != "1",
        reason="opt-in live test: set VB_LIVE_TEST=1 and see README (Live-проверка)",
    ),
]

REPO_ROOT = Path(__file__).resolve().parents[2]
_REQUIRED_MODELS = (
    "ru_RU-denis-medium.onnx",
    "ru_RU-denis-medium.onnx.json",
    "ru_RU-dmitri-medium.onnx",
    "ru_RU-dmitri-medium.onnx.json",
)


async def test_live_selfbot_voice_cycle(tmp_path: Path) -> None:
    pytest.importorskip("piper_tts")
    token = (
        os.environ.get("VOICEBRIDGE_DISCORD_USER_TOKEN")
        or os.environ.get("DISCORD_USER_TOKEN")
        or ""
    ).strip()
    if not token:
        pytest.fail(
            "Live test needs VOICEBRIDGE_DISCORD_USER_TOKEN or DISCORD_USER_TOKEN in the environment"
        )
    target_user_id = os.environ.get("VB_LIVE_TARGET_USER_ID", "").strip()
    if not target_user_id.isdigit():
        pytest.fail("Set VB_LIVE_TARGET_USER_ID to the numeric Discord ID of the target account")
    expected_channel_id = os.environ.get("VB_LIVE_VOICE_CHANNEL_ID", "").strip() or None
    timeout_s = float(os.environ.get("VB_LIVE_TIMEOUT_S", "180"))

    models_dir = Path(os.environ.get("VB_LIVE_MODELS_DIR", str(REPO_ROOT / "models")))
    missing = [name for name in _REQUIRED_MODELS if not (models_dir / name).is_file()]
    if missing:
        pytest.fail(
            f"Piper models are missing in {models_dir}: {missing}. "
            f"Run scripts/fetch_model.py --all --output {models_dir} or set VB_LIVE_MODELS_DIR."
        )
    ffmpeg_executable = os.environ.get("VB_LIVE_FFMPEG", "ffmpeg")
    ffmpeg_path = Path(ffmpeg_executable)
    resolved_ffmpeg = (
        str(ffmpeg_path) if ffmpeg_path.is_file() else shutil.which(ffmpeg_executable)
    )
    if resolved_ffmpeg is None:
        pytest.fail(f"ffmpeg not found ({ffmpeg_executable!r}); set VB_LIVE_FFMPEG to its full path")

    settings = make_settings(
        tmp_path,
        discord={
            "enabled": True,
            "adapter": "selfbot",
            "target_user_id": target_user_id,
            "command_prefix": "!!!",
            "connect_timeout_s": 20.0,
            "leave_timeout_s": 10.0,
            "ready_timeout_s": 60.0,
            "ffmpeg_executable": resolved_ffmpeg,
            "self_deaf": False,
            "self_mute": False,
        },
        tts={
            "engine": "piper",
            "language": "ru",
            "voice": os.environ.get("VB_LIVE_VOICE", "ru_RU-denis-medium"),
            "speed": float(os.environ.get("VB_LIVE_SPEED", "1.0")),
            "models_dir": str(models_dir),
            "user_models_dir": str(tmp_path / "user-models"),
            "synthesis_timeout_s": 60.0,
        },
        queue={"max_size": 5, "max_message_length": 100},
        session={
            "initial_delay_ms": 500,
            "connect_max_retries": 3,
            "reconnect_backoff_ms": 1000,
            "error_cooldown_ms": 3000,
        },
    )
    app = await build_application(settings, Secrets(discord_user_token=SecretStr(token)))
    collector = EventCollector().register(app.bus)
    try:
        await app.start()
        assert (await app.status())["ready"] is True
        print(
            "\n[LIVE] Сервис запущен. 1) Войдите целевым аккаунтом в голосовой канал. "
            "2) Напишите в текстовый чат этого канала: !!! Проверка связи. "
            "3) Дождитесь фразы и НЕ покидайте канал, пока не появится следующее сообщение [LIVE].",
            flush=True,
        )
        await wait_until(
            lambda: app.session_manager is not None
            and app.session_manager.state is State.WAITING_FOR_COMMAND,
            timeout=timeout_s,
            interval=0.1,
            message="target user to join a voice channel",
        )
        detected = collector.of(TargetDetected)
        assert detected, "TargetDetected event missing"
        if expected_channel_id is not None:
            assert detected[-1].channel_id == expected_channel_id, (
                f"Target joined channel {detected[-1].channel_id}, "
                f"expected {expected_channel_id}"
            )
        print(
            f"[LIVE] Целевой пользователь в канале {detected[-1].channel_id}. "
            "Жду команду !!! и завершение воспроизведения...",
            flush=True,
        )
        await wait_until(
            lambda: collector.of(QueueItemCompleted),
            timeout=timeout_s,
            interval=0.1,
            message="a synthesized phrase to be played",
        )
        started = collector.of(TTSGenerationStarted)
        assert started, "TTSGenerationStarted event missing"
        assert started[0].engine == "piper"
        assert started[0].voice == settings.tts.voice
        assert collector.of(VoiceSessionStarted), "VoiceSessionStarted event missing"
        print(
            "[LIVE] Фраза синтезирована и воспроизведена. "
            "Убедитесь, что звук слышен в канале (оцените на слух), затем покиньте голосовой канал.",
            flush=True,
        )
        await wait_until(
            lambda: app.session_manager is not None and app.session_manager.state is State.IDLE,
            timeout=timeout_s,
            interval=0.1,
            message="target user to leave the voice channel",
        )
        assert [e.reason for e in collector.of(VoiceSessionEnded)] == ["target_left_voice"]
        assert collector.of(QueueItemFailed) == []
        assert list(settings.storage.temp_dir.iterdir()) == []
        print("[LIVE] Цикл завершён: подключение, TTS, воспроизведение, выход и очистка.", flush=True)
    finally:
        await app.stop()

    status = await app.status()
    assert status["ready"] is False
    assert not settings.health.heartbeat_file.exists()
    assert list(settings.storage.temp_dir.iterdir()) == []
    assert collector.of(QueueItemFailed) == []
