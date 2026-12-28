from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class CommandRejectionReason(StrEnum):
    NOT_TARGET = "not_target"
    FROM_BOT = "from_bot"
    NO_PREFIX = "no_prefix"
    EMPTY_TEXT = "empty_text"
    TOO_LONG = "too_long"
    UNKNOWN_COMMAND = "unknown_command"
    DUPLICATE = "duplicate"
    WRONG_CHANNEL = "wrong_channel"
    TARGET_NOT_IN_VOICE = "target_not_in_voice"
    QUEUE_FULL = "queue_full"
    QUEUE_CLOSED = "queue_closed"
    SESSION_NOT_ACTIVE = "session_not_active"
    ERROR_COOLDOWN = "error_cooldown"
    INTERNAL_ERROR = "internal_error"


@dataclass(frozen=True, slots=True)
class ParsedCommand:
    name: str
    text: str


class ParseStatus(StrEnum):
    NOT_A_COMMAND = "not_a_command"
    ACCEPTED = "accepted"
    REJECTED = "rejected"


@dataclass(frozen=True, slots=True)
class ParseResult:
    status: ParseStatus
    command: ParsedCommand | None = None
    reason: CommandRejectionReason | None = None


class CommandOutcomeStatus(StrEnum):
    IGNORED = "ignored"
    ACCEPTED = "accepted"
    REJECTED = "rejected"


@dataclass(frozen=True, slots=True)
class CommandOutcome:
    status: CommandOutcomeStatus
    reason: CommandRejectionReason | None = None
    command: ParsedCommand | None = None


@dataclass(frozen=True, slots=True)
class CommandResult:
    """Result returned by the command sink (SessionManager)."""

    accepted: bool
    reason: CommandRejectionReason | None = None

    @classmethod
    def ok(cls) -> CommandResult:
        return cls(accepted=True)

    @classmethod
    def rejected(cls, reason: CommandRejectionReason) -> CommandResult:
        return cls(accepted=False, reason=reason)
