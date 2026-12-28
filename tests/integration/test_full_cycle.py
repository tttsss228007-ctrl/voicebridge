"""Stage 4: full-cycle integration tests through the real Application wiring.

The first test drives the real Piper TTS engine (catalog voice models from the
repository's ``models/`` directory, skipped when they are absent) through
``build_application`` + ``MockDiscordAdapter``: join, TTS, playback, deletion
cancellation, target leave, cleanup, graceful shutdown and restart with saved
settings. The second test uses the deterministic fake TTS engine to verify
reconnect/cancel/shutdown paths through the same Application composition root.
"""

from __future__ import annotations

import array
import asyncio
import importlib.util
import os
import sys
import wave
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import pytest

from tests.conftest import EventCollector
from tests.fakes import FakeTTSEngine
from tests.helpers import make_settings, wait_until
from voicebridge.config.settings import AppSettings, Secrets
from voicebridge.core.application import Application
from voicebridge.core.bootstrap import build_application
from voicebridge.core.events import (
    CommandRejected,
    ErrorOccurred,
    HistoryCleaned,
    QueueItemCancelIgnored,
    QueueItemCancelled,
    QueueItemCompleted,
    ReconnectScheduled,
    ServiceStopping,
    StateChanged,
    TTSGenerationStarted,
    VoiceSessionEnded,
    VoiceSessionStarted,
)
from voicebridge.core.state_machine import State
from voicebridge.discord.mock import MockDiscordAdapter
from voicebridge.queue.models import QueueItemStatus
from voicebridge.storage.database import Database
from voicebridge.storage.repositories import HistoryRepository, SettingsRepository
from voicebridge.tts.engines.piper import PiperTTSEngine
from voicebridge.tts.preferences import KEY_SPEED, KEY_VOICE, EffectiveTTSSettings
from voicebridge.utils.time import utc_now

REPO_ROOT = Path(__file__).resolve().parents[2]
MODELS_DIR = Path(os.environ.get("VB_TEST_MODELS_DIR", str(REPO_ROOT / "models")))
_REQUIRED_MODELS = (
    "ru_RU-denis-medium.onnx",
    "ru_RU-denis-medium.onnx.json",
    "ru_RU-dmitri-medium.onnx",
    "ru_RU-dmitri-medium.onnx.json",
)


def _real_piper_available() -> bool:
    if importlib.util.find_spec("piper_tts") is None:
        return False
    return all((MODELS_DIR / filename).is_file() for filename in _REQUIRED_MODELS)


requires_real_piper = pytest.mark.skipif(
    not _real_piper_available(),
    reason=(
        "real Piper voices are not available: install the 'piper' extra and run "
        f"scripts/fetch_model.py into {MODELS_DIR} (or set VB_TEST_MODELS_DIR)"
    ),
)


def _read_wav(path: Path) -> dict[str, int]:
    with wave.open(str(path), "rb") as wav:
        channels = wav.getnchannels()
        sample_width = wav.getsampwidth()
        sample_rate = wav.getframerate()
        frames = wav.getnframes()
        raw = wav.readframes(frames)
    assert channels == 1
    assert sample_width == 2
    assert sample_rate == 22050
    assert frames > 0
    samples = array.array("h")
    samples.frombytes(raw)
    if sys.byteorder == "big":
        samples.byteswap()
    peak = max(abs(min(samples)), abs(max(samples))) if samples else 0
    return {
        "channels": channels,
        "sample_width": sample_width,
        "sample_rate": sample_rate,
        "frames": frames,
        "duration_ms": int(round(frames * 1000 / sample_rate)),
        "peak": peak,
    }


@dataclass
class RealApp:
    app: Application
    adapter: MockDiscordAdapter
    played_wavs: list[dict[str, int]]
    collector: EventCollector


async def _build_real_app(settings: AppSettings) -> RealApp:
    app = await build_application(settings, Secrets())
    assert isinstance(app.adapter, MockDiscordAdapter)
    assert isinstance(app.tts, PiperTTSEngine)
    adapter = app.adapter
    played_wavs: list[dict[str, int]] = []
    original_play = adapter.play_audio

    async def recording_play(path: Path) -> None:
        # The file exists only while play_audio is running; validate it in-flight.
        played_wavs.append(_read_wav(path))
        await original_play(path)

    adapter.play_audio = recording_play  # type: ignore[method-assign]
    collector = EventCollector().register(app.bus)
    return RealApp(app=app, adapter=adapter, played_wavs=played_wavs, collector=collector)


async def _status(app: Application, message_id: str) -> QueueItemStatus | None:
    entry = await app.history.get(message_id)
    return entry.status if entry is not None else None


async def _wait_status(
    app: Application,
    message_id: str,
    status: QueueItemStatus,
    *,
    timeout: float = 15.0,
) -> None:
    async def matches() -> bool:
        return await _status(app, message_id) is status

    await wait_until(matches, timeout=timeout, message=f"{message_id} -> {status.value}")


@requires_real_piper
async def test_full_cycle_with_real_piper_delete_leave_cleanup_and_restart(
    tmp_path: Path,
) -> None:
    settings = make_settings(
        tmp_path,
        tts={
            "engine": "piper",
            "voice": "ru_RU-denis-medium",
            "speed": 1.0,
            "models_dir": str(MODELS_DIR),
            "user_models_dir": str(tmp_path / "user-models"),
            "synthesis_timeout_s": 60.0,
        },
        queue={"max_size": 5, "max_message_length": 100},
        session={
            "initial_delay_ms": 0,
            "connect_max_retries": 2,
            "reconnect_backoff_ms": 10,
            "error_cooldown_ms": 100,
        },
    )
    temp_dir = settings.storage.temp_dir
    heartbeat_file = settings.health.heartbeat_file

    first = await _build_real_app(settings)
    app1, adapter1, collector1 = first.app, first.adapter, first.collector
    try:
        await app1.start()
        assert app1.effective_tts == EffectiveTTSSettings(
            engine="piper", voice="ru_RU-denis-medium", speed=1.0
        )
        assert isinstance(app1.tts, PiperTTSEngine)
        assert app1.tts.loaded_voices == ("ru_RU-denis-medium",)
        status = await app1.status()
        assert status["ready"] is True
        assert status["state"] == "IDLE"
        assert heartbeat_file.is_file()

        # Target joins voice: the service only waits and does not occupy the channel.
        await adapter1.emit_voice_state("100", "guild-1", "channel-1")
        manager = app1.session_manager
        assert manager is not None
        assert manager.state is State.WAITING_FOR_COMMAND
        assert adapter1.join_attempts == 0

        gate = asyncio.Event()
        adapter1.arm_playback(gate=gate)
        await adapter1.emit_message(
            message_id="m1",
            author_id="100",
            content="!!!  Привет   мир ",
            guild_id="guild-1",
            channel_id="channel-1",
        )
        await wait_until(
            lambda: adapter1.play_started.is_set(), timeout=15.0, message="m1 playback"
        )
        assert manager.state is State.ACTIVE
        assert adapter1.join_calls == [("guild-1", "channel-1")]
        assert await _status(app1, "m1") is QueueItemStatus.PLAYING
        assert len(first.played_wavs) == 1
        assert first.played_wavs[0]["peak"] > 0
        assert first.played_wavs[0]["duration_ms"] > 100

        # Two more commands arrive while m1 is playing; m2 is deleted before playback.
        await adapter1.emit_message(
            message_id="m2",
            author_id="100",
            content="!!! второе сообщение",
            guild_id="guild-1",
            channel_id="channel-1",
        )
        await adapter1.emit_message(
            message_id="m3",
            author_id="100",
            content="!!! третье сообщение",
            guild_id="guild-1",
            channel_id="channel-1",
        )
        assert await _status(app1, "m2") is QueueItemStatus.PENDING
        assert await _status(app1, "m3") is QueueItemStatus.PENDING

        await adapter1.emit_message_deleted("m2", channel_id="other-channel")
        assert await _status(app1, "m2") is QueueItemStatus.PENDING  # wrong channel: ignored
        await adapter1.emit_message_deleted("m2", channel_id="channel-1")
        assert await _status(app1, "m2") is QueueItemStatus.CANCELLED
        await adapter1.emit_message_deleted("m1", channel_id="channel-1")
        assert await _status(app1, "m1") is QueueItemStatus.PLAYING  # already playing

        gate.set()
        await _wait_status(app1, "m1", QueueItemStatus.COMPLETED)
        await _wait_status(app1, "m3", QueueItemStatus.COMPLETED)
        assert await _status(app1, "m2") is QueueItemStatus.CANCELLED
        assert len(first.played_wavs) == 2
        assert all(wav["peak"] > 0 for wav in first.played_wavs)
        assert [e.message_id for e in collector1.of(QueueItemCompleted)] == ["m1", "m3"]
        assert [(e.message_id, e.reason) for e in collector1.of(QueueItemCancelled)] == [
            ("m2", "message_deleted")
        ]
        assert [(e.message_id, e.reason) for e in collector1.of(QueueItemCancelIgnored)] == [
            ("m1", "already_playing")
        ]
        tts_started = collector1.of(TTSGenerationStarted)
        assert [e.voice for e in tts_started] == ["ru_RU-denis-medium", "ru_RU-denis-medium"]
        assert {e.engine for e in tts_started} == {"piper"}
        # Audio files are removed right after playback; temp dir is empty.
        assert all(not path.exists() for path in adapter1.played)
        assert list(temp_dir.iterdir()) == []
        assert await app1.history.count() == 3

        # Target leaves: session ends, service returns to IDLE, queue is empty.
        await adapter1.emit_voice_state("100", "guild-1", None)
        await wait_until(lambda: manager.state is State.IDLE, timeout=3.0, message="IDLE")
        assert adapter1.leave_calls == 1
        assert adapter1.is_voice_connected is False
        assert manager.active_session_id is None
        assert [(e.session_id, e.reason) for e in collector1.of(VoiceSessionEnded)] == [
            (1, "target_left_voice")
        ]
        assert list(temp_dir.iterdir()) == []
    finally:
        await app1.stop()

    # Graceful shutdown cleaned up runtime resources and closed Piper models.
    assert adapter1.closed is True
    assert not heartbeat_file.exists()
    assert list(temp_dir.iterdir()) == []
    assert isinstance(app1.tts, PiperTTSEngine)
    assert app1.tts.loaded_voices == ()
    assert [e.reason for e in collector1.of(ServiceStopping)] == ["shutdown"]
    assert [e.current.value for e in collector1.of(StateChanged)][-1] == "STOPPING"
    assert collector1.of(ErrorOccurred) == []

    # ---- downtime: saved TTS preferences, expired/stale history, orphan temp files ----
    db = Database(settings.storage.database_path)
    await db.connect()
    try:
        settings_repo = SettingsRepository(db.session_factory)
        history = HistoryRepository(db.session_factory)
        await settings_repo.set(KEY_VOICE, "ru_RU-dmitri-medium")
        await settings_repo.set(KEY_SPEED, 1.25)
        now = utc_now()
        await history.record(
            "expired", "старое сообщение", now - timedelta(hours=30), QueueItemStatus.COMPLETED
        )
        await history.record(
            "stale", "зависло при падении", now - timedelta(minutes=5), QueueItemStatus.PLAYING
        )
    finally:
        await db.close()
    orphan_wav = temp_dir / "vb-1-99.wav"
    orphan_part = temp_dir / ".vb-1-100.wav.deadbeef.part"
    orphan_wav.write_bytes(b"RIFF-orphan-wav")
    orphan_part.write_bytes(b"partial")

    # Second run with the same YAML: persisted voice/speed win over config defaults.
    second = await _build_real_app(settings)
    app2, adapter2, collector2 = second.app, second.adapter, second.collector
    try:
        await app2.start()
        assert app2.effective_tts == EffectiveTTSSettings(
            engine="piper", voice="ru_RU-dmitri-medium", speed=1.25
        )
        assert isinstance(app2.tts, PiperTTSEngine)
        assert app2.tts.voice == "ru_RU-dmitri-medium"
        assert app2.tts.speed == 1.25
        assert app2.tts.loaded_voices == ("ru_RU-dmitri-medium",)
        assert (await app2.status())["ready"] is True
        assert await app2.settings_repo.get_many((KEY_VOICE, KEY_SPEED)) == {
            KEY_VOICE: "ru_RU-dmitri-medium",
            KEY_SPEED: 1.25,
        }
        # Startup cleanup: expired history removed, stale row cancelled, temp orphans removed.
        assert [e.removed for e in collector2.of(HistoryCleaned)] == [1]
        assert await app2.history.get("expired") is None
        stale = await app2.history.get("stale")
        assert stale is not None and stale.status is QueueItemStatus.CANCELLED
        assert not orphan_wav.exists()
        assert not orphan_part.exists()
        assert list(temp_dir.iterdir()) == []
        # Previously completed history survives the restart.
        assert await _status(app2, "m1") is QueueItemStatus.COMPLETED
        assert await _status(app2, "m2") is QueueItemStatus.CANCELLED
        assert await _status(app2, "m3") is QueueItemStatus.COMPLETED

        manager2 = app2.session_manager
        assert manager2 is not None
        await adapter2.emit_voice_state("100", "guild-1", "channel-1")
        assert manager2.state is State.WAITING_FOR_COMMAND

        # A redelivered message_id from the previous run is rejected via SQLite dedup.
        await adapter2.emit_message(
            message_id="m1",
            author_id="100",
            content="!!! Привет мир",
            guild_id="guild-1",
            channel_id="channel-1",
        )
        await wait_until(
            lambda: [
                e
                for e in collector2.of(CommandRejected)
                if e.message_id == "m1" and e.reason == "duplicate"
            ],
            message="duplicate rejection after restart",
        )
        assert second.played_wavs == []
        assert await _status(app2, "m1") is QueueItemStatus.COMPLETED

        # New command is synthesized with the persisted voice and speed.
        await adapter2.emit_message(
            message_id="m4",
            author_id="100",
            content="!!! Проверка после перезапуска",
            guild_id="guild-1",
            channel_id="channel-1",
        )
        await _wait_status(app2, "m4", QueueItemStatus.COMPLETED)
        assert len(second.played_wavs) == 1
        assert second.played_wavs[0]["peak"] > 0
        started2 = collector2.of(TTSGenerationStarted)
        assert [e.voice for e in started2] == ["ru_RU-dmitri-medium"]
        assert [e.engine for e in started2] == ["piper"]
        assert [e.message_id for e in collector2.of(QueueItemCompleted)] == ["m4"]
        assert all(not path.exists() for path in adapter2.played)
        assert await _status(app2, "m4") is QueueItemStatus.COMPLETED
        assert list(temp_dir.iterdir()) == []

        await adapter2.emit_voice_state("100", "guild-1", None)
        await wait_until(lambda: manager2.state is State.IDLE, timeout=3.0, message="IDLE")
        assert adapter2.leave_calls == 1
        assert [(e.reason) for e in collector2.of(VoiceSessionEnded)] == ["target_left_voice"]
        assert collector2.of(ErrorOccurred) == []
    finally:
        await app2.stop()

    assert adapter2.closed is True
    assert not heartbeat_file.exists()
    assert list(temp_dir.iterdir()) == []
    assert isinstance(app2.tts, PiperTTSEngine)
    assert app2.tts.loaded_voices == ()

    # Final on-disk state: saved settings and history survived the second shutdown.
    db2 = Database(settings.storage.database_path)
    await db2.connect()
    try:
        final_settings = SettingsRepository(db2.session_factory)
        final_history = HistoryRepository(db2.session_factory)
        assert await final_settings.get(KEY_VOICE) == "ru_RU-dmitri-medium"
        assert await final_settings.get(KEY_SPEED) == 1.25
        assert await final_history.count() == 5
        assert await final_history.get("expired") is None
        expected = {
            "m1": QueueItemStatus.COMPLETED,
            "m2": QueueItemStatus.CANCELLED,
            "m3": QueueItemStatus.COMPLETED,
            "m4": QueueItemStatus.COMPLETED,
            "stale": QueueItemStatus.CANCELLED,
        }
        for message_id, expected_status in expected.items():
            entry = await final_history.get(message_id)
            assert entry is not None and entry.status is expected_status
    finally:
        await db2.close()


async def test_application_reconnect_cancel_and_shutdown(tmp_path: Path) -> None:
    """Deterministic full-path checks: connect retries, cancel in flight, reconnect, shutdown."""
    settings = make_settings(
        tmp_path,
        session={
            "initial_delay_ms": 0,
            "connect_max_retries": 3,
            "reconnect_backoff_ms": 10,
            "error_cooldown_ms": 80,
        },
        queue={"max_size": 5, "max_message_length": 50},
    )
    adapter = MockDiscordAdapter()
    tts = FakeTTSEngine()
    app = Application(settings, adapter=adapter, tts=tts, secrets=Secrets())
    collector = EventCollector().register(app.bus)
    temp_dir = settings.storage.temp_dir
    await app.start()
    try:
        manager = app.session_manager
        assert manager is not None
        await adapter.emit_voice_state("100", "guild-1", "channel-1")
        assert manager.state is State.WAITING_FOR_COMMAND

        # 1) Connect fails twice, third attempt succeeds; the command still plays.
        adapter.join_failures_remaining = 2
        await adapter.emit_message(
            message_id="m1",
            author_id="100",
            content="!!! один",
            guild_id="guild-1",
            channel_id="channel-1",
        )
        await _wait_status(app, "m1", QueueItemStatus.COMPLETED)
        assert adapter.join_attempts == 3
        assert adapter.join_calls == [("guild-1", "channel-1")]
        assert [
            (e.attempt, e.delay_ms, e.reason) for e in collector.of(ReconnectScheduled)
        ] == [(1, 10, "ConnectionError"), (2, 20, "ConnectionError")]
        assert [e.session_id for e in collector.of(VoiceSessionStarted)] == [1]
        assert manager.state is State.ACTIVE
        assert tts.texts == ["один"]

        # 2) Message deleted while its synthesis is in flight is cancelled and skipped.
        tts.hold_next_synthesis()
        await adapter.emit_message(
            message_id="m2",
            author_id="100",
            content="!!! два",
            guild_id="guild-1",
            channel_id="channel-1",
        )
        await tts.wait_synthesis_started()
        await _wait_status(app, "m2", QueueItemStatus.PROCESSING, timeout=3.0)
        await adapter.emit_message(
            message_id="m3",
            author_id="100",
            content="!!! три",
            guild_id="guild-1",
            channel_id="channel-1",
        )
        assert await _status(app, "m3") is QueueItemStatus.PENDING
        await adapter.emit_message_deleted("m2", channel_id="channel-1")
        assert await _status(app, "m2") is QueueItemStatus.CANCELLED
        tts.release_synthesis()
        await _wait_status(app, "m3", QueueItemStatus.COMPLETED)
        assert await _status(app, "m2") is QueueItemStatus.CANCELLED
        assert tts.texts == ["один", "два", "три"]
        assert len(adapter.played) == 2  # m2 was synthesized but never played
        assert [e.message_id for e in collector.of(QueueItemCompleted)] == ["m1", "m3"]
        cancelled = collector.of(QueueItemCancelled)
        assert [(e.message_id, e.reason) for e in cancelled] == [
            ("m2", "message_deleted")
        ]
        assert list(temp_dir.iterdir()) == []

        # 3) Voice connection loss: ERROR, cooldown, then a new command reconnects.
        await adapter.emit_voice_disconnected()
        await wait_until(lambda: manager.state is State.ERROR, timeout=3.0, message="ERROR")
        assert adapter.leave_calls == 1
        assert adapter.is_voice_connected is False
        ended = collector.of(VoiceSessionEnded)
        assert [(e.session_id, e.reason) for e in ended] == [(1, "voice_connection_lost")]
        assert [(e.component, e.error_type) for e in collector.of(ErrorOccurred)] == [
            ("session_manager", "VoiceConnectionLost")
        ]
        await wait_until(
            lambda: manager.state is State.WAITING_FOR_COMMAND,
            timeout=3.0,
            message="WAITING_FOR_COMMAND after cooldown",
        )
        await adapter.emit_message(
            message_id="m4",
            author_id="100",
            content="!!! четыре",
            guild_id="guild-1",
            channel_id="channel-1",
        )
        await _wait_status(app, "m4", QueueItemStatus.COMPLETED)
        assert adapter.join_calls == [("guild-1", "channel-1"), ("guild-1", "channel-1")]
        assert [e.session_id for e in collector.of(VoiceSessionStarted)] == [1, 2]
        assert len(adapter.played) == 3

        # 4) Shutdown while playing with another item pending: cancel queue, stop player, leave.
        gate = asyncio.Event()
        adapter.arm_playback(gate=gate)
        await adapter.emit_message(
            message_id="m5",
            author_id="100",
            content="!!! пять",
            guild_id="guild-1",
            channel_id="channel-1",
        )
        await wait_until(lambda: adapter.play_started.is_set(), timeout=3.0, message="m5 playing")
        await adapter.emit_message(
            message_id="m6",
            author_id="100",
            content="!!! шесть",
            guild_id="guild-1",
            channel_id="channel-1",
        )
        assert await _status(app, "m5") is QueueItemStatus.PLAYING
        assert await _status(app, "m6") is QueueItemStatus.PENDING

        await asyncio.wait_for(app.stop(), timeout=5.0)

        assert manager.state is State.STOPPING
        assert manager.active_session_id is None
        assert adapter.stop_calls == 1
        assert adapter.leave_calls == 2
        assert adapter.closed is True
        assert tts.closed == 1
        shutdown_cancelled = [
            e for e in collector.of(QueueItemCancelled) if e.reason == "shutdown"
        ]
        assert sorted(e.message_id for e in shutdown_cancelled) == ["m5", "m6"]
        assert [(e.session_id, e.reason) for e in collector.of(VoiceSessionEnded)][-1] == (
            2,
            "shutdown",
        )
        assert [e.reason for e in collector.of(ServiceStopping)] == ["shutdown"]
        assert not settings.health.heartbeat_file.exists()
        assert list(temp_dir.iterdir()) == []

        # The Application database is closed by stop(); verify persisted statuses via a fresh connection.
        db = Database(settings.storage.database_path)
        await db.connect()
        try:
            persisted = HistoryRepository(db.session_factory)
            entries = [
                await persisted.get(mid) for mid in ("m1", "m2", "m3", "m4", "m5", "m6")
            ]
            assert [entry.status if entry is not None else None for entry in entries] == [
                QueueItemStatus.COMPLETED,
                QueueItemStatus.CANCELLED,
                QueueItemStatus.COMPLETED,
                QueueItemStatus.COMPLETED,
                QueueItemStatus.CANCELLED,
                QueueItemStatus.CANCELLED,
            ]
        finally:
            await db.close()

        # Idempotent second stop.
        await app.stop()
        assert tts.closed == 1
        assert adapter.leave_calls == 2
        assert len(collector.of(ServiceStopping)) == 1
    finally:
        await app.stop()
