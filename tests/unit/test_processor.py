from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from tests.conftest import EventCollector
from tests.helpers import make_message
from voicebridge.commands.dedup import MessageDeduplicator
from voicebridge.commands.models import (
    CommandOutcome,
    CommandOutcomeStatus,
    CommandRejectionReason,
    CommandResult,
    ParsedCommand,
)
from voicebridge.commands.parser import CommandParser
from voicebridge.commands.processor import CommandProcessor
from voicebridge.core.event_bus import EventBus
from voicebridge.core.events import CommandReceived, CommandRejected, ErrorOccurred
from voicebridge.queue.models import QueueItemStatus
from voicebridge.storage.repositories import HistoryRepository


def make_processor(
    history: Any,
    bus: EventBus,
    *,
    sink: Any = None,
    rules: Any = None,
    max_length: int = 50,
    prefix: str = "!!!",
    dedup: MessageDeduplicator | None = None,
    clock: Any = None,
) -> tuple[CommandProcessor, list[tuple[ParsedCommand, Any]]]:
    calls: list[tuple[ParsedCommand, Any]] = []

    async def default_sink(command: ParsedCommand, message: Any) -> CommandResult:
        calls.append((command, message))
        return CommandResult.ok()

    parser = CommandParser(prefix=prefix, max_length=max_length, rules=rules)
    processor = CommandProcessor(
        target_user_id="100",
        parser=parser,
        deduplicator=dedup or MessageDeduplicator(),
        history=history,
        bus=bus,
        sink=sink or default_sink,
        **({"clock": clock} if clock is not None else {}),
    )
    return processor, calls


async def test_non_target_author_is_ignored(
    history: HistoryRepository, bus: EventBus, collector: EventCollector
) -> None:
    processor, calls = make_processor(history, bus)
    outcome = await processor.handle_message(make_message(author_id="999"))
    assert outcome == CommandOutcome(CommandOutcomeStatus.IGNORED, CommandRejectionReason.NOT_TARGET)
    assert calls == []
    assert await history.count() == 0
    assert collector.events == []


async def test_bot_author_is_ignored(
    history: HistoryRepository, bus: EventBus, collector: EventCollector
) -> None:
    processor, calls = make_processor(history, bus)
    outcome = await processor.handle_message(make_message(author_is_bot=True))
    assert outcome.status is CommandOutcomeStatus.IGNORED
    assert outcome.reason is CommandRejectionReason.FROM_BOT
    assert calls == []
    assert collector.events == []


async def test_message_without_prefix_is_ignored(
    history: HistoryRepository, bus: EventBus, collector: EventCollector
) -> None:
    processor, calls = make_processor(history, bus)
    outcome = await processor.handle_message(make_message(content="просто сообщение !!!"))
    assert outcome.status is CommandOutcomeStatus.IGNORED
    assert outcome.reason is CommandRejectionReason.NO_PREFIX
    assert calls == []
    assert collector.events == []
    assert await history.count() == 0


async def test_empty_text_after_prefix_is_rejected(
    history: HistoryRepository, bus: EventBus, collector: EventCollector
) -> None:
    processor, calls = make_processor(history, bus)
    outcome = await processor.handle_message(make_message(message_id="m-empty", content="!!!   \t "))
    assert outcome.status is CommandOutcomeStatus.REJECTED
    assert outcome.reason is CommandRejectionReason.EMPTY_TEXT
    assert calls == []
    assert await history.count() == 0
    assert collector.names() == ["CommandReceived", "CommandRejected"]
    rejected = collector.of(CommandRejected)[0]
    assert (rejected.message_id, rejected.reason) == ("m-empty", "empty_text")


async def test_too_long_command_is_rejected(
    history: HistoryRepository, bus: EventBus, collector: EventCollector
) -> None:
    processor, calls = make_processor(history, bus, max_length=10)
    outcome = await processor.handle_message(make_message(content="!!!" + "а" * 11))
    assert outcome.status is CommandOutcomeStatus.REJECTED
    assert outcome.reason is CommandRejectionReason.TOO_LONG
    assert calls == []
    assert await history.count() == 0
    received = collector.of(CommandReceived)[0]
    assert received.text_length == 14
    assert collector.of(CommandRejected)[0].reason == "too_long"


async def test_valid_command_is_normalized_recorded_and_forwarded(
    history: HistoryRepository, bus: EventBus, collector: EventCollector
) -> None:
    created = datetime(2026, 5, 1, 10, 30, tzinfo=timezone.utc)
    processor, calls = make_processor(history, bus, clock=lambda: created)
    message = make_message(
        message_id="m-ok", content="!!!  Привет \t  мир \n", created_at=created
    )

    outcome = await processor.handle_message(message)

    assert outcome.status is CommandOutcomeStatus.ACCEPTED
    assert outcome.command == ParsedCommand(name="speak", text="Привет мир")
    assert len(calls) == 1
    command, forwarded = calls[0]
    assert command == ParsedCommand(name="speak", text="Привет мир")
    assert forwarded is message

    entry = await history.get("m-ok")
    assert entry is not None
    assert entry.text == "Привет мир"
    assert entry.status is QueueItemStatus.PENDING
    assert entry.received_at == created

    assert collector.names() == ["CommandReceived"]
    received = collector.of(CommandReceived)[0]
    assert received.message_id == "m-ok"
    assert received.channel_id == "channel-1"
    assert received.text_length == len(message.content)
    # Events must never carry the message text itself.
    assert "Привет" not in repr(received)


async def test_duplicate_in_memory_message_is_rejected(
    history: HistoryRepository, bus: EventBus, collector: EventCollector
) -> None:
    processor, calls = make_processor(history, bus)
    first = await processor.handle_message(make_message(message_id="m1", content="!!! раз"))
    second = await processor.handle_message(make_message(message_id="m1", content="!!! раз"))

    assert first.status is CommandOutcomeStatus.ACCEPTED
    assert second.status is CommandOutcomeStatus.REJECTED
    assert second.reason is CommandRejectionReason.DUPLICATE
    assert len(calls) == 1
    assert await history.count() == 1
    rejected = collector.of(CommandRejected)
    assert [(event.message_id, event.reason) for event in rejected] == [("m1", "duplicate")]


async def test_persistent_duplicate_after_restart_is_rejected(
    history: HistoryRepository, bus: EventBus, collector: EventCollector
) -> None:
    await history.record("m1", "старый текст", datetime(2026, 5, 1, tzinfo=timezone.utc))
    # Fresh processor + fresh deduplicator emulate a service restart.
    processor, calls = make_processor(history, bus, dedup=MessageDeduplicator())

    outcome = await processor.handle_message(make_message(message_id="m1", content="!!! новый"))

    assert outcome.status is CommandOutcomeStatus.REJECTED
    assert outcome.reason is CommandRejectionReason.DUPLICATE
    assert calls == []
    entry = await history.get("m1")
    assert entry is not None and entry.text == "старый текст"
    assert collector.of(CommandRejected)[0].reason == "duplicate"


async def test_same_text_with_different_message_ids_is_not_a_duplicate(
    history: HistoryRepository, bus: EventBus, collector: EventCollector
) -> None:
    processor, calls = make_processor(history, bus)
    first = await processor.handle_message(make_message(message_id="m1", content="!!! раз"))
    second = await processor.handle_message(make_message(message_id="m2", content="!!! раз"))

    assert first.status is CommandOutcomeStatus.ACCEPTED
    assert second.status is CommandOutcomeStatus.ACCEPTED
    assert len(calls) == 2
    assert await history.count() == 2


async def test_sink_rejection_deletes_history_and_publishes_reason(
    history: HistoryRepository, bus: EventBus, collector: EventCollector
) -> None:
    async def rejecting_sink(command: ParsedCommand, message: Any) -> CommandResult:
        return CommandResult.rejected(CommandRejectionReason.QUEUE_FULL)

    processor, _ = make_processor(history, bus, sink=rejecting_sink)
    outcome = await processor.handle_message(make_message(message_id="m-qf", content="!!! раз"))

    assert outcome.status is CommandOutcomeStatus.REJECTED
    assert outcome.reason is CommandRejectionReason.QUEUE_FULL
    assert await history.get("m-qf") is None
    assert await history.count() == 0
    rejected = collector.of(CommandRejected)
    assert [(event.message_id, event.reason) for event in rejected] == [("m-qf", "queue_full")]
    assert collector.of(ErrorOccurred) == []


async def test_sink_exception_reports_internal_error(
    history: HistoryRepository, bus: EventBus, collector: EventCollector
) -> None:
    async def broken_sink(command: ParsedCommand, message: Any) -> CommandResult:
        raise RuntimeError("sink exploded")

    processor, _ = make_processor(history, bus, sink=broken_sink)
    outcome = await processor.handle_message(make_message(message_id="m-err", content="!!! раз"))

    assert outcome.status is CommandOutcomeStatus.REJECTED
    assert outcome.reason is CommandRejectionReason.INTERNAL_ERROR
    assert await history.get("m-err") is None
    errors = collector.of(ErrorOccurred)
    assert [(e.component, e.error_type, e.message) for e in errors] == [
        ("command_processor", "RuntimeError", "command_sink_failed")
    ]
    assert collector.of(CommandRejected)[0].reason == "internal_error"


async def test_history_failure_reports_error_and_allows_retry(
    bus: EventBus, collector: EventCollector
) -> None:
    class FlakyHistory:
        def __init__(self) -> None:
            self.fail = True
            self.rows: dict[str, tuple[str, QueueItemStatus]] = {}

        async def record(self, message_id: str, text: str, received_at: Any, status: Any) -> bool:
            if self.fail:
                raise RuntimeError("disk I/O error")
            if message_id in self.rows:
                return False
            self.rows[message_id] = (text, status)
            return True

        async def delete(self, message_id: str) -> bool:
            return self.rows.pop(message_id, None) is not None

        async def update_status(self, message_id: str, status: Any) -> bool:
            return False

    flaky = FlakyHistory()
    dedup = MessageDeduplicator()
    processor, calls = make_processor(flaky, bus, dedup=dedup)
    message = make_message(message_id="m-retry", content="!!! попытка")

    first = await processor.handle_message(message)
    assert first.status is CommandOutcomeStatus.REJECTED
    assert first.reason is CommandRejectionReason.INTERNAL_ERROR
    assert calls == []
    assert flaky.rows == {}
    assert dedup.is_duplicate("m-retry") is False
    errors = collector.of(ErrorOccurred)
    assert [(e.error_type, e.message) for e in errors] == [("RuntimeError", "history_record_failed")]

    flaky.fail = False
    second = await processor.handle_message(message)
    assert second.status is CommandOutcomeStatus.ACCEPTED
    assert len(calls) == 1
    assert flaky.rows["m-retry"][0] == "попытка"


async def test_sink_rejection_survives_history_delete_failure(bus: EventBus) -> None:
    class HistoryWithoutDelete:
        async def record(self, message_id: str, text: str, received_at: Any, status: Any) -> bool:
            return True

        async def delete(self, message_id: str) -> bool:
            raise RuntimeError("cannot delete")

        async def update_status(self, message_id: str, status: Any) -> bool:
            return False

    async def rejecting_sink(command: ParsedCommand, message: Any) -> CommandResult:
        return CommandResult.rejected(CommandRejectionReason.WRONG_CHANNEL)

    processor, _ = make_processor(HistoryWithoutDelete(), bus, sink=rejecting_sink)
    outcome = await processor.handle_message(make_message(message_id="m1", content="!!! раз"))
    assert outcome.status is CommandOutcomeStatus.REJECTED
    assert outcome.reason is CommandRejectionReason.WRONG_CHANNEL


async def test_unknown_command_from_custom_rules_is_rejected(
    history: HistoryRepository, bus: EventBus, collector: EventCollector
) -> None:
    class NeverRule:
        name = "never"

        def match(self, text: str) -> ParsedCommand | None:
            return None

    processor, calls = make_processor(history, bus, rules=(NeverRule(),))
    outcome = await processor.handle_message(make_message(message_id="m1", content="!!! что-то"))

    assert outcome.status is CommandOutcomeStatus.REJECTED
    assert outcome.reason is CommandRejectionReason.UNKNOWN_COMMAND
    assert calls == []
    assert await history.count() == 0
    assert collector.of(CommandRejected)[0].reason == "unknown_command"
