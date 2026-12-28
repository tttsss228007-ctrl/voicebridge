from __future__ import annotations

import json
import socket
import time
from dataclasses import fields
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.conftest import EventCollector
from tests.fakes import FakeTTSEngine
from tests.helpers import make_settings, wait_until
from voicebridge import __version__
from voicebridge.config.loader import ConfigError
from voicebridge.config.settings import Secrets
from voicebridge.core.application import Application
from voicebridge.core.bootstrap import build_application
from voicebridge.core.events import (
    ErrorOccurred,
    ServiceStarted,
    ServiceStopping,
    StateChanged,
    VoiceSessionEnded,
)
from voicebridge.core.state_machine import State
from voicebridge.discord.mock import MockDiscordAdapter
from voicebridge.queue.models import QueueItemStatus
from voicebridge.storage.database import Database
from voicebridge.storage.repositories import HistoryRepository, SettingsRepository
from voicebridge.tts.interface import TTSError, TTSErrorCode
from voicebridge.utils.time import utc_now


async def _history_status(app: Application, message_id: str) -> QueueItemStatus | None:
    entry = await app.history.get(message_id)
    return entry.status if entry is not None else None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _make_app(
    tmp_path: Any, **overrides: Any
) -> tuple[Application, MockDiscordAdapter, FakeTTSEngine, EventCollector]:
    settings = make_settings(tmp_path, **overrides)
    adapter = MockDiscordAdapter()
    tts = FakeTTSEngine()
    app = Application(settings, adapter=adapter, tts=tts, secrets=Secrets())
    collector = EventCollector().register(app.bus)
    return app, adapter, tts, collector


async def test_application_lifecycle_status_workflow_and_shutdown(tmp_path: Path) -> None:
    app, adapter, tts, collector = _make_app(tmp_path)
    try:
        initial = await app.status()
        assert initial["ready"] is False
        assert initial["state"] == "STARTING"

        await app.start()

        status = await app.status()
        assert status["ready"] is True
        assert status["state"] == "IDLE"
        assert status["heartbeat_ok"] is True
        assert status["active_session_id"] is None
        assert adapter.started is True
        assert tts.validated == 1
        assert tts.warmed_up == 1
        assert app.settings.health.heartbeat_file.is_file()
        started_events = collector.of(ServiceStarted)
        assert [(e.version) for e in started_events] == [__version__]

        # Drive the same callbacks the real adapter would invoke.
        await adapter.emit_voice_state("100", "guild-1", "channel-1")
        await adapter.emit_message(
            message_id="m1",
            author_id="100",
            content="!!!  Привет   мир ",
            guild_id="guild-1",
            channel_id="channel-1",
        )
        await wait_until(
            lambda: _history_status(app, "m1"), message="history row",
        )
        await wait_until(
            lambda: _is_status(app, "m1", QueueItemStatus.COMPLETED), message="COMPLETED"
        )
        assert len(adapter.played) == 1
        assert tts.texts == ["Привет мир"]
        entry = await app.history.get("m1")
        assert entry is not None and entry.text == "Привет мир"
        assert app.session_manager is not None
        assert app.session_manager.state is State.ACTIVE
        status = await app.status()
        assert status["ready"] is True
        assert status["state"] == "ACTIVE"
        assert status["active_session_id"] == 1

        await app.stop()

        stopped = await app.status()
        assert stopped == {"ready": False, "state": "STOPPING"}
        assert adapter.closed is True
        assert adapter.leave_calls == 1
        assert tts.closed == 1
        assert not app.settings.health.heartbeat_file.exists()
        assert list(Path(app.settings.storage.temp_dir).iterdir()) == []
        assert [e.reason for e in collector.of(ServiceStopping)] == ["shutdown"]
        assert [(e.session_id, e.reason) for e in collector.of(VoiceSessionEnded)] == [
            (1, "shutdown")
        ]
        transitions = [
            (e.previous.value, e.current.value) for e in collector.of(StateChanged)
        ]
        assert transitions[:3] == [
            ("STARTING", "IDLE"),
            ("IDLE", "TARGET_DETECTED"),
            ("TARGET_DETECTED", "WAITING_FOR_COMMAND"),
        ]
        assert transitions[-1][1] == "STOPPING"

        # Second stop is a no-op.
        await app.stop()
        assert tts.closed == 1
        assert len(collector.of(ServiceStopping)) == 1
    finally:
        await app.stop()


async def _is_status(app: Application, message_id: str, status: QueueItemStatus) -> bool:
    return await _history_status(app, message_id) is status


async def test_startup_cleans_history_marks_stale_rows_and_keeps_saved_settings(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    db_path = settings.storage.database_path
    db = Database(db_path)
    await db.connect()
    history = HistoryRepository(db.session_factory)
    settings_repo = SettingsRepository(db.session_factory)
    now = utc_now()
    await history.record("old", "старое", now - timedelta(hours=30), QueueItemStatus.COMPLETED)
    await history.record("stale", "зависло", now - timedelta(hours=1), QueueItemStatus.PROCESSING)
    await history.record("done", "готово", now - timedelta(hours=1), QueueItemStatus.COMPLETED)
    await settings_repo.set("tts.voice", "ru_RU-dmitri-medium")
    await settings_repo.set("tts.speed", 1.3)
    await db.close()

    adapter = MockDiscordAdapter()
    tts = FakeTTSEngine()
    app = Application(settings, adapter=adapter, tts=tts, secrets=Secrets())
    try:
        await app.start()

        assert await app.history.get("old") is None
        stale = await app.history.get("stale")
        done = await app.history.get("done")
        assert stale is not None and stale.status is QueueItemStatus.CANCELLED
        assert done is not None and done.status is QueueItemStatus.COMPLETED
        assert await app.settings_repo.get("tts.voice") == "ru_RU-dmitri-medium"
        assert await app.settings_repo.get("tts.speed") == 1.3
    finally:
        await app.stop()

    # Settings and history survive a restart.
    db2 = Database(db_path)
    await db2.connect()
    try:
        repo = SettingsRepository(db2.session_factory)
        hist = HistoryRepository(db2.session_factory)
        assert await repo.get("tts.voice") == "ru_RU-dmitri-medium"
        assert await repo.get("tts.speed") == 1.3
        assert await hist.count() == 2
        restored = await hist.get("stale")
        assert restored is not None and restored.status is QueueItemStatus.CANCELLED
    finally:
        await db2.close()


async def test_startup_tts_validation_failure_is_reported_and_cleaned_up(
    tmp_path: Path,
) -> None:
    app, adapter, tts, collector = _make_app(tmp_path)
    tts.validate_error = TTSError(TTSErrorCode.MODEL_NOT_FOUND, "model file is missing")

    with pytest.raises(TTSError):
        await app.start()

    assert adapter.started is False
    assert adapter.closed is True
    assert tts.closed == 1
    assert app.session_manager is None
    assert not app.settings.health.heartbeat_file.exists()
    assert await app.status() == {"ready": False, "state": "STOPPING"}
    assert collector.of(ServiceStarted) == []
    errors = collector.of(ErrorOccurred)
    assert [(e.component, e.error_type, e.message) for e in errors] == [
        ("application", "MODEL_NOT_FOUND", "startup failed")
    ]
    stopping = collector.of(ServiceStopping)
    assert [e.reason for e in stopping] == ["startup_failed"]
    # The human-readable error must not leak into events.
    assert all("model file is missing" not in e.message for e in errors)

    await app.stop()  # idempotent after failed startup
    assert tts.closed == 1


async def test_startup_requires_target_user_id(tmp_path: Path) -> None:
    app, adapter, _, collector = _make_app(tmp_path, discord={"target_user_id": ""})

    with pytest.raises(ConfigError, match="target_user_id"):
        await app.start()

    assert adapter.started is False
    assert collector.of(ServiceStarted) == []
    errors = collector.of(ErrorOccurred)
    assert [(e.component, e.error_type, e.message) for e in errors] == [
        ("application", "ConfigError", "startup failed")
    ]
    await app.stop()


async def test_heartbeat_freshness_controls_readiness(tmp_path: Path) -> None:
    app, _, _, _ = _make_app(tmp_path, health={"heartbeat_max_age_s": 5})
    try:
        await app.start()
        assert (await app.status())["ready"] is True

        # Simulate a hung service: heartbeat file becomes stale.
        app.settings.health.heartbeat_file.write_text(str(time.time() - 100), encoding="utf-8")
        status = await app.status()
        assert status["ready"] is False
        assert status["heartbeat_ok"] is False
        assert "stale" in status["heartbeat"]
        assert status["state"] == "IDLE"

        app.heartbeat.write()
        assert (await app.status())["ready"] is True
    finally:
        await app.stop()


async def test_application_with_mock_tts_engine_runs_full_pipeline(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)  # tts.engine = mock, discord.adapter = mock
    app = await build_application(settings, Secrets())
    try:
        await app.start()
        adapter = app.adapter
        assert isinstance(adapter, MockDiscordAdapter)
        await adapter.emit_voice_state("100", "guild-1", "channel-1")
        await adapter.emit_message(
            message_id="m-pipe",
            author_id="100",
            content="!!! проверка пайплайна",
            guild_id="guild-1",
            channel_id="channel-1",
        )
        await wait_until(
            lambda: _is_status(app, "m-pipe", QueueItemStatus.COMPLETED), timeout=5.0
        )
        assert len(adapter.played) == 1
        assert adapter.played[0].suffix == ".wav"
        assert not adapter.played[0].exists()  # audio removed after playback
        status = await app.status()
        assert status["ready"] is True
        assert status["state"] == "ACTIVE"
    finally:
        await app.stop()


async def test_health_api_is_served_when_enabled(tmp_path: Path) -> None:
    port = _free_port()
    app, _, _, _ = _make_app(
        tmp_path, api={"enabled": True, "host": "127.0.0.1", "port": port}
    )
    base_url = f"http://127.0.0.1:{port}"
    try:
        await app.start()
        async with httpx.AsyncClient(timeout=3.0) as client:
            health = await client.get(f"{base_url}/health")
            assert health.status_code == 200
            assert health.json() == {"status": "ok"}

            ready = await client.get(f"{base_url}/ready")
            assert ready.status_code == 200
            body = ready.json()
            assert body["ready"] is True
            assert body["status"] == "ready"
            assert body["state"] == "IDLE"
            assert body["heartbeat_ok"] is True
            assert body["active_session_id"] is None
        # Logs remain JSON on stdout; the API must not print uvicorn banner noise
        # into structured records (verified indirectly: service is functional).
    finally:
        await app.stop()

    async with httpx.AsyncClient(timeout=1.0) as client:
        with pytest.raises(httpx.HTTPError):
            await client.get(f"{base_url}/health")


async def test_application_records_only_whitelisted_event_fields(tmp_path: Path) -> None:
    """Sanity check that the wiring does not attach message text or secrets to events."""
    app, adapter, _, collector = _make_app(tmp_path)
    try:
        await app.start()
        await adapter.emit_voice_state("100", "guild-1", "channel-1")
        await adapter.emit_message(
            message_id="m1",
            author_id="100",
            content="!!! секретный текст сообщения",
            guild_id="guild-1",
            channel_id="channel-1",
        )
        await wait_until(lambda: _is_status(app, "m1", QueueItemStatus.COMPLETED))
        serialized = json.dumps(
            [
                {f.name: repr(getattr(event, f.name)) for f in fields(event)}
                for event in collector.events
            ],
            ensure_ascii=False,
        )
        assert "секретный текст" not in serialized
        assert "VoiceSessionStarted" in collector.names()
    finally:
        await app.stop()
