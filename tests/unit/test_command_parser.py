from __future__ import annotations

import pytest

from voicebridge.commands.models import (
    CommandRejectionReason,
    ParsedCommand,
    ParseStatus,
)
from voicebridge.commands.parser import CommandParser, SpeakRule


def test_non_prefixed_message_is_not_a_command() -> None:
    parser = CommandParser()
    result = parser.parse("просто сообщение")
    assert result.status is ParseStatus.NOT_A_COMMAND
    assert result.reason is CommandRejectionReason.NO_PREFIX
    assert result.command is None


def test_prefix_is_stripped() -> None:
    result = CommandParser().parse("!!!Привет всем")
    assert result.status is ParseStatus.ACCEPTED
    assert result.command == ParsedCommand(name="speak", text="Привет всем")


def test_prefix_with_space_is_stripped() -> None:
    result = CommandParser().parse("!!! привет")
    assert result.command == ParsedCommand(name="speak", text="привет")


def test_whitespace_is_normalized() -> None:
    result = CommandParser().parse("!!!   привет \t  мир\nкак   дела \u00a0!")
    assert result.command is not None
    assert result.command.text == "привет мир как дела !"


@pytest.mark.parametrize("content", ["!!!", "!!!   ", "!!!\n\t  ", "!!!\u00a0"])
def test_empty_text_is_rejected(content: str) -> None:
    result = CommandParser().parse(content)
    assert result.status is ParseStatus.REJECTED
    assert result.reason is CommandRejectionReason.EMPTY_TEXT


def test_length_limit_boundary() -> None:
    parser = CommandParser(max_length=10)
    ok = parser.parse("!!!" + "а" * 10)
    assert ok.status is ParseStatus.ACCEPTED
    too_long = parser.parse("!!!" + "а" * 11)
    assert too_long.status is ParseStatus.REJECTED
    assert too_long.reason is CommandRejectionReason.TOO_LONG


def test_length_is_measured_after_normalization_and_prefix_stripping() -> None:
    parser = CommandParser(max_length=6)
    result = parser.parse("!!!  abc     de  ")
    assert result.status is ParseStatus.ACCEPTED
    assert result.command is not None and result.command.text == "abc de"
    assert parser.parse("!!!  abc     de  x").reason is CommandRejectionReason.TOO_LONG


def test_custom_prefix() -> None:
    parser = CommandParser(prefix="??")
    assert parser.parse("!!! hello").status is ParseStatus.NOT_A_COMMAND
    result = parser.parse("?? hello")
    assert result.command == ParsedCommand(name="speak", text="hello")


def test_prefix_is_case_sensitive() -> None:
    parser = CommandParser(prefix="Say")
    assert parser.parse("say hi").status is ParseStatus.NOT_A_COMMAND
    assert parser.parse("Say hi").status is ParseStatus.ACCEPTED


def test_parser_constructor_validation() -> None:
    with pytest.raises(ValueError):
        CommandParser(prefix="")
    with pytest.raises(ValueError):
        CommandParser(prefix="! !")
    with pytest.raises(ValueError):
        CommandParser(max_length=0)


def test_extensibility_rules_are_tried_in_order() -> None:
    class SkipRule:
        name = "skip"

        def match(self, text: str) -> ParsedCommand | None:
            if text == "skip":
                return ParsedCommand(name="skip", text="")
            return None

    parser = CommandParser(rules=(SkipRule(), SpeakRule()))
    skip = parser.parse("!!!skip")
    assert skip.status is ParseStatus.ACCEPTED
    assert skip.command == ParsedCommand(name="skip", text="")
    speak = parser.parse("!!! skip this song")
    assert speak.command == ParsedCommand(name="speak", text="skip this song")


def test_no_matching_rule_rejects_command() -> None:
    class NeverRule:
        name = "never"

        def match(self, text: str) -> ParsedCommand | None:
            return None

    parser = CommandParser(rules=(NeverRule(),))
    result = parser.parse("!!! hello")
    assert result.status is ParseStatus.REJECTED
    assert result.reason is CommandRejectionReason.UNKNOWN_COMMAND
