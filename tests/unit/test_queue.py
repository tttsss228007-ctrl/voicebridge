from __future__ import annotations

import asyncio
import itertools
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from tests.conftest import EventCollector
from tests.fakes import FakeTTSEngine
from tests.helpers import settle, wait_until
from voicebridge.core.event_bus import EventBus
from voicebridge.core.events import (
    ErrorOccurred,
    QueueItemAdded,
    QueueItemCancelIgnored,
    QueueItemCancelled,
    QueueItemCompleted,
    QueueItemFailed,
    TTSGenerationCompleted,
    TTSGenerationFailed,
    TTSGenerationStarted,
)
from voicebridge.discord.interface import AudioPlaybackError
from voicebridge.discord.mock import MockDiscordAdapter
from voicebridge.queue.manager import PlaybackQueue
from voicebridge.queue.models import (
    CancelOutcome,
    QueueClosedError,
    QueueFullError,
    QueueItem,
    QueueItemStatus,
)
from voicebridge.utils.time import utc_now

_SESSION_IDS = itertools.count(1)


@dataclass
class Harness:
    queue: PlaybackQueue
    engine: FakeTTSEngine
    adapter: MockDiscordAdapter
    collector: EventCollector
    tmp_dir: Path
    statuses: list[tuple[str, QueueItemStatus]] = field(default_factory=list)

    async def enqueue(self, message_id: str, text: str = "текст") -> QueueItem:
        return await self.queue.enqueue(
            message_id=message_id,
            text=text,
            guild_id="guild-1",
            channel_id="channel-1",
            author_id="100",
            received_at=utc_now(),
        )

    def statuses_for(self, message_id: str) -> list[QueueItemStatus]:
        return [status for mid, status in self.statuses if mid == message_id]


def make_harness(
    tmp_path: Path,
    bus: EventBus,
    collector: EventCollector,
    *,
    max_size: int = 5,
    synthesis_timeout_s: float = 2.0,
    on_status_change: object = ...,
    player: object = None,
) -> Harness:
    session_id = next(_SESSION_IDS)
    tmp_dir = tmp_path / f"queue-tmp-{session_id}"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    engine = FakeTTSEngine()
    adapter = MockDiscordAdapter()
    statuses: list[tuple[str, QueueItemStatus]] = []

    async def default_status(item: QueueItem) -> None:
        statuses.append((item.message_id, item.status))

    queue = PlaybackQueue(
        session_id=session_id,
        engine=engine,
        player=adapter if player is None else player,  # type: ignore[arg-type]
        temp_dir=tmp_dir,
        max_size=max_size,
        bus=bus,
        on_status_change=(
            default_status if on_status_change is ... else on_status_change  # type: ignore[arg-type]
        ),
        synthesis_timeout_s=synthesis_timeout_s,
    )
    return Harness(queue=queue, engine=engine, adapter=adapter, collector=collector, tmp_dir=tmp_dir, statuses=statuses)


async def test_fifo_processing_completes_all_items_and_cleans_temp(
    tmp_path: Path, bus: EventBus, collector: EventCollector
) -> None:
    h = make_harness(tmp_path, bus, collector)
    h.queue.start()
    await h.enqueue("m1", "первый")
    await h.enqueue("m2", "второй")
    await h.enqueue("m3", "третий")

    await wait_until(lambda: len(collector.of(QueueItemCompleted)) == 3, message="3 completions")

    assert h.engine.texts == ["первый", "второй", "третий"]
    assert len(h.adapter.played) == 3
    assert h.queue.size == 0
    assert h.queue.current is None
    for message_id in ("m1", "m2", "m3"):
        assert h.statuses_for(message_id) == [
            QueueItemStatus.PROCESSING,
            QueueItemStatus.PLAYING,
            QueueItemStatus.COMPLETED,
        ]
    assert [e.message_id for e in collector.of(QueueItemCompleted)] == ["m1", "m2", "m3"]
    assert [e.message_id for e in collector.of(QueueItemAdded)] == ["m1", "m2", "m3"]
    assert collector.of(QueueItemAdded)[0].queue_size == 1
    assert len(collector.of(TTSGenerationStarted)) == 3
    assert len(collector.of(TTSGenerationCompleted)) == 3
    assert collector.of(QueueItemFailed) == []
    assert collector.of(ErrorOccurred) == []
    # Audio is synthesized inside the temp dir and removed right after playback.
    assert all(req.output_path.parent == h.tmp_dir for req in h.engine.requests)
    assert list(h.tmp_dir.iterdir()) == []


async def test_enqueue_before_start_is_processed_after_start(
    tmp_path: Path, bus: EventBus, collector: EventCollector
) -> None:
    h = make_harness(tmp_path, bus, collector)
    await h.enqueue("m1", "раз")
    await settle(0.03)
    assert h.engine.texts == []
    assert h.queue.pending_message_ids() == ["m1"]

    h.queue.start()
    h.queue.start()  # idempotent

    await wait_until(lambda: len(collector.of(QueueItemCompleted)) == 1)
    assert h.engine.texts == ["раз"]


async def test_queue_full_raises_and_keeps_existing_items(
    tmp_path: Path, bus: EventBus, collector: EventCollector
) -> None:
    h = make_harness(tmp_path, bus, collector, max_size=2)
    await h.enqueue("m1", "a")
    await h.enqueue("m2", "b")
    with pytest.raises(QueueFullError):
        await h.enqueue("m3", "c")
    assert h.queue.pending_message_ids() == ["m1", "m2"]
    assert h.queue.size == 2

    h.queue.start()
    await wait_until(lambda: len(collector.of(QueueItemCompleted)) == 2)
    assert h.engine.texts == ["a", "b"]


async def test_cancel_pending_item_removes_it_without_synthesis(
    tmp_path: Path, bus: EventBus, collector: EventCollector
) -> None:
    h = make_harness(tmp_path, bus, collector)
    h.engine.hold_next_synthesis()
    h.queue.start()
    await h.enqueue("m1", "раз")
    await h.engine.wait_synthesis_started()
    await h.enqueue("m2", "два")
    await h.enqueue("m3", "три")
    assert h.queue.pending_message_ids() == ["m2", "m3"]

    outcome = await h.queue.cancel("m2")

    assert outcome is CancelOutcome.CANCELLED
    assert h.queue.pending_message_ids() == ["m3"]
    assert h.statuses_for("m2") == [QueueItemStatus.CANCELLED]
    cancelled = collector.of(QueueItemCancelled)
    assert [(e.message_id, e.reason) for e in cancelled] == [("m2", "message_deleted")]

    h.engine.release_synthesis()
    await wait_until(lambda: len(collector.of(QueueItemCompleted)) == 2)
    assert h.engine.texts == ["раз", "три"]
    assert [e.message_id for e in collector.of(QueueItemCompleted)] == ["m1", "m3"]


async def test_cancel_processing_item_discards_audio_and_queue_continues(
    tmp_path: Path, bus: EventBus, collector: EventCollector
) -> None:
    h = make_harness(tmp_path, bus, collector)
    h.engine.hold_next_synthesis()
    h.queue.start()
    await h.enqueue("m1", "раз")
    await h.engine.wait_synthesis_started()

    outcome = await h.queue.cancel("m1", reason="message_deleted")

    assert outcome is CancelOutcome.CANCELLED
    h.engine.release_synthesis()
    await wait_until(lambda: h.queue.current is None, message="current cleared")
    await wait_until(lambda: list(h.tmp_dir.iterdir()) == [], message="temp file removed")

    assert h.statuses_for("m1") == [QueueItemStatus.PROCESSING, QueueItemStatus.CANCELLED]
    assert h.adapter.played == []
    assert collector.of(QueueItemCompleted) == []
    assert [e.message_id for e in collector.of(QueueItemCancelled)] == ["m1"]
    assert h.queue.size == 0

    await h.enqueue("m2", "два")
    await wait_until(lambda: len(collector.of(QueueItemCompleted)) == 1)
    assert h.engine.texts == ["раз", "два"]
    assert list(h.tmp_dir.iterdir()) == []


async def test_cancel_playing_item_is_ignored(
    tmp_path: Path, bus: EventBus, collector: EventCollector
) -> None:
    h = make_harness(tmp_path, bus, collector)
    gate = asyncio.Event()
    h.adapter.arm_playback(gate=gate)
    h.queue.start()
    await h.enqueue("m1", "раз")
    await wait_until(lambda: h.adapter.play_started.is_set(), message="playback started")

    outcome = await h.queue.cancel("m1")

    assert outcome is CancelOutcome.IGNORED_PLAYING
    ignored = collector.of(QueueItemCancelIgnored)
    assert [(e.message_id, e.reason) for e in ignored] == [("m1", "already_playing")]
    assert h.statuses_for("m1") == [QueueItemStatus.PROCESSING, QueueItemStatus.PLAYING]

    gate.set()
    await wait_until(lambda: len(collector.of(QueueItemCompleted)) == 1)
    assert h.statuses_for("m1")[-1] is QueueItemStatus.COMPLETED


async def test_cancel_unknown_message_returns_not_found(
    tmp_path: Path, bus: EventBus, collector: EventCollector
) -> None:
    h = make_harness(tmp_path, bus, collector)
    assert await h.queue.cancel("missing") is CancelOutcome.NOT_FOUND
    assert collector.of(QueueItemCancelled) == []
    assert collector.of(QueueItemCancelIgnored) == []


async def test_tts_failure_marks_item_failed_and_queue_continues(
    tmp_path: Path, bus: EventBus, collector: EventCollector
) -> None:
    h = make_harness(tmp_path, bus, collector)
    h.engine.fail_texts.add("плохо")
    h.queue.start()
    await h.enqueue("m1", "плохо")
    await h.enqueue("m2", "хорошо")

    await wait_until(lambda: len(collector.of(QueueItemCompleted)) == 1)

    assert h.engine.texts == ["плохо", "хорошо"]
    assert h.statuses_for("m1") == [QueueItemStatus.PROCESSING, QueueItemStatus.FAILED]
    assert h.statuses_for("m2") == [
        QueueItemStatus.PROCESSING,
        QueueItemStatus.PLAYING,
        QueueItemStatus.COMPLETED,
    ]
    failed = collector.of(QueueItemFailed)
    assert [(e.message_id, e.error_type) for e in failed] == [("m1", "SYNTHESIS_FAILED")]
    tts_failed = collector.of(TTSGenerationFailed)
    assert [(e.job_id, e.error_type) for e in tts_failed] == [
        (f"{h.queue.session_id}-1", "SYNTHESIS_FAILED")
    ]
    assert len(collector.of(ErrorOccurred)) == 1
    assert len(h.adapter.played) == 1
    assert list(h.tmp_dir.iterdir()) == []


async def test_synthesis_timeout_fails_only_that_item(
    tmp_path: Path, bus: EventBus, collector: EventCollector
) -> None:
    h = make_harness(tmp_path, bus, collector, synthesis_timeout_s=0.05)
    h.engine.hold_next_synthesis()
    h.queue.start()
    await h.enqueue("m1", "медленно")
    await h.enqueue("m2", "быстро")

    await wait_until(lambda: len(collector.of(QueueItemCompleted)) == 1, timeout=3.0)

    assert h.statuses_for("m1") == [QueueItemStatus.PROCESSING, QueueItemStatus.FAILED]
    failed = collector.of(QueueItemFailed)
    assert [(e.message_id, e.error_type) for e in failed] == [("m1", "TIMEOUT")]
    assert collector.of(TTSGenerationFailed)[0].error_type == "TIMEOUT"
    assert h.statuses_for("m2")[-1] is QueueItemStatus.COMPLETED
    assert list(h.tmp_dir.iterdir()) == []


class FailFirstPlayer:
    """Delegates to MockDiscordAdapter but raises on the first play_audio call."""

    def __init__(self, adapter: MockDiscordAdapter) -> None:
        self.adapter = adapter
        self.play_calls = 0

    async def play_audio(self, path: Path) -> None:
        self.play_calls += 1
        if self.play_calls == 1:
            raise AudioPlaybackError("boom")
        await self.adapter.play_audio(path)

    async def stop_playback(self) -> None:
        await self.adapter.stop_playback()


async def test_playback_failure_marks_item_failed_and_queue_continues(
    tmp_path: Path, bus: EventBus, collector: EventCollector
) -> None:
    h = make_harness(tmp_path, bus, collector)
    player = FailFirstPlayer(h.adapter)
    h.queue._player = player  # inject failing player
    h.queue.start()
    await h.enqueue("m1", "раз")
    await h.enqueue("m2", "два")

    await wait_until(lambda: len(collector.of(QueueItemCompleted)) == 1)

    assert h.statuses_for("m1") == [
        QueueItemStatus.PROCESSING,
        QueueItemStatus.PLAYING,
        QueueItemStatus.FAILED,
    ]
    assert h.statuses_for("m2")[-1] is QueueItemStatus.COMPLETED
    failed = collector.of(QueueItemFailed)
    assert [(e.message_id, e.error_type) for e in failed] == [("m1", "AudioPlaybackError")]
    assert collector.of(TTSGenerationFailed) == []
    assert len(h.adapter.played) == 1
    assert player.play_calls == 2
    assert list(h.tmp_dir.iterdir()) == []


async def test_shutdown_cancels_pending_and_current_and_stops_playback(
    tmp_path: Path, bus: EventBus, collector: EventCollector
) -> None:
    h = make_harness(tmp_path, bus, collector)
    gate = asyncio.Event()
    h.adapter.arm_playback(gate=gate)
    h.queue.start()
    await h.enqueue("m1", "раз")
    await h.enqueue("m2", "два")
    await h.enqueue("m3", "три")
    await wait_until(lambda: h.adapter.play_started.is_set(), message="playback started")

    await h.queue.shutdown(reason="test_shutdown")

    assert h.queue.is_closed
    assert h.adapter.stop_calls == 1
    assert h.statuses_for("m1") == [
        QueueItemStatus.PROCESSING,
        QueueItemStatus.PLAYING,
        QueueItemStatus.CANCELLED,
    ]
    assert h.statuses_for("m2") == [QueueItemStatus.CANCELLED]
    assert h.statuses_for("m3") == [QueueItemStatus.CANCELLED]
    cancelled = collector.of(QueueItemCancelled)
    assert [(e.message_id, e.reason) for e in cancelled] == [
        ("m2", "test_shutdown"),
        ("m3", "test_shutdown"),
        ("m1", "test_shutdown"),
    ]
    assert collector.of(QueueItemCompleted) == []
    assert h.queue.current is None
    assert h.queue.size == 0
    assert list(h.tmp_dir.iterdir()) == []

    with pytest.raises(QueueClosedError):
        await h.enqueue("m4", "четыре")

    # Idempotent second call publishes nothing new.
    await h.queue.shutdown(reason="again")
    assert len(collector.of(QueueItemCancelled)) == 3
    assert h.adapter.stop_calls == 1


async def test_shutdown_during_synthesis_waits_for_worker_and_cleans_file(
    tmp_path: Path, bus: EventBus, collector: EventCollector
) -> None:
    h = make_harness(tmp_path, bus, collector)
    h.engine.hold_next_synthesis()
    h.queue.start()
    await h.enqueue("m1", "раз")
    await h.engine.wait_synthesis_started()

    shutdown_task = asyncio.create_task(h.queue.shutdown(reason="stop"))
    await settle(0.02)
    assert not shutdown_task.done()

    h.engine.release_synthesis()
    await asyncio.wait_for(shutdown_task, timeout=2.0)

    assert h.statuses_for("m1") == [QueueItemStatus.PROCESSING, QueueItemStatus.CANCELLED]
    assert h.adapter.played == []
    assert h.adapter.stop_calls == 0
    assert collector.of(QueueItemCompleted) == []
    assert list(h.tmp_dir.iterdir()) == []


async def test_shutdown_before_start_closes_queue(
    tmp_path: Path, bus: EventBus, collector: EventCollector
) -> None:
    h = make_harness(tmp_path, bus, collector)
    await h.enqueue("m1", "раз")
    await h.queue.shutdown()
    h.queue.start()  # must not spawn a worker on a closed queue
    assert h.statuses_for("m1") == [QueueItemStatus.CANCELLED]
    await settle(0.02)
    assert h.engine.texts == []


async def test_status_callback_failure_does_not_break_queue(
    tmp_path: Path, bus: EventBus, collector: EventCollector
) -> None:
    seen: list[QueueItemStatus] = []

    async def failing_callback(item: QueueItem) -> None:
        seen.append(item.status)
        raise RuntimeError("storage down")

    h = make_harness(tmp_path, bus, collector, on_status_change=failing_callback)
    h.queue.start()
    await h.enqueue("m1", "раз")

    await wait_until(lambda: len(collector.of(QueueItemCompleted)) == 1)
    assert seen == [
        QueueItemStatus.PROCESSING,
        QueueItemStatus.PLAYING,
        QueueItemStatus.COMPLETED,
    ]


def test_constructor_validates_max_size(tmp_path: Path, bus: EventBus) -> None:
    with pytest.raises(ValueError):
        PlaybackQueue(
            session_id=1,
            engine=FakeTTSEngine(),
            player=MockDiscordAdapter(),
            temp_dir=tmp_path,
            max_size=0,
            bus=bus,
        )
