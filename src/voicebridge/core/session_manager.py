from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from voicebridge.commands.dedup import MessageDeduplicator
from voicebridge.commands.models import CommandRejectionReason, CommandResult, ParsedCommand
from voicebridge.commands.parser import CommandParser
from voicebridge.commands.processor import CommandProcessor
from voicebridge.core.event_bus import EventBus
from voicebridge.core.events import (
    ErrorOccurred,
    ReconnectScheduled,
    StateChanged,
    TargetDetected,
    TargetLeft,
    VoiceSessionEnded,
    VoiceSessionStarted,
)
from voicebridge.core.state_machine import State, StateMachine
from voicebridge.discord.interface import DiscordAdapter, IncomingMessage, VoiceState
from voicebridge.queue.manager import PlaybackQueue
from voicebridge.queue.models import (
    QueueClosedError,
    QueueFullError,
    QueueItem,
    QueueItemStatus,
)
from voicebridge.storage.repositories import HistoryRepository
from voicebridge.tts.interface import TTSEngine
from voicebridge.utils.time import utc_now

log = logging.getLogger(__name__)


@dataclass(slots=True)
class _Session:
    id: int
    guild_id: str
    channel_id: str
    queue: PlaybackQueue
    started: bool = False
    joined: bool = False
    closed: bool = False
    cancelled: bool = False
    started_at: float | None = None
    connect_task: asyncio.Task[None] | None = field(default=None, repr=False)


class SessionManager:
    """Single point of truth for the voice-relay lifecycle.

    Implements the DiscordEvents callbacks (normalized adapter events) and owns
    the state machine, target voice tracking, connect orchestration, command sink
    (via CommandProcessor) and per-session playback queue.
    """

    def __init__(
        self,
        *,
        adapter: DiscordAdapter,
        tts: TTSEngine,
        history: HistoryRepository,
        bus: EventBus,
        target_user_id: str,
        parser: CommandParser,
        deduplicator: MessageDeduplicator,
        queue_max_size: int = 30,
        temp_dir: Path,
        synthesis_timeout_s: float = 60.0,
        tts_voice: str | None = None,
        tts_speed: float | None = None,
        initial_delay_ms: int = 500,
        connect_max_retries: int = 3,
        reconnect_backoff_ms: int = 1000,
        error_cooldown_ms: int = 10000,
        connect_timeout_s: float = 15.0,
        leave_timeout_s: float = 10.0,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        if not target_user_id:
            raise ValueError("target_user_id must not be empty")
        self._adapter = adapter
        self._tts = tts
        self._history = history
        self._bus = bus
        self._target_user_id = target_user_id
        self._queue_max_size = queue_max_size
        self._temp_dir = Path(temp_dir)
        self._synthesis_timeout_s = synthesis_timeout_s
        self._tts_voice = tts_voice
        self._tts_speed = tts_speed
        self._initial_delay_s = initial_delay_ms / 1000.0
        self._connect_max_retries = max(1, connect_max_retries)
        self._reconnect_backoff_s = reconnect_backoff_ms / 1000.0
        self._error_cooldown_s = error_cooldown_ms / 1000.0
        self._connect_timeout_s = connect_timeout_s
        self._leave_timeout_s = leave_timeout_s
        self._clock = clock

        self._machine = StateMachine(State.STARTING)
        self._lock = asyncio.Lock()
        self._target: tuple[str, str] | None = None
        self._session: _Session | None = None
        self._session_counter = 0
        self._started = False
        self._stopping = False
        self._cooldown_task: asyncio.Task[None] | None = None
        self._background_tasks: set[asyncio.Task[None]] = set()

        self._processor = CommandProcessor(
            target_user_id=target_user_id,
            parser=parser,
            deduplicator=deduplicator,
            history=history,
            bus=bus,
            sink=self._handle_command,
            clock=clock,
        )

    # ---- introspection -------------------------------------------------
    @property
    def state(self) -> State:
        return self._machine.state

    @property
    def target_channel_id(self) -> str | None:
        return self._target[1] if self._target is not None else None

    @property
    def target_guild_id(self) -> str | None:
        return self._target[0] if self._target is not None else None

    @property
    def active_session_id(self) -> int | None:
        return self._session.id if self._session is not None else None

    @property
    def processor(self) -> CommandProcessor:
        return self._processor

    @property
    def tts_voice(self) -> str | None:
        return self._tts_voice

    @property
    def tts_speed(self) -> float | None:
        return self._tts_speed

    # ---- lifecycle -----------------------------------------------------
    async def start(self) -> None:
        async with self._lock:
            if self._started or self._stopping:
                return
            self._started = True
            await self._transition_locked(State.IDLE, "initialized")

    async def stop(self) -> None:
        session: _Session | None = None
        current = asyncio.current_task()
        async with self._lock:
            if self._stopping:
                return
            self._stopping = True
            self._target = None
            session = self._session
            self._session = None
            if session is not None:
                session.closed = True
                session.cancelled = True
                self._cancel_connect_task(session)
            if self._cooldown_task is not None and not self._cooldown_task.done():
                self._cooldown_task.cancel()
            if session is not None and self._machine.state in (State.CONNECTING, State.ACTIVE):
                await self._transition_locked(State.DISCONNECTING, "shutdown")
            if self._machine.state is not State.STOPPING:
                await self._transition_locked(State.STOPPING, "shutdown")
            if session is not None:
                await self._cleanup_session_resources_locked(session, reason="shutdown")
                await self._publish_session_ended(session, reason="shutdown")
            tasks = [task for task in self._background_tasks if task is not current and not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    # ---- DiscordEvents implementation ----------------------------------
    async def on_voice_state(self, state: VoiceState) -> None:
        if state.user_id != self._target_user_id:
            return
        async with self._lock:
            await self._handle_voice_state_locked(state)

    async def on_message(self, message: IncomingMessage) -> object:
        return await self._processor.handle_message(message)

    async def on_message_deleted(self, message_id: str, channel_id: str | None) -> None:
        async with self._lock:
            session = self._session
            if session is None or self._machine.state not in (State.CONNECTING, State.ACTIVE):
                return
            if channel_id is not None and channel_id != session.channel_id:
                return
            await session.queue.cancel(message_id, reason="message_deleted")

    async def on_voice_disconnected(self) -> None:
        async with self._lock:
            if self._machine.state is not State.ACTIVE or self._session is None:
                return
            session = self._session
            await self._end_session_locked(
                session,
                next_state=State.ERROR,
                reason="voice_connection_lost",
                error_type="VoiceConnectionLost",
            )

    # ---- transitions / helpers -----------------------------------------
    async def _transition_locked(self, target: State, reason: str) -> None:
        previous = self._machine.transition(target, reason)
        await self._bus.publish(
            StateChanged(previous=previous, current=target, reason=reason)
        )

    async def _handle_voice_state_locked(self, voice: VoiceState) -> None:
        current = self._machine.state
        if current in (State.STARTING, State.STOPPING):
            return
        joined = voice.channel_id is not None
        new_ref = (voice.guild_id, voice.channel_id) if joined else None

        if current is State.IDLE:
            if new_ref is None:
                return
            self._target = new_ref
            await self._bus.publish(
                TargetDetected(
                    user_id=self._target_user_id, guild_id=new_ref[0], channel_id=new_ref[1]
                )
            )
            await self._transition_locked(State.TARGET_DETECTED, "target_joined_voice")
            await self._transition_locked(State.WAITING_FOR_COMMAND, "channel_resolved")
            return

        if current in (State.TARGET_DETECTED, State.WAITING_FOR_COMMAND):
            if new_ref is None:
                old = self._target
                self._target = None
                await self._bus.publish(
                    TargetLeft(
                        user_id=self._target_user_id,
                        guild_id=old[0] if old else None,
                        channel_id=old[1] if old else None,
                    )
                )
                await self._transition_locked(State.IDLE, "target_left_voice")
                return
            if new_ref != self._target:
                self._target = new_ref
                await self._bus.publish(
                    TargetDetected(
                        user_id=self._target_user_id, guild_id=new_ref[0], channel_id=new_ref[1]
                    )
                )
                if current is State.WAITING_FOR_COMMAND:
                    await self._transition_locked(State.TARGET_DETECTED, "target_changed_channel")
                await self._transition_locked(State.WAITING_FOR_COMMAND, "channel_resolved")
            return

        if current in (State.CONNECTING, State.ACTIVE):
            session = self._session
            if session is None:
                # Defensive recovery: connected/waiting state without a session.
                await self._bus.publish(
                    ErrorOccurred(
                        component="session_manager",
                        error_type="MissingSession",
                        message=f"state {current.value} without active session",
                    )
                )
                if new_ref is None:
                    self._target = None
                    await self._transition_locked(State.DISCONNECTING, "missing_session")
                    await self._transition_locked(State.IDLE, "missing_session")
                else:
                    self._target = new_ref
                    await self._transition_locked(State.DISCONNECTING, "missing_session")
                    await self._transition_locked(State.TARGET_DETECTED, "missing_session")
                    await self._transition_locked(State.WAITING_FOR_COMMAND, "channel_resolved")
                return
            if new_ref is None:
                self._target = None
                await self._bus.publish(
                    TargetLeft(
                        user_id=self._target_user_id,
                        guild_id=session.guild_id,
                        channel_id=session.channel_id,
                    )
                )
                await self._end_session_locked(
                    session, next_state=State.IDLE, reason="target_left_voice"
                )
                return
            if new_ref != (session.guild_id, session.channel_id):
                self._target = new_ref
                await self._bus.publish(
                    TargetDetected(
                        user_id=self._target_user_id, guild_id=new_ref[0], channel_id=new_ref[1]
                    )
                )
                await self._end_session_locked(
                    session, next_state=State.TARGET_DETECTED, reason="target_changed_channel"
                )
                await self._transition_locked(State.WAITING_FOR_COMMAND, "channel_resolved")
            return

        if current is State.ERROR:
            if new_ref == self._target:
                return
            if new_ref is None:
                old = self._target
                self._target = None
                await self._bus.publish(
                    TargetLeft(
                        user_id=self._target_user_id,
                        guild_id=old[0] if old else None,
                        channel_id=old[1] if old else None,
                    )
                )
            else:
                self._target = new_ref
                await self._bus.publish(
                    TargetDetected(
                        user_id=self._target_user_id, guild_id=new_ref[0], channel_id=new_ref[1]
                    )
                )

    # ---- command sink (called by CommandProcessor) ---------------------
    async def _handle_command(
        self, command: ParsedCommand, message: IncomingMessage
    ) -> CommandResult:
        if command.name != "speak":
            return CommandResult.rejected(CommandRejectionReason.UNKNOWN_COMMAND)
        async with self._lock:
            current = self._machine.state
            if self._target is None:
                return CommandResult.rejected(CommandRejectionReason.TARGET_NOT_IN_VOICE)
            if message.guild_id != self._target[0] or message.channel_id != self._target[1]:
                return CommandResult.rejected(CommandRejectionReason.WRONG_CHANNEL)
            if current is State.ERROR:
                return CommandResult.rejected(CommandRejectionReason.ERROR_COOLDOWN)

            if current is State.WAITING_FOR_COMMAND:
                session = self._create_session_locked()
                result = await self._enqueue_locked(session, command, message)
                if not result.accepted:
                    return result
                self._session = session
                await self._transition_locked(State.CONNECTING, "command_accepted")
                self._launch_connect_task_locked(session)
                return CommandResult.ok()

            if current in (State.CONNECTING, State.ACTIVE):
                session = self._session
                if session is None or (session.guild_id, session.channel_id) != self._target:
                    return CommandResult.rejected(CommandRejectionReason.SESSION_NOT_ACTIVE)
                return await self._enqueue_locked(session, command, message)

            return CommandResult.rejected(CommandRejectionReason.SESSION_NOT_ACTIVE)

    async def _enqueue_locked(
        self, session: _Session, command: ParsedCommand, message: IncomingMessage
    ) -> CommandResult:
        try:
            await session.queue.enqueue(
                message_id=message.message_id,
                text=command.text,
                guild_id=message.guild_id,
                channel_id=message.channel_id,
                author_id=message.author_id,
                received_at=self._clock(),
            )
        except QueueFullError:
            return CommandResult.rejected(CommandRejectionReason.QUEUE_FULL)
        except QueueClosedError:
            return CommandResult.rejected(CommandRejectionReason.QUEUE_CLOSED)
        return CommandResult.ok()

    def _create_session_locked(self) -> _Session:
        assert self._target is not None
        self._session_counter += 1
        session_id = self._session_counter
        queue = PlaybackQueue(
            session_id=session_id,
            engine=self._tts,
            player=self._adapter,
            temp_dir=self._temp_dir,
            max_size=self._queue_max_size,
            bus=self._bus,
            on_status_change=self._on_item_status,
            synthesis_timeout_s=self._synthesis_timeout_s,
            tts_voice=self._tts_voice,
            tts_speed=self._tts_speed,
        )
        return _Session(
            id=session_id,
            guild_id=self._target[0],
            channel_id=self._target[1],
            queue=queue,
        )

    async def _on_item_status(self, item: QueueItem) -> None:
        try:
            await self._history.update_status(item.message_id, item.status)
        except Exception:  # noqa: BLE001 - queue must survive storage hiccups
            log.exception("Failed to persist status for message %s", item.message_id)

    # ---- connect orchestration -----------------------------------------
    def _launch_connect_task_locked(self, session: _Session) -> None:
        task = asyncio.create_task(
            self._connect_flow(session), name=f"voicebridge-connect-{session.id}"
        )
        session.connect_task = task
        self._track_task(task)

    def _track_task(self, task: asyncio.Task[None]) -> None:
        self._background_tasks.add(task)

        def _done(finished: asyncio.Task[None]) -> None:
            self._background_tasks.discard(finished)

        task.add_done_callback(_done)

    def _cancel_connect_task(self, session: _Session) -> None:
        task = session.connect_task
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    def _backoff_s(self, failed_attempt: int) -> float:
        return self._reconnect_backoff_s * (2 ** (failed_attempt - 1))

    def _is_connecting(self, session: _Session) -> bool:
        return (
            not session.cancelled
            and self._session is session
            and self._machine.state is State.CONNECTING
        )

    async def _connect_flow(self, session: _Session) -> None:
        try:
            if self._initial_delay_s > 0:
                await asyncio.sleep(self._initial_delay_s)
            for attempt in range(1, self._connect_max_retries + 1):
                async with self._lock:
                    if not self._is_connecting(session):
                        return
                    try:
                        await asyncio.wait_for(
                            self._adapter.join_voice(session.guild_id, session.channel_id),
                            timeout=self._connect_timeout_s,
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001 - join failures are retried
                        error_type = type(exc).__name__
                        if attempt >= self._connect_max_retries:
                            await self._end_session_locked(
                                session,
                                next_state=State.ERROR,
                                reason="connect_failed",
                                error_type=error_type,
                            )
                            return
                        delay_s = self._backoff_s(attempt)
                        await self._bus.publish(
                            ReconnectScheduled(
                                session_id=session.id,
                                attempt=attempt,
                                delay_ms=int(delay_s * 1000),
                                reason=error_type,
                            )
                        )
                    else:
                        session.joined = True
                        session.started = True
                        session.started_at = time.monotonic()
                        await self._transition_locked(State.ACTIVE, "voice_connected")
                        await self._bus.publish(
                            VoiceSessionStarted(
                                session_id=session.id,
                                guild_id=session.guild_id,
                                channel_id=session.channel_id,
                            )
                        )
                        session.queue.start()
                        return
                if delay_s > 0:
                    await asyncio.sleep(delay_s)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - never leave the state machine hanging
            log.exception("Connect flow crashed for session %s", session.id)
            async with self._lock:
                if self._is_connecting(session):
                    await self._end_session_locked(
                        session,
                        next_state=State.ERROR,
                        reason="connect_error",
                        error_type=type(exc).__name__,
                    )

    # ---- teardown / cooldown -------------------------------------------
    async def _end_session_locked(
        self,
        session: _Session,
        *,
        next_state: State,
        reason: str,
        error_type: str | None = None,
    ) -> None:
        if self._session is not session:
            return
        self._session = None
        session.closed = True
        session.cancelled = True
        self._cancel_connect_task(session)
        await self._transition_locked(State.DISCONNECTING, reason)
        await self._cleanup_session_resources_locked(session, reason=reason)
        if error_type is not None:
            await self._bus.publish(
                ErrorOccurred(component="session_manager", error_type=error_type, message=reason)
            )
        await self._publish_session_ended(session, reason=reason)
        await self._transition_locked(next_state, reason)
        if next_state is State.ERROR:
            self._schedule_cooldown_locked()

    async def _cleanup_session_resources_locked(self, session: _Session, *, reason: str) -> None:
        try:
            await session.queue.shutdown(reason=reason)
        except Exception:  # noqa: BLE001 - teardown must continue
            log.exception("Queue shutdown failed for session %s", session.id)
        if session.joined or self._adapter.is_voice_connected:
            try:
                await asyncio.wait_for(self._adapter.leave_voice(), timeout=self._leave_timeout_s)
            except Exception:  # noqa: BLE001
                log.exception("leave_voice failed for session %s", session.id)
            session.joined = False

    async def _publish_session_ended(self, session: _Session, *, reason: str) -> None:
        if not session.started:
            return
        duration_ms = 0
        if session.started_at is not None:
            duration_ms = int((time.monotonic() - session.started_at) * 1000)
        await self._bus.publish(
            VoiceSessionEnded(session_id=session.id, reason=reason, duration_ms=duration_ms)
        )

    def _schedule_cooldown_locked(self) -> None:
        if self._cooldown_task is not None and not self._cooldown_task.done():
            self._cooldown_task.cancel()
        task = asyncio.create_task(self._error_cooldown(), name="voicebridge-error-cooldown")
        self._cooldown_task = task
        self._track_task(task)

    async def _error_cooldown(self) -> None:
        try:
            if self._error_cooldown_s > 0:
                await asyncio.sleep(self._error_cooldown_s)
            async with self._lock:
                if self._stopping or self._machine.state is not State.ERROR:
                    return
                if self._target is not None:
                    await self._transition_locked(
                        State.WAITING_FOR_COMMAND, "error_cooldown_elapsed"
                    )
                else:
                    await self._transition_locked(State.IDLE, "error_cooldown_elapsed")
        except asyncio.CancelledError:
            raise
