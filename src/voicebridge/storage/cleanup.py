from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta

from voicebridge.core.event_bus import EventBus
from voicebridge.core.events import HistoryCleaned
from voicebridge.storage.repositories import HistoryRepository
from voicebridge.utils.time import utc_now

log = logging.getLogger(__name__)


class HistoryCleaner:
    """Deletes message history older than the retention window (startup + periodic)."""

    def __init__(
        self,
        history: HistoryRepository,
        *,
        retention_hours: int,
        interval_s: float,
        bus: EventBus,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._history = history
        self._retention_hours = retention_hours
        self._interval_s = interval_s
        self._bus = bus
        self._clock = clock

    async def run_once(self) -> int:
        cutoff = self._clock() - timedelta(hours=self._retention_hours)
        removed = await self._history.cleanup_older_than(cutoff)
        if removed:
            await self._bus.publish(HistoryCleaned(removed=removed))
        return removed

    async def run(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            try:
                await self.run_once()
            except Exception:  # noqa: BLE001 - cleanup loop must survive transient DB errors
                log.exception("History cleanup failed")
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=self._interval_s)
            except TimeoutError:
                continue
