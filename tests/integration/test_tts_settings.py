from __future__ import annotations

import pytest

from tests.conftest import EventCollector
from tests.fakes import FakeTTSEngine
from tests.helpers import make_settings, wait_until
from voicebridge.config.settings import AppSettings, Secrets
from voicebridge.core.application import Application
from voicebridge.core.events import TTSGenerationStarted
from voicebridge.discord.mock import MockDiscordAdapter
from voicebridge.queue.models import QueueItemStatus
from voicebridge.storage.database import Database
from voicebridge.storage.repositories import SettingsRepository
from voicebridge.tts.preferences import (
    KEY_ENGINE,
    KEY_SPEED,
    KEY_VOICE,
    EffectiveTTSSettings,
)


def _make_app(
    tmp_path: object, settings: AppSettings | None = None, **overrides: object
) -> tuple[Application, MockDiscordAdapter, FakeTTSEngine, EventCollector]:
    use_settings = settings or make_settings(tmp_path, **overrides)
    adapter = MockDiscordAdapter()
    tts = FakeTTSEngine()
    app = Application(use_settings, adapter=adapter, tts=tts, secrets=Secrets())
    collector = EventCollector().register(app.bus)
    return app, adapter, tts, collector


async def _send_command(app: Application, adapter: MockDiscordAdapter, text: str = "!!! голос") -> None:
    if app.session_manager is not None and app.session_manager.state.value != "ACTIVE":
        await adapter.emit_voice_state("100", "guild-1", "channel-1")
    await adapter.emit_message(
        message_id="msg-tts",
        author_id="100",
        content=text,
        guild_id="guild-1",
        channel_id="channel-1",
    )
    await wait_until(
        lambda: _completed(app, "msg-tts"), message="TTS message completed", timeout=5.0
    )


async def _completed(app: Application, message_id: str) -> bool:
    entry = await app.history.get(message_id)
    return entry is not None and entry.status is QueueItemStatus.COMPLETED


async def test_startup_seeds_tts_settings_and_passes_them_through_pipeline(
    tmp_path: object,
) -> None:
    app, adapter, tts, collector = _make_app(
        tmp_path,
        tts={
            "engine": "mock",
            "voice": "ru_RU-dmitri-medium",
            "speed": 0.9,
            "synthesis_timeout_s": 15.0,
        },
    )
    try:
        await app.start()

        assert app.effective_tts == EffectiveTTSSettings(
            engine="mock", voice="ru_RU-dmitri-medium", speed=0.9
        )
        assert tts.lifecycle == ["configure", "validate", "warmup"]
        assert tts.configured == [("ru_RU-dmitri-medium", 0.9)]
        assert await app.settings_repo.get_many((KEY_ENGINE, KEY_VOICE, KEY_SPEED)) == {
            KEY_ENGINE: "mock",
            KEY_VOICE: "ru_RU-dmitri-medium",
            KEY_SPEED: 0.9,
        }
        assert app.session_manager is not None
        assert app.session_manager.tts_voice == "ru_RU-dmitri-medium"
        assert app.session_manager.tts_speed == 0.9

        await _send_command(app, adapter)

        assert len(tts.requests) == 1
        assert tts.requests[0].voice == "ru_RU-dmitri-medium"
        assert tts.requests[0].speed == 0.9
        started = collector.of(TTSGenerationStarted)
        assert len(started) == 1
        assert started[0].voice == "ru_RU-dmitri-medium"
        assert started[0].engine == "fake"
    finally:
        await app.stop()
    assert tts.lifecycle[-1] == "close"


async def test_persisted_voice_and_speed_override_yaml_after_restart(
    tmp_path: object,
) -> None:
    settings = make_settings(
        tmp_path,
        tts={"engine": "mock", "voice": "ru_RU-denis-medium", "speed": 1.0},
    )
    # First run seeds SQLite from YAML.
    app1, adapter1, tts1, _ = _make_app(tmp_path, settings=settings)
    try:
        await app1.start()
        assert app1.effective_tts == EffectiveTTSSettings(
            engine="mock", voice="ru_RU-denis-medium", speed=1.0
        )
        assert tts1.configured == [("ru_RU-denis-medium", 1.0)]
    finally:
        await app1.stop()

    # Simulate a future voice/speed change stored in SQLite.
    db = Database(settings.storage.database_path)
    await db.connect()
    try:
        repo = SettingsRepository(db.session_factory)
        await repo.set(KEY_VOICE, "ru_RU-dmitri-medium")
        await repo.set(KEY_SPEED, 1.35)
    finally:
        await db.close()

    # Second run with the same YAML keeps the persisted preferences.
    app2, adapter2, tts2, collector2 = _make_app(tmp_path, settings=settings)
    try:
        await app2.start()
        assert app2.effective_tts == EffectiveTTSSettings(
            engine="mock", voice="ru_RU-dmitri-medium", speed=1.35
        )
        assert tts2.configured == [("ru_RU-dmitri-medium", 1.35)]
        assert await app2.settings_repo.get(KEY_VOICE) == "ru_RU-dmitri-medium"
        assert await app2.settings_repo.get(KEY_SPEED) == 1.35

        await _send_command(app2, adapter2)
        assert tts2.requests[0].voice == "ru_RU-dmitri-medium"
        assert tts2.requests[0].speed == 1.35
        assert collector2.of(TTSGenerationStarted)[0].voice == "ru_RU-dmitri-medium"
    finally:
        await app2.stop()


async def test_invalid_persisted_settings_are_repaired_at_startup(
    tmp_path: object,
) -> None:
    settings = make_settings(
        tmp_path,
        tts={"engine": "mock", "voice": "ru_RU-denis-medium", "speed": 1.0},
    )
    db = Database(settings.storage.database_path)
    await db.connect()
    try:
        repo = SettingsRepository(db.session_factory)
        await repo.set(KEY_ENGINE, "piper")  # differs from configured deployment engine
        await repo.set(KEY_VOICE, 123)
        await repo.set(KEY_SPEED, 99)
    finally:
        await db.close()

    app, _, tts, _ = _make_app(tmp_path, settings=settings)
    try:
        await app.start()
        assert app.effective_tts == EffectiveTTSSettings(
            engine="mock", voice="ru_RU-denis-medium", speed=1.0
        )
        assert tts.configured == [("ru_RU-denis-medium", 1.0)]
        assert await app.settings_repo.get_many((KEY_ENGINE, KEY_VOICE, KEY_SPEED)) == {
            KEY_ENGINE: "mock",
            KEY_VOICE: "ru_RU-denis-medium",
            KEY_SPEED: 1.0,
        }
    finally:
        await app.stop()


async def test_startup_configure_failure_is_reported_with_unified_error(
    tmp_path: object,
) -> None:
    from voicebridge.core.events import ErrorOccurred
    from voicebridge.tts.interface import TTSError, TTSErrorCode

    app, adapter, tts, collector = _make_app(tmp_path)
    assert isinstance(app.tts, FakeTTSEngine)

    async def failing_configure(*, voice: str | None = None, speed: float | None = None) -> None:
        raise TTSError(TTSErrorCode.MODEL_NOT_FOUND, "configured voice is missing")

    tts.configure = failing_configure  # type: ignore[method-assign]
    with pytest.raises(TTSError) as exc_info:
        await app.start()
    assert exc_info.value.code is TTSErrorCode.MODEL_NOT_FOUND
    assert adapter.started is False
    assert tts.validated == 0
    assert tts.warmed_up == 0
    errors = collector.of(ErrorOccurred)
    assert [(e.component, e.error_type, e.message) for e in errors] == [
        ("application", "MODEL_NOT_FOUND", "startup failed")
    ]
    await app.stop()
