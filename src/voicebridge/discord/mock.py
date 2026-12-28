from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import datetime
from pathlib import Path

from voicebridge.discord.interface import (
    AudioPlaybackError,
    DiscordAdapter,
    IncomingMessage,
    VoiceState,
)
from voicebridge.utils.time import utc_now


class MockDiscordAdapter(DiscordAdapter):
    """In-memory adapter for local runs and tests. Never talks to Discord."""

    def __init__(self, *, play_delay_s: float = 0.0) -> None:
        super().__init__()
        self.play_delay_s = play_delay_s
        self.started = False
        self.closed = False
        self.join_attempts = 0
        self.join_calls: list[tuple[str, str]] = []
        self.leave_calls = 0
        self.played: list[Path] = []
        self.stop_calls = 0
        self.join_failures_remaining = 0
        self.join_error_message = "mock join failure"
        self.active_playback = False

        self._connected = False
        self._stop_event = asyncio.Event()
        self._armed = False
        self._next_gate: asyncio.Event | None = None
        self._next_delay: float = 0.0
        self.play_started = asyncio.Event()
        self.play_finished = asyncio.Event()

    # ---- lifecycle -----------------------------------------------------
    async def start(self) -> None:
        self.started = True

    async def close(self) -> None:
        self.closed = True
        self._stop_event.set()
        self._connected = False

    # ---- voice ---------------------------------------------------------
    async def join_voice(self, guild_id: str, channel_id: str) -> None:
        self.join_attempts += 1
        if self.join_failures_remaining > 0:
            self.join_failures_remaining -= 1
            raise ConnectionError(self.join_error_message)
        self.join_calls.append((guild_id, channel_id))
        self._connected = True

    async def leave_voice(self) -> None:
        self.leave_calls += 1
        self._connected = False

    @property
    def is_voice_connected(self) -> bool:
        return self._connected

    # ---- playback ------------------------------------------------------
    def arm_playback(self, *, gate: asyncio.Event | None = None, delay_s: float | None = None) -> None:
        """Configure the next play_audio call and reset its synchronization events."""
        self.play_started = asyncio.Event()
        self.play_finished = asyncio.Event()
        self._stop_event = asyncio.Event()
        self._next_gate = gate
        self._next_delay = self.play_delay_s if delay_s is None else delay_s
        self._armed = True

    async def play_audio(self, path: Path) -> None:
        if not path.is_file():
            raise AudioPlaybackError(f"Audio file does not exist: {path.name}")
        self.played.append(path)
        if self._armed:
            gate = self._next_gate
            delay = self._next_delay
            self._armed = False
            self._next_gate = None
        else:
            gate = None
            delay = self.play_delay_s
        stop_event = self._stop_event
        self.active_playback = True
        self.play_started.set()
        try:
            if gate is not None:
                await self._wait_gate(gate, stop_event)
            elif delay > 0:
                with suppress(TimeoutError):
                    await asyncio.wait_for(stop_event.wait(), timeout=delay)
        finally:
            self.active_playback = False
            self.play_finished.set()

    @staticmethod
    async def _wait_gate(gate: asyncio.Event, stop_event: asyncio.Event) -> None:
        gate_task = asyncio.create_task(gate.wait())
        stop_task = asyncio.create_task(stop_event.wait())
        try:
            await asyncio.wait({gate_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (gate_task, stop_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(gate_task, stop_task, return_exceptions=True)

    async def stop_playback(self) -> None:
        self.stop_calls += 1
        self._stop_event.set()

    # ---- test/event helpers -------------------------------------------
    async def emit_voice_state(self, user_id: str, guild_id: str | None, channel_id: str | None) -> None:
        if channel_id is None:
            await self._require_events().on_voice_state(
                VoiceState(user_id=user_id, guild_id=guild_id or "", channel_id=None)
            )
            return
        await self._require_events().on_voice_state(
            VoiceState(user_id=user_id, guild_id=guild_id or "", channel_id=channel_id)
        )

    async def emit_message(
        self,
        *,
        message_id: str,
        author_id: str,
        content: str,
        guild_id: str | None = "guild-1",
        channel_id: str = "channel-1",
        author_is_bot: bool = False,
        created_at: datetime | None = None,
    ) -> None:
        await self._require_events().on_message(
            IncomingMessage(
                message_id=message_id,
                guild_id=guild_id,
                channel_id=channel_id,
                author_id=author_id,
                author_is_bot=author_is_bot,
                content=content,
                created_at=created_at or utc_now(),
            )
        )

    async def emit_message_deleted(self, message_id: str, channel_id: str | None = None) -> None:
        await self._require_events().on_message_deleted(message_id, channel_id)

    async def emit_voice_disconnected(self) -> None:
        await self._require_events().on_voice_disconnected()
