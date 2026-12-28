from __future__ import annotations

from dataclasses import dataclass

from voicebridge.core.state_machine import State


@dataclass(frozen=True, slots=True)
class Event:
    """Base class for domain events published on the EventBus."""


@dataclass(frozen=True, slots=True)
class ServiceStarted(Event):
    version: str


@dataclass(frozen=True, slots=True)
class ServiceStopping(Event):
    reason: str = "shutdown"


@dataclass(frozen=True, slots=True)
class StateChanged(Event):
    previous: State
    current: State
    reason: str


@dataclass(frozen=True, slots=True)
class TargetDetected(Event):
    user_id: str
    guild_id: str
    channel_id: str


@dataclass(frozen=True, slots=True)
class TargetLeft(Event):
    user_id: str
    guild_id: str | None
    channel_id: str | None


@dataclass(frozen=True, slots=True)
class CommandReceived(Event):
    message_id: str
    guild_id: str | None
    channel_id: str
    author_id: str
    text_length: int


@dataclass(frozen=True, slots=True)
class CommandRejected(Event):
    message_id: str
    reason: str


@dataclass(frozen=True, slots=True)
class VoiceSessionStarted(Event):
    session_id: int
    guild_id: str
    channel_id: str


@dataclass(frozen=True, slots=True)
class VoiceSessionEnded(Event):
    session_id: int
    reason: str
    duration_ms: int = 0


@dataclass(frozen=True, slots=True)
class TTSGenerationStarted(Event):
    job_id: str
    session_id: int
    engine: str
    voice: str | None = None


@dataclass(frozen=True, slots=True)
class TTSGenerationCompleted(Event):
    job_id: str
    session_id: int
    engine: str
    duration_ms: int


@dataclass(frozen=True, slots=True)
class TTSGenerationFailed(Event):
    job_id: str
    session_id: int
    engine: str
    error_type: str


@dataclass(frozen=True, slots=True)
class QueueItemAdded(Event):
    item_id: str
    message_id: str
    session_id: int
    queue_size: int


@dataclass(frozen=True, slots=True)
class QueueItemCancelled(Event):
    item_id: str
    message_id: str
    session_id: int
    reason: str


@dataclass(frozen=True, slots=True)
class QueueItemCompleted(Event):
    item_id: str
    message_id: str
    session_id: int


@dataclass(frozen=True, slots=True)
class QueueItemFailed(Event):
    item_id: str
    message_id: str
    session_id: int
    error_type: str


@dataclass(frozen=True, slots=True)
class QueueItemCancelIgnored(Event):
    item_id: str
    message_id: str
    session_id: int
    reason: str


@dataclass(frozen=True, slots=True)
class ReconnectScheduled(Event):
    session_id: int
    attempt: int
    delay_ms: int
    reason: str


@dataclass(frozen=True, slots=True)
class ErrorOccurred(Event):
    component: str
    error_type: str
    message: str


@dataclass(frozen=True, slots=True)
class HistoryCleaned(Event):
    removed: int
