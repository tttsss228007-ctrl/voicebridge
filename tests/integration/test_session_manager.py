from __future__ import annotations

import asyncio
import itertools
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import EventCollector
from tests.fakes import FakeTTSEngine
from tests.helpers import settle, wait_until
from voicebridge.commands.dedup import MessageDeduplicator
from voicebridge.commands.parser import CommandParser
from voicebridge.core.event_bus import EventBus
from voicebridge.core.events import (
    CommandRejected,
    ErrorOccurred,
    QueueItemCancelIgnored,
    QueueItemCancelled,
    QueueItemCompleted,
    ReconnectScheduled,
    StateChanged,
    TargetDetected,
    TargetLeft,
    TTSGenerationCompleted,
    TTSGenerationStarted,
    VoiceSessionEnded,
    VoiceSessionStarted,
)
from voicebridge.core.session_manager import SessionManager
from voicebridge.core.state_machine import State
from voicebridge.discord.mock import MockDiscordAdapter
from voicebridge.queue.models import QueueItemStatus
from voicebridge.storage.database import Database
from voicebridge.storage.repositories import HistoryRepository
from voicebridge.utils.time import utc_now

TARGET = "100"
GUILD = "guild-1"
CHANNEL = "channel-1"
CHANNEL_2 = "channel-2"
_DB_IDS = itertools.count(1)


@dataclass
class ManagerHarness:
    manager: SessionManager
    adapter: MockDiscordAdapter
    engine: FakeTTSEngine
    history: HistoryRepository
    database: Database
    bus: EventBus
    collector: EventCollector
    temp_dir: Path


@pytest.fixture
async def make_manager(
    tmp_path: Path, bus: EventBus, collector: EventCollector
) -> AsyncIterator[Callable[..., Any]]:
    created: list[ManagerHarness] = []

    async def _make(*, auto_start: bool = True, **overrides: Any) -> ManagerHarness:
        index = next(_DB_IDS)
        database = Database(tmp_path / f"session-{index}.db")
        await database.connect()
        history = HistoryRepository(database.session_factory)
        adapter = MockDiscordAdapter()
        engine = FakeTTSEngine()
        temp_dir = tmp_path / f"tmp-{index}"
        temp_dir.mkdir(parents=True, exist_ok=True)
        params: dict[str, Any] = {
            "target_user_id": TARGET,
            "queue_max_size": 5,
            "synthesis_timeout_s": 2.0,
            "initial_delay_ms": 0,
            "connect_max_retries": 2,
            "reconnect_backoff_ms": 10,
            "error_cooldown_ms": 40,
            "connect_timeout_s": 1.0,
            "leave_timeout_s": 1.0,
        }
        params.update(overrides)
        manager = SessionManager(
            adapter=adapter,
            tts=engine,
            history=history,
            bus=bus,
            parser=CommandParser(prefix="!!!", max_length=50),
            deduplicator=MessageDeduplicator(),
            temp_dir=temp_dir,
            **params,
        )
        adapter.bind_events(manager)
        harness = ManagerHarness(
            manager=manager,
            adapter=adapter,
            engine=engine,
            history=history,
            database=database,
            bus=bus,
            collector=collector,
            temp_dir=temp_dir,
        )
        created.append(harness)
        if auto_start:
            await manager.start()
        return harness

    try:
        yield _make
    finally:
        for harness in created:
            try:
                await harness.manager.stop()
            finally:
                await harness.database.close()


async def join(h: ManagerHarness, channel: str | None = CHANNEL, guild: str = GUILD) -> None:
    await h.adapter.emit_voice_state(TARGET, guild, channel)


async def say(
    h: ManagerHarness,
    message_id: str,
    text: str = "привет",
    *,
    author: str = TARGET,
    channel: str = CHANNEL,
    guild: str | None = GUILD,
    content: str | None = None,
    author_is_bot: bool = False,
    created_at: datetime | None = None,
) -> None:
    await h.adapter.emit_message(
        message_id=message_id,
        author_id=author,
        content=content if content is not None else f"!!! {text}",
        guild_id=guild,
        channel_id=channel,
        author_is_bot=author_is_bot,
        created_at=created_at,
    )


async def history_status(h: ManagerHarness, message_id: str) -> QueueItemStatus | None:
    entry = await h.history.get(message_id)
    return entry.status if entry is not None else None


def state_transitions(h: ManagerHarness) -> list[tuple[str, str]]:
    return [
        (event.previous.value, event.current.value)
        for event in h.collector.of(StateChanged)
    ]


async def test_start_sets_idle_and_channel_is_not_occupied_before_command(
    make_manager: Callable[..., Any],
) -> None:
    h = await make_manager()
    assert h.manager.state is State.IDLE
    assert state_transitions(h) == [("STARTING", "IDLE")]

    await join(h)

    assert h.manager.state is State.WAITING_FOR_COMMAND
    assert h.manager.target_guild_id == GUILD
    assert h.manager.target_channel_id == CHANNEL
    assert state_transitions(h) == [
        ("STARTING", "IDLE"),
        ("IDLE", "TARGET_DETECTED"),
        ("TARGET_DETECTED", "WAITING_FOR_COMMAND"),
    ]
    assert [
        (e.user_id, e.guild_id, e.channel_id) for e in h.collector.of(TargetDetected)
    ] == [(TARGET, GUILD, CHANNEL)]

    # Non-target voice updates and idle waiting never trigger a connection.
    await h.adapter.emit_voice_state("999", GUILD, "other-channel")
    await settle(0.05)
    assert h.manager.state is State.WAITING_FOR_COMMAND
    assert h.adapter.join_attempts == 0
    assert h.adapter.join_calls == []

    # Noise messages do not occupy the channel and leave no history.
    await say(h, "m-other", "привет", author="999")
    await say(h, "m-bot", "привет", author_is_bot=True)
    await h.adapter.emit_message(
        message_id="m-plain", author_id=TARGET, content="без префикса", channel_id=CHANNEL
    )
    await settle(0.02)
    assert await h.history.count() == 0
    assert h.adapter.join_attempts == 0
    assert h.manager.state is State.WAITING_FOR_COMMAND


async def test_command_connects_plays_and_completes(make_manager: Callable[..., Any]) -> None:
    created_at = datetime(2026, 5, 1, 9, 0, 0, tzinfo=timezone.utc)
    h = await make_manager(clock=lambda: created_at)
    await join(h)

    await say(h, "m1", content="!!!  Привет   мир", created_at=created_at)

    await wait_until(lambda: h.manager.state is State.ACTIVE, message="ACTIVE")
    assert h.adapter.join_calls == [(GUILD, CHANNEL)]
    assert h.adapter.join_attempts == 1
    await wait_until(
        lambda: history_status(h, "m1"), message="history row"
    )
    await wait_until(
        lambda: _status_is(h, "m1", QueueItemStatus.COMPLETED), message="COMPLETED"
    )

    entry = await h.history.get("m1")
    assert entry is not None
    assert entry.text == "Привет мир"
    assert entry.status is QueueItemStatus.COMPLETED
    assert entry.received_at == created_at
    assert h.engine.texts == ["Привет мир"]
    assert len(h.adapter.played) == 1
    assert h.manager.state is State.ACTIVE
    assert list(h.temp_dir.iterdir()) == []

    assert state_transitions(h) == [
        ("STARTING", "IDLE"),
        ("IDLE", "TARGET_DETECTED"),
        ("TARGET_DETECTED", "WAITING_FOR_COMMAND"),
        ("WAITING_FOR_COMMAND", "CONNECTING"),
        ("CONNECTING", "ACTIVE"),
    ]
    names = h.collector.names()
    assert names.index("VoiceSessionStarted") < names.index("TTSGenerationStarted")
    assert names.index("TTSGenerationStarted") < names.index("TTSGenerationCompleted")
    assert names.index("TTSGenerationCompleted") < names.index("QueueItemCompleted")
    started = h.collector.of(VoiceSessionStarted)[0]
    assert (started.session_id, started.guild_id, started.channel_id) == (1, GUILD, CHANNEL)
    assert h.manager.active_session_id == 1
    assert h.collector.of(ErrorOccurred) == []


async def _status_is(h: ManagerHarness, message_id: str, status: QueueItemStatus) -> bool:
    return await history_status(h, message_id) is status


async def test_multiple_commands_are_processed_fifo(
    make_manager: Callable[..., Any],
) -> None:
    h = await make_manager()
    h.engine.hold_next_synthesis()
    await join(h)

    await say(h, "m1", "один")
    await wait_until(lambda: h.manager.state is State.ACTIVE)
    await h.engine.wait_synthesis_started()
    await say(h, "m2", "два")
    await say(h, "m3", "три")

    session = h.manager._session
    assert session is not None
    assert session.queue.pending_message_ids() == ["m2", "m3"]
    assert await history_status(h, "m1") is QueueItemStatus.PROCESSING
    assert await history_status(h, "m2") is QueueItemStatus.PENDING
    assert await history_status(h, "m3") is QueueItemStatus.PENDING
    assert h.manager.state is State.ACTIVE

    h.engine.release_synthesis()
    await wait_until(lambda: _status_is(h, "m3", QueueItemStatus.COMPLETED), timeout=3.0)

    assert h.engine.texts == ["один", "два", "три"]
    assert [e.message_id for e in h.collector.of(QueueItemCompleted)] == ["m1", "m2", "m3"]
    assert [e.text for e in [await h.history.get(mid) for mid in ("m1", "m2", "m3")]] == [
        "один",
        "два",
        "три",
    ]


async def test_queue_full_rejects_new_command_and_drops_its_history(
    make_manager: Callable[..., Any],
) -> None:
    h = await make_manager(queue_max_size=2)
    h.engine.hold_next_synthesis()
    await join(h)
    await say(h, "m1", "один")
    await wait_until(lambda: h.manager.state is State.ACTIVE)
    await h.engine.wait_synthesis_started()
    await say(h, "m2", "два")
    await say(h, "m3", "три")

    await say(h, "m4", "четыре")  # rejected: queue is full

    assert await h.history.get("m4") is None
    rejected = h.collector.of(CommandRejected)
    assert [(e.message_id, e.reason) for e in rejected] == [("m4", "queue_full")]
    assert h.manager.state is State.ACTIVE

    h.engine.release_synthesis()
    await wait_until(lambda: _status_is(h, "m3", QueueItemStatus.COMPLETED), timeout=3.0)
    assert h.engine.texts == ["один", "два", "три"]
    assert await h.history.get("m4") is None


async def test_command_is_rejected_outside_voice_or_in_wrong_channel(
    make_manager: Callable[..., Any],
) -> None:
    h = await make_manager()

    await say(h, "m-idle", "привет")  # target is not in a voice channel
    assert await h.history.get("m-idle") is None
    rejected = h.collector.of(CommandRejected)
    assert [(e.message_id, e.reason) for e in rejected] == [("m-idle", "target_not_in_voice")]

    await join(h)
    await say(h, "m-chan", "привет", channel="other-channel")
    await say(h, "m-guild", "привет", guild="other-guild")
    await say(h, "m-user", "привет", author="999")
    assert await h.history.count() == 0
    rejected = h.collector.of(CommandRejected)
    assert [(e.message_id, e.reason) for e in rejected] == [
        ("m-idle", "target_not_in_voice"),
        ("m-chan", "wrong_channel"),
        ("m-guild", "wrong_channel"),
    ]
    await settle(0.02)
    assert h.manager.state is State.WAITING_FOR_COMMAND
    assert h.adapter.join_attempts == 0

    await say(h, "m-ok", "можно")
    await wait_until(lambda: _status_is(h, "m-ok", QueueItemStatus.COMPLETED))
    assert h.adapter.join_calls == [(GUILD, CHANNEL)]
    assert await h.history.count() == 1


async def test_duplicate_message_id_is_processed_once(make_manager: Callable[..., Any]) -> None:
    h = await make_manager()
    await join(h)

    await say(h, "m1", "один")
    await wait_until(lambda: _status_is(h, "m1", QueueItemStatus.COMPLETED))
    await say(h, "m1", "один")  # redelivery of the same message
    await say(h, "m2", "один")  # different message id, same text

    await wait_until(lambda: _status_is(h, "m2", QueueItemStatus.COMPLETED))
    assert h.engine.texts == ["один", "один"]
    assert await h.history.count() == 2
    rejected = h.collector.of(CommandRejected)
    assert [(e.message_id, e.reason) for e in rejected] == [("m1", "duplicate")]


async def test_target_leaving_during_playback_disconnects_and_cancels_queue(
    make_manager: Callable[..., Any],
) -> None:
    h = await make_manager()
    gate = asyncio.Event()
    h.adapter.arm_playback(gate=gate)
    await join(h)
    await say(h, "m1", "раз")
    await wait_until(lambda: h.adapter.play_started.is_set(), message="playback started")
    await say(h, "m2", "два")
    await say(h, "m3", "три")

    await join(h, channel=None)

    await wait_until(lambda: h.manager.state is State.IDLE, message="IDLE")
    assert h.adapter.leave_calls == 1
    assert h.adapter.stop_calls == 1
    assert h.adapter.is_voice_connected is False
    assert h.manager.active_session_id is None
    assert h.manager.target_channel_id is None
    assert [await history_status(h, mid) for mid in ("m1", "m2", "m3")] == [
        QueueItemStatus.CANCELLED,
        QueueItemStatus.CANCELLED,
        QueueItemStatus.CANCELLED,
    ]
    cancelled = h.collector.of(QueueItemCancelled)
    assert sorted(e.message_id for e in cancelled) == ["m1", "m2", "m3"]
    assert {e.reason for e in cancelled} == {"target_left_voice"}
    assert h.collector.of(QueueItemCompleted) == []
    assert h.engine.texts == ["раз"]

    ended = h.collector.of(VoiceSessionEnded)
    assert [(e.session_id, e.reason) for e in ended] == [(1, "target_left_voice")]
    assert ended[0].duration_ms >= 0
    left = h.collector.of(TargetLeft)
    assert [(e.guild_id, e.channel_id) for e in left] == [(GUILD, CHANNEL)]
    assert state_transitions(h)[-2:] == [
        ("ACTIVE", "DISCONNECTING"),
        ("DISCONNECTING", "IDLE"),
    ]
    assert list(h.temp_dir.iterdir()) == []


async def test_target_switching_channel_while_active_resets_without_autoconnect(
    make_manager: Callable[..., Any],
) -> None:
    h = await make_manager()
    await join(h)
    await say(h, "m1", "раз")
    await wait_until(lambda: _status_is(h, "m1", QueueItemStatus.COMPLETED))

    await join(h, channel=CHANNEL_2)

    await wait_until(lambda: h.manager.state is State.WAITING_FOR_COMMAND)
    assert h.manager.target_channel_id == CHANNEL_2
    assert h.adapter.leave_calls == 1
    assert h.manager.active_session_id is None
    ended = h.collector.of(VoiceSessionEnded)
    assert [(e.reason, e.session_id) for e in ended] == [("target_changed_channel", 1)]
    assert [(e.guild_id, e.channel_id) for e in h.collector.of(TargetDetected)] == [
        (GUILD, CHANNEL),
        (GUILD, CHANNEL_2),
    ]
    assert state_transitions(h)[-3:] == [
        ("ACTIVE", "DISCONNECTING"),
        ("DISCONNECTING", "TARGET_DETECTED"),
        ("TARGET_DETECTED", "WAITING_FOR_COMMAND"),
    ]
    await settle(0.05)
    assert h.adapter.join_calls == [(GUILD, CHANNEL)]  # no automatic reconnect to c2

    await say(h, "m2", "два", channel=CHANNEL_2)
    await wait_until(lambda: _status_is(h, "m2", QueueItemStatus.COMPLETED), timeout=3.0)
    assert h.adapter.join_calls == [(GUILD, CHANNEL), (GUILD, CHANNEL_2)]
    assert h.engine.texts == ["раз", "два"]


async def test_target_switching_channel_while_waiting_updates_target(
    make_manager: Callable[..., Any],
) -> None:
    h = await make_manager()
    await join(h)
    await wait_until(lambda: h.manager.state is State.WAITING_FOR_COMMAND)

    await join(h, channel=CHANNEL_2)

    assert h.manager.state is State.WAITING_FOR_COMMAND
    assert h.manager.target_channel_id == CHANNEL_2
    assert h.adapter.leave_calls == 0
    assert h.adapter.join_attempts == 0
    assert state_transitions(h)[-2:] == [
        ("WAITING_FOR_COMMAND", "TARGET_DETECTED"),
        ("TARGET_DETECTED", "WAITING_FOR_COMMAND"),
    ]

    await say(h, "m-old", "старый", channel=CHANNEL)
    await say(h, "m-new", "новый", channel=CHANNEL_2)
    await wait_until(lambda: _status_is(h, "m-new", QueueItemStatus.COMPLETED))
    assert await h.history.get("m-old") is None
    assert h.collector.of(CommandRejected)[-1].reason == "wrong_channel"
    assert h.adapter.join_calls == [(GUILD, CHANNEL_2)]


async def test_target_leaving_while_waiting_returns_to_idle(
    make_manager: Callable[..., Any],
) -> None:
    h = await make_manager()
    await join(h)
    await wait_until(lambda: h.manager.state is State.WAITING_FOR_COMMAND)

    await join(h, channel=None)

    assert h.manager.state is State.IDLE
    assert h.manager.target_channel_id is None
    assert h.adapter.leave_calls == 0
    assert state_transitions(h)[-1] == ("WAITING_FOR_COMMAND", "IDLE")
    await say(h, "m1", "привет")
    assert h.collector.of(CommandRejected)[-1].reason == "target_not_in_voice"
    assert await h.history.count() == 0


async def test_join_retries_with_backoff_then_succeeds(
    make_manager: Callable[..., Any],
) -> None:
    h = await make_manager(connect_max_retries=3, reconnect_backoff_ms=10)
    h.adapter.join_failures_remaining = 1
    await join(h)

    await say(h, "m1", "привет")

    await wait_until(lambda: _status_is(h, "m1", QueueItemStatus.COMPLETED), timeout=3.0)
    assert h.adapter.join_attempts == 2
    assert h.adapter.join_calls == [(GUILD, CHANNEL)]
    scheduled = h.collector.of(ReconnectScheduled)
    assert [(e.session_id, e.attempt, e.delay_ms, e.reason) for e in scheduled] == [
        (1, 1, 10, "ConnectionError")
    ]
    assert len(h.collector.of(VoiceSessionStarted)) == 1
    assert state_transitions(h)[-2:] == [
        ("WAITING_FOR_COMMAND", "CONNECTING"),
        ("CONNECTING", "ACTIVE"),
    ]


async def test_join_failure_exhausts_retries_enters_error_and_recovers_after_cooldown(
    make_manager: Callable[..., Any],
) -> None:
    h = await make_manager(connect_max_retries=2, reconnect_backoff_ms=10, error_cooldown_ms=200)
    h.adapter.join_failures_remaining = 99
    await join(h)

    await say(h, "m1", "первый")
    await wait_until(lambda: h.manager.state is State.ERROR, message="ERROR")
    assert h.adapter.join_attempts == 2
    assert h.adapter.join_calls == []
    assert h.adapter.leave_calls == 0
    assert h.manager.active_session_id is None
    assert await history_status(h, "m1") is QueueItemStatus.CANCELLED
    cancelled = h.collector.of(QueueItemCancelled)
    assert [(e.message_id, e.reason) for e in cancelled] == [("m1", "connect_failed")]
    scheduled = h.collector.of(ReconnectScheduled)
    assert [(e.attempt, e.delay_ms, e.reason) for e in scheduled] == [(1, 10, "ConnectionError")]
    errors = h.collector.of(ErrorOccurred)
    assert [(e.component, e.error_type, e.message) for e in errors] == [
        ("session_manager", "ConnectionError", "connect_failed")
    ]
    assert h.collector.of(VoiceSessionStarted) == []
    assert h.collector.of(VoiceSessionEnded) == []
    assert state_transitions(h)[-3:] == [
        ("WAITING_FOR_COMMAND", "CONNECTING"),
        ("CONNECTING", "DISCONNECTING"),
        ("DISCONNECTING", "ERROR"),
    ]
    assert list(h.temp_dir.iterdir()) == []

    # No reconnect loop while in ERROR.
    await settle(0.02)
    assert h.adapter.join_attempts == 2

    # New commands are rejected during the cooldown window.
    await say(h, "m2", "второй")
    assert await h.history.get("m2") is None
    assert h.collector.of(CommandRejected)[-1].reason == "error_cooldown"

    # Cooldown expires -> back to WAITING_FOR_COMMAND because the target is still in voice.
    await wait_until(lambda: h.manager.state is State.WAITING_FOR_COMMAND, timeout=2.0)
    assert state_transitions(h)[-1] == ("ERROR", "WAITING_FOR_COMMAND")

    h.adapter.join_failures_remaining = 0
    await say(h, "m3", "третий")
    await wait_until(lambda: _status_is(h, "m3", QueueItemStatus.COMPLETED), timeout=3.0)
    assert h.manager.state is State.ACTIVE
    assert h.engine.texts == ["третий"]
    assert h.adapter.join_calls == [(GUILD, CHANNEL)]


async def test_error_cooldown_returns_to_idle_when_target_left(
    make_manager: Callable[..., Any],
) -> None:
    h = await make_manager(connect_max_retries=1, error_cooldown_ms=150)
    h.adapter.join_failures_remaining = 99
    await join(h)
    await say(h, "m1", "привет")
    await wait_until(lambda: h.manager.state is State.ERROR)
    assert h.adapter.join_attempts == 1
    assert h.collector.of(ReconnectScheduled) == []

    await join(h, channel=None)
    assert h.manager.target_channel_id is None
    await wait_until(lambda: h.manager.state is State.IDLE, timeout=2.0)
    assert state_transitions(h)[-3:] == [
        ("CONNECTING", "DISCONNECTING"),
        ("DISCONNECTING", "ERROR"),
        ("ERROR", "IDLE"),
    ]
    assert [(e.reason) for e in h.collector.of(StateChanged)][-1] == "error_cooldown_elapsed"

    # The service is usable again after the cooldown.
    h.adapter.join_failures_remaining = 0
    await join(h)
    await say(h, "m2", "снова")
    await wait_until(lambda: _status_is(h, "m2", QueueItemStatus.COMPLETED), timeout=3.0)


async def test_voice_connection_lost_enters_error_and_recovers_after_cooldown(
    make_manager: Callable[..., Any],
) -> None:
    h = await make_manager(error_cooldown_ms=40)
    await join(h)
    await say(h, "m1", "раз")
    await wait_until(lambda: _status_is(h, "m1", QueueItemStatus.COMPLETED))

    await h.adapter.emit_voice_disconnected()

    await wait_until(lambda: h.manager.state is State.ERROR)
    assert h.adapter.leave_calls == 1
    assert h.adapter.is_voice_connected is False
    assert [(e.reason, e.session_id) for e in h.collector.of(VoiceSessionEnded)] == [
        ("voice_connection_lost", 1)
    ]
    errors = h.collector.of(ErrorOccurred)
    assert [(e.component, e.error_type, e.message) for e in errors] == [
        ("session_manager", "VoiceConnectionLost", "voice_connection_lost")
    ]
    await wait_until(lambda: h.manager.state is State.WAITING_FOR_COMMAND, timeout=2.0)
    assert state_transitions(h)[-3:] == [
        ("ACTIVE", "DISCONNECTING"),
        ("DISCONNECTING", "ERROR"),
        ("ERROR", "WAITING_FOR_COMMAND"),
    ]
    await settle(0.05)
    assert h.adapter.join_calls == [(GUILD, CHANNEL)]  # no automatic re-join

    # voice disconnect events outside ACTIVE are ignored
    await h.adapter.emit_voice_disconnected()
    await settle(0.02)
    assert h.manager.state is State.WAITING_FOR_COMMAND

    await say(h, "m2", "два")
    await wait_until(lambda: _status_is(h, "m2", QueueItemStatus.COMPLETED), timeout=3.0)
    assert h.adapter.join_calls == [(GUILD, CHANNEL), (GUILD, CHANNEL)]
    assert len(h.adapter.played) == 2


async def test_message_deleted_cancels_only_items_that_have_not_started_playing(
    make_manager: Callable[..., Any],
) -> None:
    h = await make_manager()
    gate = asyncio.Event()
    h.adapter.arm_playback(gate=gate)
    await join(h)
    await say(h, "m1", "раз")
    await wait_until(lambda: h.adapter.play_started.is_set(), message="playback started")
    await say(h, "m2", "два")
    await say(h, "m3", "три")
    await say(h, "m4", "четыре")

    await h.adapter.emit_message_deleted("m3", channel_id="other-channel")
    assert await history_status(h, "m3") is QueueItemStatus.PENDING

    await h.adapter.emit_message_deleted("m2", channel_id=CHANNEL)
    assert await history_status(h, "m2") is QueueItemStatus.CANCELLED
    assert [(e.message_id, e.reason) for e in h.collector.of(QueueItemCancelled)] == [
        ("m2", "message_deleted")
    ]

    await h.adapter.emit_message_deleted("m1", channel_id=CHANNEL)
    assert [(e.message_id, e.reason) for e in h.collector.of(QueueItemCancelIgnored)] == [
        ("m1", "already_playing")
    ]
    assert await history_status(h, "m1") is QueueItemStatus.PLAYING

    await h.adapter.emit_message_deleted("missing", channel_id=CHANNEL)
    await settle(0.02)
    assert len(h.collector.of(QueueItemCancelled)) == 1
    assert len(h.collector.of(QueueItemCancelIgnored)) == 1

    gate.set()
    await wait_until(lambda: _status_is(h, "m4", QueueItemStatus.COMPLETED), timeout=3.0)
    assert h.engine.texts == ["раз", "три", "четыре"]
    assert [await history_status(h, mid) for mid in ("m1", "m2", "m3", "m4")] == [
        QueueItemStatus.COMPLETED,
        QueueItemStatus.CANCELLED,
        QueueItemStatus.COMPLETED,
        QueueItemStatus.COMPLETED,
    ]
    assert len(h.adapter.played) == 3


async def test_target_leaving_during_initial_delay_cancels_pending_connect(
    make_manager: Callable[..., Any],
) -> None:
    h = await make_manager(initial_delay_ms=100)
    await join(h)
    await say(h, "m1", "привет")
    assert h.manager.state is State.CONNECTING
    assert h.adapter.join_attempts == 0

    await join(h, channel=None)

    await wait_until(lambda: h.manager.state is State.IDLE)
    assert await history_status(h, "m1") is QueueItemStatus.CANCELLED
    cancelled = h.collector.of(QueueItemCancelled)
    assert [(e.message_id, e.reason) for e in cancelled] == [("m1", "target_left_voice")]
    assert h.collector.of(VoiceSessionEnded) == []
    assert state_transitions(h)[-3:] == [
        ("WAITING_FOR_COMMAND", "CONNECTING"),
        ("CONNECTING", "DISCONNECTING"),
        ("DISCONNECTING", "IDLE"),
    ]
    await settle(0.15)
    assert h.adapter.join_attempts == 0
    assert h.adapter.join_calls == []
    assert h.manager.active_session_id is None


async def test_target_switching_channel_during_initial_delay_cancels_old_connect(
    make_manager: Callable[..., Any],
) -> None:
    h = await make_manager(initial_delay_ms=100)
    await join(h)
    await say(h, "m1", "первый", channel=CHANNEL)
    assert h.manager.state is State.CONNECTING

    await join(h, channel=CHANNEL_2)

    await wait_until(lambda: h.manager.state is State.WAITING_FOR_COMMAND)
    assert h.manager.target_channel_id == CHANNEL_2
    assert await history_status(h, "m1") is QueueItemStatus.CANCELLED
    assert state_transitions(h)[-3:] == [
        ("CONNECTING", "DISCONNECTING"),
        ("DISCONNECTING", "TARGET_DETECTED"),
        ("TARGET_DETECTED", "WAITING_FOR_COMMAND"),
    ]
    await settle(0.15)
    assert h.adapter.join_attempts == 0

    await say(h, "m2", "второй", channel=CHANNEL_2)
    await wait_until(lambda: _status_is(h, "m2", QueueItemStatus.COMPLETED), timeout=3.0)
    assert h.adapter.join_calls == [(GUILD, CHANNEL_2)]
    assert h.engine.texts == ["второй"]


async def test_initial_delay_is_applied_before_join(make_manager: Callable[..., Any]) -> None:
    h = await make_manager(initial_delay_ms=120)
    await join(h)

    await say(h, "m1", "привет")
    assert h.manager.state is State.CONNECTING
    await settle(0.03)
    assert h.adapter.join_calls == []
    assert h.manager.state is State.CONNECTING

    await wait_until(lambda: h.manager.state is State.ACTIVE, timeout=2.0)
    assert h.adapter.join_calls == [(GUILD, CHANNEL)]


async def test_stop_while_active_tears_down_and_is_idempotent(
    make_manager: Callable[..., Any],
) -> None:
    h = await make_manager()
    await join(h)
    await say(h, "m1", "раз")
    await wait_until(lambda: _status_is(h, "m1", QueueItemStatus.COMPLETED))
    assert h.manager.state is State.ACTIVE

    await h.manager.stop()

    assert h.manager.state is State.STOPPING
    assert h.manager.active_session_id is None
    assert h.manager.target_channel_id is None
    assert h.adapter.leave_calls == 1
    assert h.adapter.is_voice_connected is False
    ended = h.collector.of(VoiceSessionEnded)
    assert [(e.session_id, e.reason) for e in ended] == [(1, "shutdown")]
    assert state_transitions(h)[-2:] == [("ACTIVE", "DISCONNECTING"), ("DISCONNECTING", "STOPPING")]
    assert list(h.temp_dir.iterdir()) == []

    await h.manager.stop()  # idempotent
    assert h.adapter.leave_calls == 1
    assert len(h.collector.of(VoiceSessionEnded)) == 1

    # Events after shutdown are ignored; commands are rejected.
    await join(h)
    assert h.manager.state is State.STOPPING
    await say(h, "m2", "поздно")
    assert await h.history.get("m2") is None
    assert h.collector.of(CommandRejected)[-1].reason == "target_not_in_voice"
    await h.adapter.emit_voice_disconnected()
    assert h.manager.state is State.STOPPING


async def test_stop_while_playing_cancels_queue_and_stops_playback(
    make_manager: Callable[..., Any],
) -> None:
    h = await make_manager()
    gate = asyncio.Event()
    h.adapter.arm_playback(gate=gate)
    await join(h)
    await say(h, "m1", "раз")
    await wait_until(lambda: h.adapter.play_started.is_set())
    await say(h, "m2", "два")

    await asyncio.wait_for(h.manager.stop(), timeout=3.0)

    assert h.manager.state is State.STOPPING
    assert h.adapter.stop_calls == 1
    assert h.adapter.leave_calls == 1
    assert [await history_status(h, mid) for mid in ("m1", "m2")] == [
        QueueItemStatus.CANCELLED,
        QueueItemStatus.CANCELLED,
    ]
    cancelled = h.collector.of(QueueItemCancelled)
    assert sorted(e.message_id for e in cancelled) == ["m1", "m2"]
    assert {e.reason for e in cancelled} == {"shutdown"}
    assert h.collector.of(VoiceSessionEnded)[0].reason == "shutdown"
    assert list(h.temp_dir.iterdir()) == []


async def test_stop_while_connecting_cancels_connect_task(
    make_manager: Callable[..., Any],
) -> None:
    h = await make_manager(initial_delay_ms=100)
    await join(h)
    await say(h, "m1", "привет")
    assert h.manager.state is State.CONNECTING

    await h.manager.stop()

    assert h.manager.state is State.STOPPING
    assert await history_status(h, "m1") is QueueItemStatus.CANCELLED
    assert [(e.message_id, e.reason) for e in h.collector.of(QueueItemCancelled)] == [
        ("m1", "shutdown")
    ]
    assert h.collector.of(VoiceSessionEnded) == []
    await settle(0.15)
    assert h.adapter.join_attempts == 0
    assert h.adapter.leave_calls == 0


async def test_events_and_messages_before_start_are_ignored(
    make_manager: Callable[..., Any],
) -> None:
    h = await make_manager(auto_start=False)
    assert h.manager.state is State.STARTING
    await join(h)
    assert h.manager.state is State.STARTING
    assert h.manager.target_channel_id is None
    await say(h, "m1", "привет")
    assert await h.history.get("m1") is None
    assert h.collector.of(CommandRejected)[-1].reason == "target_not_in_voice"

    await h.manager.start()
    await h.manager.start()  # idempotent
    assert h.manager.state is State.IDLE
    assert state_transitions(h) == [("STARTING", "IDLE")]

    await join(h)
    assert h.manager.state is State.WAITING_FOR_COMMAND


async def test_messages_while_connecting_are_queued_without_second_connect_flow(
    make_manager: Callable[..., Any],
) -> None:
    h = await make_manager(connect_max_retries=3, reconnect_backoff_ms=30)
    h.adapter.join_failures_remaining = 2
    await join(h)

    await say(h, "m1", "один")
    assert h.manager.state is State.CONNECTING
    await say(h, "m2", "два")
    await say(h, "m3", "три")
    assert h.manager.state is State.CONNECTING

    await wait_until(lambda: h.manager.state is State.ACTIVE, timeout=3.0)
    await wait_until(lambda: _status_is(h, "m3", QueueItemStatus.COMPLETED), timeout=3.0)

    assert h.adapter.join_attempts == 3
    assert len(h.adapter.join_calls) == 1
    assert len(h.collector.of(VoiceSessionStarted)) == 1
    assert [t for t in state_transitions(h) if t == ("WAITING_FOR_COMMAND", "CONNECTING")] == [
        ("WAITING_FOR_COMMAND", "CONNECTING")
    ]
    assert h.engine.texts == ["один", "два", "три"]
    assert [e.message_id for e in h.collector.of(QueueItemCompleted)] == ["m1", "m2", "m3"]


async def test_same_channel_voice_update_during_active_is_noop(
    make_manager: Callable[..., Any],
) -> None:
    h = await make_manager()
    await join(h)
    await say(h, "m1", "раз")
    await wait_until(lambda: _status_is(h, "m1", QueueItemStatus.COMPLETED))

    await join(h)  # e.g. mute/deafen update: same guild and channel

    await settle(0.02)
    assert h.manager.state is State.ACTIVE
    assert h.adapter.leave_calls == 0
    assert len(h.collector.of(TargetDetected)) == 1
    assert h.manager.active_session_id == 1
    assert h.collector.of(TTSGenerationStarted) != []
    assert h.collector.of(TTSGenerationCompleted) != []
