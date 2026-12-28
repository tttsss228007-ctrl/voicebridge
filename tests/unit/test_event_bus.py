from __future__ import annotations

from voicebridge.core.event_bus import EventBus
from voicebridge.core.events import HistoryCleaned, ServiceStarted, ServiceStopping


async def test_publish_delivers_only_to_matching_type_handlers(bus: EventBus) -> None:
    started: list[int] = []
    stopped: list[str] = []
    everything: list[str] = []

    bus.subscribe(ServiceStarted, lambda event: started.append(1))
    bus.subscribe(ServiceStopping, lambda event: stopped.append(event.reason))
    bus.subscribe_all(lambda event: everything.append(type(event).__name__))

    await bus.publish(ServiceStarted(version="1.0"))
    await bus.publish(ServiceStopping(reason="shutdown"))

    assert started == [1]
    assert stopped == ["shutdown"]
    assert everything == ["ServiceStarted", "ServiceStopping"]


async def test_handlers_are_called_in_registration_order(bus: EventBus) -> None:
    order: list[str] = []

    async def first(_event: ServiceStarted) -> None:
        order.append("first")

    async def second(_event: ServiceStarted) -> None:
        order.append("second")

    bus.subscribe(ServiceStarted, first)
    bus.subscribe(ServiceStarted, second)
    bus.subscribe_all(lambda _event: order.append("all"))

    await bus.publish(ServiceStarted(version="1"))

    assert order == ["first", "second", "all"]


async def test_failing_handler_does_not_break_others(bus: EventBus) -> None:
    received: list[int] = []

    async def broken(_event: HistoryCleaned) -> None:
        raise RuntimeError("subscriber boom")

    bus.subscribe(HistoryCleaned, broken)
    bus.subscribe(HistoryCleaned, lambda event: received.append(event.removed))

    await bus.publish(HistoryCleaned(removed=3))

    assert received == [3]


async def test_unsubscribe_stops_delivery(bus: EventBus) -> None:
    seen: list[int] = []
    unsubscribe = bus.subscribe(HistoryCleaned, lambda event: seen.append(event.removed))
    unsubscribe()
    unsubscribe()  # idempotent

    seen_all: list[int] = []
    stop_all = bus.subscribe_all(lambda event: seen_all.append(event.removed))
    await bus.publish(HistoryCleaned(removed=1))
    stop_all()
    stop_all()
    await bus.publish(HistoryCleaned(removed=2))

    assert seen == []
    assert seen_all == [1]


async def test_publish_without_handlers_is_noop(bus: EventBus) -> None:
    await bus.publish(ServiceStarted(version="1"))
