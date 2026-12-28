from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Protocol

from voicebridge.commands.models import (
    CommandRejectionReason,
    ParsedCommand,
    ParseResult,
    ParseStatus,
)

_WHITESPACE_RE = re.compile(r"\s+")


class CommandRule(Protocol):
    """A rule that turns normalized command text into a typed command.

    Rules are tried in order; register specific rules before the catch-all SpeakRule.
    """

    name: str

    def match(self, text: str) -> ParsedCommand | None: ...


class SpeakRule:
    """Default rule: any non-empty text after the prefix is spoken."""

    name = "speak"

    def match(self, text: str) -> ParsedCommand | None:
        return ParsedCommand(name="speak", text=text)


class CommandParser:
    """Validates prefix, strips it, normalizes whitespace and enforces the length limit."""

    def __init__(
        self,
        *,
        prefix: str = "!!!",
        max_length: int = 500,
        rules: Sequence[CommandRule] | None = None,
    ) -> None:
        if not prefix or any(ch.isspace() for ch in prefix):
            raise ValueError("prefix must be a non-empty string without whitespace")
        if max_length < 1:
            raise ValueError("max_length must be >= 1")
        self._prefix = prefix
        self._max_length = max_length
        self._rules: tuple[CommandRule, ...] = tuple(rules) if rules is not None else (SpeakRule(),)

    @property
    def prefix(self) -> str:
        return self._prefix

    @property
    def max_length(self) -> int:
        return self._max_length

    @property
    def rules(self) -> tuple[CommandRule, ...]:
        return self._rules

    def has_prefix(self, content: str) -> bool:
        return content.startswith(self._prefix)

    def normalize(self, text: str) -> str:
        return _WHITESPACE_RE.sub(" ", text).strip()

    def parse(self, content: str) -> ParseResult:
        if not content.startswith(self._prefix):
            return ParseResult(ParseStatus.NOT_A_COMMAND, reason=CommandRejectionReason.NO_PREFIX)
        remainder = content[len(self._prefix) :]
        normalized = self.normalize(remainder)
        if not normalized:
            return ParseResult(ParseStatus.REJECTED, reason=CommandRejectionReason.EMPTY_TEXT)
        if len(normalized) > self._max_length:
            return ParseResult(ParseStatus.REJECTED, reason=CommandRejectionReason.TOO_LONG)
        for rule in self._rules:
            command = rule.match(normalized)
            if command is not None:
                return ParseResult(ParseStatus.ACCEPTED, command=command)
        return ParseResult(ParseStatus.REJECTED, reason=CommandRejectionReason.UNKNOWN_COMMAND)
