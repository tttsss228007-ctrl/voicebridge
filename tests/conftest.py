from __future__ import annotations

import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from voicebridge.core.event_bus import EventBus
from voicebridge.storage.database import Database
from voicebridge.storage.repositories import HistoryRepository, SettingsRepository


@pytest.fixture(autouse=True)
def _isolated_env(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Isolate tests from ambient VOICEBRIDGE_* / Discord env vars and the repo CWD.

    Opt-in ``live`` tests intentionally use the operator's real token/target IDs
    from the environment, so their ambient variables are preserved.
    """
    if request.node.get_closest_marker("live") is not None:
        monkeypatch.chdir(tmp_path)
        return
    for key in list(os.environ):
        upper = key.upper()
        if upper.startswith("VOICEBRIDGE_") or upper in {
            "DISCORD_USER_TOKEN",
            "DISCORD_BOT_TOKEN",
            "PORT",
        }:
            monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def bus() -> EventBus:
    return EventBus()


@pytest.fixture
async def database(tmp_path: Path) -> AsyncIterator[Database]:
    db = Database(tmp_path / "test.db")
    await db.connect()
    try:
        yield db
    finally:
        await db.close()


@pytest.fixture
async def history(database: Database) -> HistoryRepository:
    return HistoryRepository(database.session_factory)


@pytest.fixture
async def settings_repo(database: Database) -> SettingsRepository:
    return SettingsRepository(database.session_factory)


class EventCollector:
    """Collects every event published on the bus, in order."""

    def __init__(self) -> None:
        self.events: list[Any] = []
        self._unsubscribe: Any = None

    def register(self, bus: EventBus) -> "EventCollector":
        self._unsubscribe = bus.subscribe_all(self._handle)
        return self

    async def _handle(self, event: Any) -> None:
        self.events.append(event)

    def of(self, event_type: type[Any]) -> list[Any]:
        return [event for event in self.events if isinstance(event, event_type)]

    def names(self) -> list[str]:
        return [type(event).__name__ for event in self.events]

    def clear(self) -> None:
        self.events.clear()


@pytest.fixture
def collector(bus: EventBus) -> EventCollector:
    return EventCollector().register(bus)
