from __future__ import annotations

import asyncio
import itertools
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable, Collection
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Protocol, runtime_checkable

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
from voicebridge.queue.models import (
    CancelOutcome,
    QueueClosedError,
    QueueFullError,
    QueueItem,
    QueueItemStatus,
)
from voicebridge.tts.interface import SynthesisRequest, TTSEngine, TTSError, TTSErrorCode
from voicebridge.utils.tempfiles import safe_unlink

log = logging.getLogger(__name__)


@runtime_checkable
class AudioPlayer(Protocol):
    async def play_audio(self, path: Path) -> None: ...

    async def stop_playback(self) -> None: ...


StatusCallback = Callable[[QueueItem], Awaitable[None]]


class PlaybackQueue:
    """Sequential per-session playback queue with one worker.

    - Items hold text/metadata only; audio is synthesized when an item reaches
      the head of the queue and is deleted right after playback.
    - Cancellation is allowed only before playback starts (PENDING/PROCESSING).
    - A failing item never stops the worker.
    - All item status changes (mutation + persistence callback) are serialized
      by ``_status_lock``; ``_cond`` guards only the pending deque/worker wakeup.
    """

    def __init__(
        self,
        *,
        session_id: int,
        engine: TTSEngine,
        player: AudioPlayer,
        temp_dir: Path,
        max_size: int,
        bus: EventBus,
        on_status_change: StatusCallback | None = None,
        synthesis_timeout_s: float = 60.0,
        shutdown_timeout_s: float = 5.0,
        tts_voice: str | None = None,
        tts_speed: float | None = None,
    ) -> None:
        if max_size < 1:
            raise ValueError("max_size must be >= 1")
        self.session_id = session_id
        self._engine = engine
        self._player = player
        self._temp_dir = Path(temp_dir)
        self._max_size = max_size
        self._bus = bus
        self._on_status_change = on_status_change
        self._synthesis_timeout_s = synthesis_timeout_s
        self._shutdown_timeout_s = shutdown_timeout_s
        self._tts_voice = tts_voice
        self._tts_speed = tts_speed

        self._pending: deque[QueueItem] = deque()
        self._current: QueueItem | None = None
        self._cond = asyncio.Condition()
        self._status_lock = asyncio.Lock()
        self._closing = False
        self._worker: asyncio.Task[None] | None = None
        self._seq = itertools.count(1)
        self._temp_files: set[Path] = set()

    # ---- introspection -------------------------------------------------
    @property
    def size(self) -> int:
        """Number of items waiting in the queue (excluding the current one)."""
        return len(self._pending)

    @property
    def current(self) -> QueueItem | None:
        return self._current

    @property
    def is_closed(self) -> bool:
        return self._closing

    def pending_message_ids(self) -> list[str]:
        return [item.message_id for item in self._pending]

    @property
    def tts_voice(self) -> str | None:
        return self._tts_voice

    @property
    def tts_speed(self) -> float | None:
        return self._tts_speed

    # ---- public API ----------------------------------------------------
    def start(self) -> None:
        """Start the worker. Idempotent; must be called on a running event loop."""
        if self._worker is not None or self._closing:
            return
        self._worker = asyncio.create_task(self._run(), name=f"voicebridge-queue-{self.session_id}")

    async def enqueue(
        self,
        *,
        message_id: str,
        text: str,
        guild_id: str | None,
        channel_id: str,
        author_id: str,
        received_at: datetime,
    ) -> QueueItem:
        async with self._cond:
            if self._closing:
                raise QueueClosedError("queue is closed")
            if len(self._pending) >= self._max_size:
                raise QueueFullError("queue is full")
            seq = next(self._seq)
            item = QueueItem(
                item_id=f"{self.session_id}-{seq}",
                message_id=message_id,
                session_id=self.session_id,
                text=text,
                guild_id=guild_id,
                channel_id=channel_id,
                author_id=author_id,
                received_at=received_at,
                status=QueueItemStatus.PENDING,
                seq=seq,
            )
            self._pending.append(item)
            queue_size = len(self._pending)
            self._cond.notify_all()
        await self._bus.publish(
            QueueItemAdded(
                item_id=item.item_id,
                message_id=item.message_id,
                session_id=self.session_id,
                queue_size=queue_size,
            )
        )
        return item

    async def cancel(self, message_id: str, *, reason: str = "message_deleted") -> CancelOutcome:
        pending_target: QueueItem | None = None
        current_target: QueueItem | None = None
        async with self._cond:
            if self._closing:
                return CancelOutcome.NOT_FOUND
            for candidate in self._pending:
                if candidate.message_id == message_id:
                    pending_target = candidate
                    break
            if pending_target is not None:
                self._pending.remove(pending_target)
            elif self._current is not None and self._current.message_id == message_id:
                current_target = self._current

        if pending_target is not None:
            # A removed pending item is unreachable by the worker, so this is final.
            await self._set_status_forced(pending_target, QueueItemStatus.CANCELLED)
            await self._bus.publish(
                QueueItemCancelled(
                    item_id=pending_target.item_id,
                    message_id=pending_target.message_id,
                    session_id=self.session_id,
                    reason=reason,
                )
            )
            return CancelOutcome.CANCELLED

        if current_target is None:
            return CancelOutcome.NOT_FOUND

        cancelled_playing = False
        cancelled_upcoming = False
        async with self._status_lock:
            if current_target.status is QueueItemStatus.PLAYING:
                cancelled_playing = False
            elif current_target.status in (
                QueueItemStatus.PENDING,
                QueueItemStatus.PROCESSING,
            ):
                current_target.status = QueueItemStatus.CANCELLED
                await self._notify_status(current_target)
                cancelled_upcoming = True
            else:
                return CancelOutcome.NOT_FOUND

        if cancelled_upcoming:
            await self._bus.publish(
                QueueItemCancelled(
                    item_id=current_target.item_id,
                    message_id=current_target.message_id,
                    session_id=self.session_id,
                    reason=reason,
                )
            )
            return CancelOutcome.CANCELLED

        await self._bus.publish(
            QueueItemCancelIgnored(
                item_id=current_target.item_id,
                message_id=current_target.message_id,
                session_id=self.session_id,
                reason="already_playing",
            )
        )
        return CancelOutcome.IGNORED_PLAYING

    async def shutdown(self, *, reason: str = "session_closed") -> None:
        """Cancel pending/current items, stop playback, wait for the worker, remove temp files."""
        cancelled_pending: list[QueueItem] = []
        current: QueueItem | None = None
        async with self._cond:
            first_call = not self._closing
            self._closing = True
            if first_call:
                while self._pending:
                    item = self._pending.popleft()
                    if item.status is QueueItemStatus.PENDING:
                        cancelled_pending.append(item)
                current = self._current
            self._cond.notify_all()

        for item in cancelled_pending:
            async with self._status_lock:
                if item.status is not QueueItemStatus.PENDING:
                    continue
                item.status = QueueItemStatus.CANCELLED
                await self._notify_status(item)
            await self._bus.publish(
                QueueItemCancelled(
                    item_id=item.item_id,
                    message_id=item.message_id,
                    session_id=self.session_id,
                    reason=reason,
                )
            )

        if current is not None:
            stop_playback = False
            cancelled_current = False
            async with self._status_lock:
                if current.status in (QueueItemStatus.PENDING, QueueItemStatus.PROCESSING):
                    current.status = QueueItemStatus.CANCELLED
                    await self._notify_status(current)
                    cancelled_current = True
                elif current.status is QueueItemStatus.PLAYING:
                    current.status = QueueItemStatus.CANCELLED
                    await self._notify_status(current)
                    cancelled_current = True
                    stop_playback = True
            if stop_playback:
                try:
                    await self._player.stop_playback()
                except Exception:  # noqa: BLE001 - shutdown must continue
                    log.exception("stop_playback failed during queue shutdown")
            if cancelled_current:
                await self._bus.publish(
                    QueueItemCancelled(
                        item_id=current.item_id,
                        message_id=current.message_id,
                        session_id=self.session_id,
                        reason=reason,
                    )
                )

        worker = self._worker
        self._worker = None
        if worker is not None and not worker.done():
            try:
                await asyncio.wait_for(asyncio.shield(worker), timeout=self._shutdown_timeout_s)
            except TimeoutError:
                log.warning("Queue worker %s did not stop in time; cancelling", self.session_id)
                worker.cancel()
                with suppress(asyncio.CancelledError):
                    await worker
            except asyncio.CancelledError:
                worker.cancel()
                with suppress(asyncio.CancelledError):
                    await worker
        self._cleanup_temp_files()

    # ---- worker --------------------------------------------------------
    async def _next_item(self) -> QueueItem | None:
        async with self._cond:
            while not self._pending and not self._closing:
                await self._cond.wait()
            if self._closing:
                return None
            item = self._pending.popleft()
            self._current = item
            return item

    async def _run(self) -> None:
        while True:
            item = await self._next_item()
            if item is None:
                return
            try:
                await self._process_item(item)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - worker must survive unexpected errors
                log.exception("Unexpected queue worker error")
                await self._finish_failed(item, stage="worker", error_type=type(exc).__name__)

    def _output_path(self, item: QueueItem) -> Path:
        return self._temp_dir / f"vb-{self.session_id}-{item.seq}.wav"

    async def _synthesize(self, item: QueueItem, path: Path) -> Path:
        request = SynthesisRequest(
            text=item.text,
            output_path=path,
            voice=self._tts_voice,
            speed=self._tts_speed,
        )
        self._temp_files.add(path)
        try:
            result = await asyncio.wait_for(
                self._engine.synthesize(request), timeout=self._synthesis_timeout_s
            )
        except TimeoutError as exc:
            raise TTSError(TTSErrorCode.TIMEOUT, "synthesis timed out") from exc
        return result.path

    async def _process_item(self, item: QueueItem) -> None:
        path = self._output_path(item)
        if not await self._advance(item, {QueueItemStatus.PENDING}, QueueItemStatus.PROCESSING):
            self._clear_current(item)
            return
        await self._bus.publish(
            TTSGenerationStarted(
                job_id=item.item_id,
                session_id=self.session_id,
                engine=self._engine.name,
                voice=self._tts_voice,
            )
        )
        started = time.monotonic()
        try:
            audio_path = await self._synthesize(item, path)
        except asyncio.CancelledError:
            self._discard_file(path)
            self._clear_current(item)
            raise
        except Exception as exc:  # noqa: BLE001 - any engine error fails only this item
            self._discard_file(path)
            if self._closing or item.status is QueueItemStatus.CANCELLED:
                self._clear_current(item)
                return
            error_type = exc.code.value if isinstance(exc, TTSError) else type(exc).__name__
            await self._finish_failed(item, stage="tts", error_type=error_type)
            return

        await self._bus.publish(
            TTSGenerationCompleted(
                job_id=item.item_id,
                session_id=self.session_id,
                engine=self._engine.name,
                duration_ms=int((time.monotonic() - started) * 1000),
            )
        )

        if self._closing or not await self._advance(
            item, {QueueItemStatus.PROCESSING}, QueueItemStatus.PLAYING
        ):
            self._discard_file(audio_path)
            self._clear_current(item)
            return

        try:
            await self._player.play_audio(audio_path)
        except asyncio.CancelledError:
            self._discard_file(audio_path)
            self._clear_current(item)
            raise
        except Exception as exc:  # noqa: BLE001 - playback error fails only this item
            self._discard_file(audio_path)
            if self._closing or item.status is QueueItemStatus.CANCELLED:
                self._clear_current(item)
                return
            await self._finish_failed(item, stage="playback", error_type=type(exc).__name__)
            return

        self._discard_file(audio_path)
        if await self._advance(item, {QueueItemStatus.PLAYING}, QueueItemStatus.COMPLETED):
            await self._bus.publish(
                QueueItemCompleted(
                    item_id=item.item_id,
                    message_id=item.message_id,
                    session_id=self.session_id,
                )
            )
        self._clear_current(item)

    # ---- status helpers ------------------------------------------------
    async def _notify_status(self, item: QueueItem) -> None:
        if self._on_status_change is None:
            return
        try:
            await self._on_status_change(item)
        except Exception:  # noqa: BLE001 - history persistence must not kill the queue
            log.exception("Queue status callback failed for item %s", item.item_id)

    async def _advance(
        self,
        item: QueueItem,
        allowed_from: Collection[QueueItemStatus],
        target: QueueItemStatus,
    ) -> bool:
        """Move item to ``target`` only if it is still in one of ``allowed_from``."""
        async with self._status_lock:
            if item.status not in allowed_from:
                return False
            item.status = target
            await self._notify_status(item)
            return True

    async def _set_status_forced(self, item: QueueItem, target: QueueItemStatus) -> None:
        async with self._status_lock:
            item.status = target
            await self._notify_status(item)

    async def _finish_failed(self, item: QueueItem, *, stage: str, error_type: str) -> None:
        failed = await self._advance(
            item,
            {QueueItemStatus.PENDING, QueueItemStatus.PROCESSING, QueueItemStatus.PLAYING},
            QueueItemStatus.FAILED,
        )
        if not failed:
            self._clear_current(item)
            return
        if stage == "tts":
            await self._bus.publish(
                TTSGenerationFailed(
                    job_id=item.item_id,
                    session_id=self.session_id,
                    engine=self._engine.name,
                    error_type=error_type,
                )
            )
        await self._bus.publish(
            QueueItemFailed(
                item_id=item.item_id,
                message_id=item.message_id,
                session_id=self.session_id,
                error_type=error_type,
            )
        )
        await self._bus.publish(
            ErrorOccurred(
                component="playback_queue",
                error_type=error_type,
                message=f"{stage} failed for item {item.item_id}",
            )
        )
        self._clear_current(item)

    def _clear_current(self, item: QueueItem) -> None:
        if self._current is item:
            self._current = None

    def _discard_file(self, path: Path) -> None:
        safe_unlink(path)
        self._temp_files.discard(path)

    def _cleanup_temp_files(self) -> None:
        for path in list(self._temp_files):
            safe_unlink(path)
            self._temp_files.discard(path)
