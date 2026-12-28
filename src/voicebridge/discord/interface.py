from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol, runtime_checkable


@dataclass(frozen=True, slots=True)
class VoiceState:
    user_id: str
    guild_id: str
    channel_id: str | None


@dataclass(frozen=True, slots=True)
class IncomingMessage:
    message_id: str
    guild_id: str | None
    channel_id: str
    author_id: str
    author_is_bot: bool
    content: str
    created_at: datetime


class AudioPlaybackError(Exception):
    """Raised by an adapter when audio playback fails."""


class AdapterNotAvailableError(Exception):
    """The requested Discord adapter is not available in this build/configuration."""


@runtime_checkable
class DiscordEvents(Protocol):
    """Callbacks the adapter invokes for normalized Discord events."""

    async def on_voice_state(self, state: VoiceState) -> None: ...

    async def on_message(self, message: IncomingMessage) -> None: ...

    async def on_message_deleted(self, message_id: str, channel_id: str | None) -> None: ...

    async def on_voice_disconnected(self) -> None: ...


class DiscordAdapter(ABC):
    """Boundary between the core and a Discord integration (selfbot, bot or mock)."""

    def __init__(self) -> None:
        self._events: DiscordEvents | None = None

    def bind_events(self, events: DiscordEvents) -> None:
        self._events = events

    def _require_events(self) -> DiscordEvents:
        if self._events is None:
            raise RuntimeError("DiscordEvents handler is not bound; call bind_events() first")
        return self._events

    @abstractmethod
    async def start(self) -> None:
        """Connect to Discord / start event delivery."""

    @abstractmethod
    async def close(self) -> None:
        """Disconnect and release resources. Must be idempotent."""

    @abstractmethod
    async def join_voice(self, guild_id: str, channel_id: str) -> None:
        """Join the voice channel. Raises on failure."""

    @abstractmethod
    async def leave_voice(self) -> None:
        """Leave the current voice channel if connected. Must be idempotent."""

    @abstractmethod
    async def play_audio(self, path: Path) -> None:
        """Play an audio file and return when playback finishes or is stopped.

        Raises AudioPlaybackError on failure.
        """

    @abstractmethod
    async def stop_playback(self) -> None:
        """Stop current playback immediately (if any). Must be idempotent."""

    @property
    @abstractmethod
    def is_voice_connected(self) -> bool: ...


EventHandlerFactory = Callable[[], DiscordEvents]
