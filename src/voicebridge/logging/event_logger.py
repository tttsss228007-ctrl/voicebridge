from __future__ import annotations

from dataclasses import fields
from typing import Any

import structlog

from voicebridge.core.event_bus import EventBus
from voicebridge.core.events import (
    CommandReceived,
    CommandRejected,
    ErrorOccurred,
    Event,
    HistoryCleaned,
    QueueItemAdded,
    QueueItemCancelIgnored,
    QueueItemCancelled,
    QueueItemCompleted,
    QueueItemFailed,
    ReconnectScheduled,
    ServiceStarted,
    ServiceStopping,
    StateChanged,
    TargetDetected,
    TargetLeft,
    TTSGenerationCompleted,
    TTSGenerationFailed,
    TTSGenerationStarted,
    VoiceSessionEnded,
    VoiceSessionStarted,
)
from voicebridge.core.state_machine import State

EVENT_LOG_NAMES: dict[type[Event], str] = {
    ServiceStarted: "SERVICE_STARTED",
    ServiceStopping: "SERVICE_STOPPING",
    StateChanged: "STATE_CHANGED",
    TargetDetected: "TARGET_DETECTED",
    TargetLeft: "TARGET_LEFT",
    CommandReceived: "COMMAND_RECEIVED",
    CommandRejected: "COMMAND_REJECTED",
    VoiceSessionStarted: "VOICE_SESSION_STARTED",
    VoiceSessionEnded: "VOICE_SESSION_ENDED",
    TTSGenerationStarted: "TTS_GENERATION_STARTED",
    TTSGenerationCompleted: "TTS_GENERATION_COMPLETED",
    TTSGenerationFailed: "TTS_GENERATION_FAILED",
    QueueItemAdded: "QUEUE_ITEM_ADDED",
    QueueItemCancelled: "QUEUE_ITEM_CANCELLED",
    QueueItemCompleted: "QUEUE_ITEM_COMPLETED",
    QueueItemFailed: "QUEUE_ITEM_FAILED",
    QueueItemCancelIgnored: "QUEUE_ITEM_CANCEL_IGNORED",
    ReconnectScheduled: "RECONNECT_SCHEDULED",
    ErrorOccurred: "ERROR_OCCURRED",
    HistoryCleaned: "HISTORY_CLEANED",
}


def _safe_fields(event: Event) -> dict[str, Any]:
    """Convert an event to log fields. Events never carry message text or tokens."""
    result: dict[str, Any] = {}
    for field in fields(event):  # type: ignore[arg-type]
        value = getattr(event, field.name)
        if value is None:
            continue
        if isinstance(value, State):
            value = value.value
        if field.name == "message" and isinstance(value, str):
            value = value[:200]
        result[field.name] = value
    return result


class EventLogger:
    """Subscribes to the EventBus and emits one structured log record per domain event."""

    def __init__(self, logger: Any | None = None, *, service: str = "voicebridge") -> None:
        self._logger = logger or structlog.get_logger("voicebridge.events")
        self._service = service

    def register(self, bus: EventBus) -> Any:
        return bus.subscribe_all(self.handle)

    async def handle(self, event: Event) -> None:
        name = EVENT_LOG_NAMES.get(type(event))
        if name is None:
            return
        self._logger.info(name, service=self._service, **_safe_fields(event))
