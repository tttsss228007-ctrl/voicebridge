from __future__ import annotations

import inspect
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable
from typing import TypeVar

from voicebridge.core.events import Event

log = logging.getLogger(__name__)

E = TypeVar("E", bound=Event)
Handler = Callable[[Event], Awaitable[None] | None]


class EventBus:
    """In-process pub/sub. Failing subscribers never break the publisher."""

    def __init__(self) -> None:
        self._by_type: dict[type[Event], list[Handler]] = defaultdict(list)
        self._any: list[Handler] = []

    def subscribe(self, event_type: type[E], handler: Callable[[E], Awaitable[None] | None]) -> Callable[[], None]:
        handlers = self._by_type[event_type]

        def wrapped(event: Event) -> Awaitable[None] | None:
            return handler(event)  # type: ignore[arg-type]

        handlers.append(wrapped)

        def unsubscribe() -> None:
            try:
                handlers.remove(wrapped)
            except ValueError:
                pass

        return unsubscribe

    def subscribe_all(self, handler: Callable[[Event], Awaitable[None] | None]) -> Callable[[], None]:
        self._any.append(handler)

        def unsubscribe() -> None:
            try:
                self._any.remove(handler)
            except ValueError:
                pass

        return unsubscribe

    async def publish(self, event: Event) -> None:
        handlers = [*self._by_type.get(type(event), ()), *self._any]
        for handler in list(handlers):
            try:
                result = handler(event)
                if inspect.isawaitable(result):
                    await result
            except Exception:  # noqa: BLE001 - subscriber isolation
                log.exception("Event handler failed for %s", type(event).__name__)
