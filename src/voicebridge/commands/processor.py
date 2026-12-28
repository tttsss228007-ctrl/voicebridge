from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime

from voicebridge.commands.dedup import MessageDeduplicator
from voicebridge.commands.models import (
    CommandOutcome,
    CommandOutcomeStatus,
    CommandRejectionReason,
    CommandResult,
    ParsedCommand,
    ParseStatus,
)
from voicebridge.commands.parser import CommandParser
from voicebridge.core.event_bus import EventBus
from voicebridge.core.events import CommandReceived, CommandRejected, ErrorOccurred
from voicebridge.discord.interface import IncomingMessage
from voicebridge.queue.models import QueueItemStatus
from voicebridge.storage.repositories import HistoryRepository
from voicebridge.utils.time import utc_now

log = logging.getLogger(__name__)

CommandSink = Callable[[ParsedCommand, IncomingMessage], Awaitable[CommandResult]]


class CommandProcessor:
    """Applies author/prefix/normalization/length/dedup rules and forwards valid commands."""

    def __init__(
        self,
        *,
        target_user_id: str,
        parser: CommandParser,
        deduplicator: MessageDeduplicator,
        history: HistoryRepository,
        bus: EventBus,
        sink: CommandSink,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._target_user_id = target_user_id
        self._parser = parser
        self._dedup = deduplicator
        self._history = history
        self._bus = bus
        self._sink = sink
        self._clock = clock
        self._lock = asyncio.Lock()

    async def handle_message(self, message: IncomingMessage) -> CommandOutcome:
        if message.author_id != self._target_user_id:
            return CommandOutcome(CommandOutcomeStatus.IGNORED, CommandRejectionReason.NOT_TARGET)
        if message.author_is_bot:
            return CommandOutcome(CommandOutcomeStatus.IGNORED, CommandRejectionReason.FROM_BOT)
        if not self._parser.has_prefix(message.content):
            return CommandOutcome(CommandOutcomeStatus.IGNORED, CommandRejectionReason.NO_PREFIX)

        await self._bus.publish(
            CommandReceived(
                message_id=message.message_id,
                guild_id=message.guild_id,
                channel_id=message.channel_id,
                author_id=message.author_id,
                text_length=len(message.content),
            )
        )

        async with self._lock:
            parsed = self._parser.parse(message.content)
            if parsed.status is not ParseStatus.ACCEPTED or parsed.command is None:
                reason = parsed.reason or CommandRejectionReason.UNKNOWN_COMMAND
                await self._reject(message.message_id, reason)
                return CommandOutcome(CommandOutcomeStatus.REJECTED, reason)

            command = parsed.command
            if self._dedup.check_and_add(message.message_id):
                await self._reject(message.message_id, CommandRejectionReason.DUPLICATE)
                return CommandOutcome(CommandOutcomeStatus.REJECTED, CommandRejectionReason.DUPLICATE)

            try:
                created = await self._history.record(
                    message.message_id,
                    command.text,
                    self._clock(),
                    QueueItemStatus.PENDING,
                )
            except Exception as exc:  # noqa: BLE001 - storage outage must not crash the bot
                self._dedup.discard(message.message_id)
                await self._report_internal_error("history_record_failed", exc)
                await self._reject(message.message_id, CommandRejectionReason.INTERNAL_ERROR)
                return CommandOutcome(CommandOutcomeStatus.REJECTED, CommandRejectionReason.INTERNAL_ERROR)

            if not created:
                await self._reject(message.message_id, CommandRejectionReason.DUPLICATE)
                return CommandOutcome(CommandOutcomeStatus.REJECTED, CommandRejectionReason.DUPLICATE)

            try:
                result = await self._sink(command, message)
            except Exception as exc:  # noqa: BLE001
                log.exception("Command sink failed for message %s", message.message_id)
                await self._safe_delete_history(message.message_id)
                await self._report_internal_error("command_sink_failed", exc)
                await self._reject(message.message_id, CommandRejectionReason.INTERNAL_ERROR)
                return CommandOutcome(CommandOutcomeStatus.REJECTED, CommandRejectionReason.INTERNAL_ERROR)

            if not result.accepted:
                reason = result.reason or CommandRejectionReason.INTERNAL_ERROR
                await self._safe_delete_history(message.message_id)
                await self._reject(message.message_id, reason)
                return CommandOutcome(CommandOutcomeStatus.REJECTED, reason)

            return CommandOutcome(CommandOutcomeStatus.ACCEPTED, command=command)

    async def _reject(self, message_id: str, reason: CommandRejectionReason) -> None:
        await self._bus.publish(CommandRejected(message_id=message_id, reason=reason.value))

    async def _safe_delete_history(self, message_id: str) -> None:
        try:
            await self._history.delete(message_id)
        except Exception:  # noqa: BLE001
            log.exception("Failed to delete rejected history row %s", message_id)

    async def _report_internal_error(self, kind: str, exc: Exception) -> None:
        await self._bus.publish(
            ErrorOccurred(component="command_processor", error_type=type(exc).__name__, message=kind)
        )
