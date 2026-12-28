from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from tests.conftest import EventCollector
from tests.fakes import FakeTTSEngine
from tests.helpers import make_settings, wait_until
from tests.selfbot_fakes import (
    FakeAudioSource,
    FakeClient,
    make_message,
    make_voice_member,
    make_voice_side,
)
from voicebridge.commands.dedup import MessageDeduplicator
from voicebridge.commands.parser import CommandParser
from voicebridge.config.settings import Secrets
from voicebridge.core.application import Application
from voicebridge.core.event_bus import EventBus
from voicebridge.core.events import (
    CommandRejected,
    QueueItemCancelled,
    QueueItemCompleted,
    VoiceSessionEnded,
    VoiceSessionStarted,
)
from voicebridge.core.session_manager import SessionManager
from voicebridge.core.state_machine import State
from voicebridge.discord.selfbot import SelfbotDiscordAdapter
from voicebridge.queue.models import QueueItemStatus
from voicebridge.storage.database import Database
from voicebridge.storage.repositories import HistoryRepository

TARGET_ID = "100"
SELF_ID = "999"
GUILD_ID = 777
CHANNEL_ID = 555
TOKEN = "user-token-SECRET-value"


async def test_selfbot_adapter_drives_session_manager_end_to_end(tmp_path: Path) -> None:
    database = Database(tmp_path / "voicebridge.db")
    await database.connect()
    history = HistoryRepository(database.session_factory)
    bus = EventBus()
    collector = EventCollector().register(bus)
    tts = FakeTTSEngine()
    temp_dir = tmp_path / "tmp"
    temp_dir.mkdir()

    client = FakeClient(user_id=int(SELF_ID))
    channel = client.add_voice_channel(GUILD_ID, CHANNEL_ID)
    sources: list[FakeAudioSource] = []

    def source_factory(path: Path) -> FakeAudioSource:
        source = FakeAudioSource(path)
        sources.append(source)
        return source

    adapter = SelfbotDiscordAdapter(
        token=TOKEN,
        target_user_id=TARGET_ID,
        connect_timeout_s=2.0,
        leave_timeout_s=1.0,
        ready_timeout_s=2.0,
        client_factory=lambda: client,
        audio_source_factory=source_factory,
    )
    manager = SessionManager(
        adapter=adapter,
        tts=tts,
        history=history,
        bus=bus,
        target_user_id=TARGET_ID,
        parser=CommandParser(prefix="!!!", max_length=50),
        deduplicator=MessageDeduplicator(),
        queue_max_size=5,
        temp_dir=temp_dir,
        synthesis_timeout_s=2.0,
        initial_delay_ms=0,
        connect_max_retries=2,
        reconnect_backoff_ms=10,
        error_cooldown_ms=40,
        connect_timeout_s=2.0,
        leave_timeout_s=1.0,
    )
    adapter.bind_events(manager)
    await manager.start()
    try:
        await adapter.start()

        target = make_voice_member(int(TARGET_ID), guild_id=GUILD_ID)
        await client.emit(
            "on_voice_state_update", target, make_voice_side(None), make_voice_side(CHANNEL_ID)
        )
        assert manager.state is State.WAITING_FOR_COMMAND

        await client.emit(
            "on_message",
            make_message(
                message_id=1,
                author_id=int(TARGET_ID),
                content="!!!  Привет   мир ",
                guild_id=GUILD_ID,
                channel_id=CHANNEL_ID,
            ),
        )

        await wait_until(lambda: channel.returned_voice_clients, message="voice joined")
        voice = channel.returned_voice_clients[0]
        await wait_until(lambda: voice.playing, message="playback started")
        assert manager.state is State.ACTIVE
        assert tts.texts == ["Привет мир"]
        assert len(sources) == 1
        assert sources[0].path.is_file()
        assert [e.session_id for e in collector.of(VoiceSessionStarted)] == [1]
        assert len(channel.connect_calls) == 1

        # Target leaves: SessionManager tears the session down through the adapter.
        await client.emit(
            "on_voice_state_update",
            target,
            make_voice_side(CHANNEL_ID),
            make_voice_side(None),
        )
        await wait_until(lambda: manager.state is State.IDLE, message="session ended")

        assert voice.stop_calls >= 1
        assert voice.playing is False
        assert voice.disconnect_calls == [True]
        assert client.voice_clients == []
        assert adapter.is_voice_connected is False
        ended = collector.of(VoiceSessionEnded)
        assert [(e.session_id, e.reason) for e in ended] == [(1, "target_left_voice")]
    finally:
        await manager.stop()
        await adapter.close()
        await database.close()


async def _history_status(app: Application, message_id: str) -> QueueItemStatus | None:
    entry = await app.history.get(message_id)
    return entry.status if entry is not None else None


async def test_application_with_selfbot_fake_client_full_cycle(tmp_path: Path) -> None:
    """Application + SelfbotDiscordAdapter (fake client): TTS, delete, leave, cleanup, close."""
    client = FakeClient(user_id=int(SELF_ID))
    channel = client.add_voice_channel(GUILD_ID, CHANNEL_ID)
    sources: list[FakeAudioSource] = []

    def source_factory(path: Path) -> FakeAudioSource:
        source = FakeAudioSource(path)
        sources.append(source)
        return source

    adapter = SelfbotDiscordAdapter(
        token=TOKEN,
        target_user_id=TARGET_ID,
        connect_timeout_s=2.0,
        leave_timeout_s=1.0,
        ready_timeout_s=2.0,
        client_factory=lambda: client,
        audio_source_factory=source_factory,
    )
    settings = make_settings(
        tmp_path,
        discord={"adapter": "mock", "target_user_id": TARGET_ID},
        tts={"engine": "mock"},
        queue={"max_size": 5, "max_message_length": 50},
        session={
            "initial_delay_ms": 0,
            "connect_max_retries": 2,
            "reconnect_backoff_ms": 10,
            "error_cooldown_ms": 50,
        },
    )
    tts = FakeTTSEngine()
    app = Application(settings, adapter=adapter, tts=tts, secrets=Secrets())
    collector = EventCollector().register(app.bus)
    await app.start()
    try:
        manager = app.session_manager
        assert manager is not None
        target = make_voice_member(int(TARGET_ID), guild_id=GUILD_ID)
        await client.emit(
            "on_voice_state_update", target, make_voice_side(None), make_voice_side(CHANNEL_ID)
        )
        assert manager.state is State.WAITING_FOR_COMMAND

        await client.emit(
            "on_message",
            make_message(
                message_id=1,
                author_id=int(TARGET_ID),
                content="!!!  Первое   сообщение ",
                guild_id=GUILD_ID,
                channel_id=CHANNEL_ID,
            ),
        )
        await wait_until(lambda: channel.returned_voice_clients, message="voice joined")
        voice = channel.returned_voice_clients[0]
        await wait_until(lambda: voice.playing, message="m1 playing")
        assert manager.state is State.ACTIVE
        assert len(sources) == 1
        assert sources[0].path.is_file()
        assert await _history_status(app, "1") is QueueItemStatus.PLAYING

        # While m1 plays: queue m2 and m3, delete m2 before it starts.
        for message_id, text in ((2, "второе"), (3, "третье")):
            await client.emit(
                "on_message",
                make_message(
                    message_id=message_id,
                    author_id=int(TARGET_ID),
                    content=f"!!! {text}",
                    guild_id=GUILD_ID,
                    channel_id=CHANNEL_ID,
                ),
            )
        assert await _history_status(app, "2") is QueueItemStatus.PENDING
        assert await _history_status(app, "3") is QueueItemStatus.PENDING
        await client.emit(
            "on_raw_message_delete", SimpleNamespace(message_id=2, channel_id=CHANNEL_ID)
        )
        assert await _history_status(app, "2") is QueueItemStatus.CANCELLED
        assert await _history_status(app, "1") is QueueItemStatus.PLAYING
        assert await _history_status(app, "3") is QueueItemStatus.PENDING

        # m1 finishes -> its audio is deleted; m2 is skipped; m3 starts playing.
        voice.finish()
        await wait_until(
            lambda: len(sources) == 2 and voice.playing, message="m3 playing"
        )
        await wait_until(
            lambda: _completed(app, "1"), message="m1 completed"
        )
        assert not sources[0].path.exists()
        assert sources[1].path.is_file()
        assert await _history_status(app, "2") is QueueItemStatus.CANCELLED
        assert await _history_status(app, "3") is QueueItemStatus.PLAYING

        # m3 finishes -> worker goes idle, all audio is removed.
        voice.finish()
        await wait_until(lambda: _completed(app, "3"), message="m3 completed")
        await wait_until(lambda: not voice.playing, message="playback idle")
        assert not sources[1].path.exists()
        assert tts.texts == ["Первое сообщение", "третье"]
        assert [e.message_id for e in collector.of(QueueItemCompleted)] == ["1", "3"]
        assert [(e.message_id, e.reason) for e in collector.of(QueueItemCancelled)] == [
            ("2", "message_deleted")
        ]
        assert list(settings.storage.temp_dir.iterdir()) == []
        assert collector.of(CommandRejected) == []

        # Target leaves: adapter disconnects and SessionManager returns to IDLE.
        await client.emit(
            "on_voice_state_update",
            target,
            make_voice_side(CHANNEL_ID),
            make_voice_side(None),
        )
        await wait_until(lambda: manager.state is State.IDLE, message="IDLE")
        assert voice.disconnect_calls == [True]
        assert client.voice_clients == []
        assert adapter.is_voice_connected is False
        assert [(e.session_id, e.reason) for e in collector.of(VoiceSessionEnded)] == [
            (1, "target_left_voice")
        ]
    finally:
        await app.stop()

    assert client.close_calls == 1
    assert client.closed_flag is True
    assert not settings.health.heartbeat_file.exists()
    assert list(settings.storage.temp_dir.iterdir()) == []
    await app.stop()  # idempotent
    assert client.close_calls == 1


async def _completed(app: Application, message_id: str) -> bool:
    return await _history_status(app, message_id) is QueueItemStatus.COMPLETED
