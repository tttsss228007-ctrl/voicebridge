from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum


class QueueItemStatus(StrEnum):
    PENDING = "PENDING"
    PROCESSING = "PROCESSING"
    PLAYING = "PLAYING"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"


class CancelOutcome(StrEnum):
    CANCELLED = "CANCELLED"
    IGNORED_PLAYING = "IGNORED_PLAYING"
    NOT_FOUND = "NOT_FOUND"


@dataclass(slots=True)
class QueueItem:
    item_id: str
    message_id: str
    session_id: int
    text: str
    guild_id: str | None
    channel_id: str
    author_id: str
    received_at: datetime
    status: QueueItemStatus = QueueItemStatus.PENDING
    seq: int = 0


class QueueError(Exception):
    """Base queue error."""


class QueueFullError(QueueError):
    """The queue reached its configured capacity."""


class QueueClosedError(QueueError):
    """The queue is shutting down and accepts no new items."""
