from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import text

from tests.conftest import EventCollector
from tests.helpers import wait_until
from voicebridge.core.event_bus import EventBus
from voicebridge.core.events import HistoryCleaned
from voicebridge.queue.models import QueueItemStatus
from voicebridge.storage.cleanup import HistoryCleaner
from voicebridge.storage.database import Database
from voicebridge.storage.models import SettingRow
from voicebridge.storage.repositories import HistoryRepository, SettingsRepository
from voicebridge.utils.time import utc_now


async def test_database_connect_creates_file_parents_and_pragmas(tmp_path: Path) -> None:
    db_path = tmp_path / "nested" / "dir" / "voicebridge.db"
    db = Database(db_path)
    await db.connect()
    try:
        assert db_path.is_file()
        async with db.engine.connect() as conn:
            mode = await conn.scalar(text("PRAGMA journal_mode"))
            fk = await conn.scalar(text("PRAGMA foreign_keys"))
            busy = await conn.scalar(text("PRAGMA busy_timeout"))
        assert str(mode).lower() == "wal"
        assert fk == 1
        assert busy == 5000
    finally:
        await db.close()


async def test_history_record_is_unique_by_message_id(history: HistoryRepository) -> None:
    received = datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)
    assert await history.record("m1", "Привет", received) is True
    assert await history.record("m1", "Другой текст", received) is False

    assert await history.count() == 1
    entry = await history.get("m1")
    assert entry is not None
    assert entry.message_id == "m1"
    assert entry.text == "Привет"
    assert entry.status is QueueItemStatus.PENDING
    assert entry.received_at == received
    assert entry.received_at.tzinfo is not None


async def test_history_naive_datetime_is_treated_as_utc(history: HistoryRepository) -> None:
    naive = datetime(2026, 5, 1, 12, 0)
    await history.record("m1", "текст", naive)
    entry = await history.get("m1")
    assert entry is not None
    assert entry.received_at == naive.replace(tzinfo=timezone.utc)


async def test_history_update_status_delete_and_missing_rows(history: HistoryRepository) -> None:
    assert await history.get("missing") is None
    assert await history.delete("missing") is False
    assert await history.update_status("missing", QueueItemStatus.FAILED) is False

    await history.record("m1", "текст", utc_now())
    assert await history.update_status("m1", QueueItemStatus.COMPLETED) is True
    entry = await history.get("m1")
    assert entry is not None and entry.status is QueueItemStatus.COMPLETED
    assert await history.delete("m1") is True
    assert await history.count() == 0


async def test_history_list_recent_orders_newest_first_and_honours_limit(
    history: HistoryRepository,
) -> None:
    base = datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)
    for index in range(5):
        await history.record(f"m{index}", f"text {index}", base + timedelta(minutes=index))

    recent = await history.list_recent(limit=3)
    assert [entry.message_id for entry in recent] == ["m4", "m3", "m2"]
    all_entries = await history.list_recent(limit=10)
    assert len(all_entries) == 5


async def test_history_cleanup_older_than(history: HistoryRepository) -> None:
    now = datetime(2026, 5, 2, 12, 0, tzinfo=timezone.utc)
    await history.record("old-1", "old", now - timedelta(hours=25))
    await history.record("old-2", "old", now - timedelta(hours=24, seconds=1))
    await history.record("fresh", "new", now - timedelta(hours=23, minutes=59))
    await history.record("exact", "edge", now - timedelta(hours=24))

    removed = await history.cleanup_older_than(now - timedelta(hours=24))

    assert removed == 2
    remaining = {entry.message_id for entry in await history.list_recent(10)}
    assert remaining == {"fresh", "exact"}


async def test_history_mark_stale_as_cancelled(history: HistoryRepository) -> None:
    now = utc_now()
    statuses = [
        ("p", QueueItemStatus.PENDING),
        ("pr", QueueItemStatus.PROCESSING),
        ("pl", QueueItemStatus.PLAYING),
        ("c", QueueItemStatus.COMPLETED),
        ("f", QueueItemStatus.FAILED),
        ("x", QueueItemStatus.CANCELLED),
    ]
    for message_id, status in statuses:
        await history.record(message_id, "t", now, status)

    changed = await history.mark_stale_as_cancelled()

    assert changed == 3
    expected = {
        "p": QueueItemStatus.CANCELLED,
        "pr": QueueItemStatus.CANCELLED,
        "pl": QueueItemStatus.CANCELLED,
        "c": QueueItemStatus.COMPLETED,
        "f": QueueItemStatus.FAILED,
        "x": QueueItemStatus.CANCELLED,
    }
    for message_id, expected_status in expected.items():
        entry = await history.get(message_id)
        assert entry is not None
        assert entry.status is expected_status, message_id
    # Second run is a no-op.
    assert await history.mark_stale_as_cancelled() == 0


async def test_settings_repository_roundtrip_and_overwrite(
    settings_repo: SettingsRepository,
) -> None:
    assert await settings_repo.get("missing") is None
    assert await settings_repo.get("missing", "fallback") == "fallback"

    await settings_repo.set("tts.voice", "ru_RU-denis-medium")
    await settings_repo.set("tts.speed", 1.25)
    await settings_repo.set("tts.options", {"stability": 0.5, "nested": [1, 2, 3], "ok": True})
    await settings_repo.set("tts.voice", "ru_RU-dmitri-medium")  # upsert

    assert await settings_repo.get("tts.voice") == "ru_RU-dmitri-medium"
    assert await settings_repo.get("tts.speed") == 1.25
    assert await settings_repo.get("tts.options") == {
        "stability": 0.5,
        "nested": [1, 2, 3],
        "ok": True,
    }
    assert await settings_repo.get_many(["tts.voice", "tts.speed", "absent"]) == {
        "tts.voice": "ru_RU-dmitri-medium",
        "tts.speed": 1.25,
    }
    assert await settings_repo.get_many([]) == {}
    assert await settings_repo.delete("tts.voice") is True
    assert await settings_repo.delete("tts.voice") is False
    assert await settings_repo.get("tts.voice") is None


async def test_settings_repository_tolerates_corrupted_json(
    database: Database, settings_repo: SettingsRepository
) -> None:
    async with database.session_factory() as session:
        session.add(SettingRow(key="broken", value="{not json", updated_at=utc_now()))
        await session.commit()
    await settings_repo.set("good", 1)

    assert await settings_repo.get("broken", "fallback") == "fallback"
    assert "broken" not in await settings_repo.get_many(["broken", "good"])
    assert await settings_repo.get_many(["good"]) == {"good": 1}


async def test_settings_and_history_persist_across_reconnect(tmp_path: Path) -> None:
    db_path = tmp_path / "persist.db"
    first = Database(db_path)
    await first.connect()
    await SettingsRepository(first.session_factory).set("tts.voice", "ru_RU-dmitri-medium")
    await SettingsRepository(first.session_factory).set("tts.speed", 1.4)
    await HistoryRepository(first.session_factory).record("m1", "привет", utc_now())
    await first.close()

    second = Database(db_path)
    await second.connect()
    try:
        settings = SettingsRepository(second.session_factory)
        history = HistoryRepository(second.session_factory)
        assert await settings.get("tts.voice") == "ru_RU-dmitri-medium"
        assert await settings.get("tts.speed") == 1.4
        entry = await history.get("m1")
        assert entry is not None and entry.text == "привет"
    finally:
        await second.close()


async def test_cleaner_run_once_removes_old_rows_and_publishes_event(
    history: HistoryRepository, bus: EventBus, collector: EventCollector
) -> None:
    now = utc_now()
    await history.record("old", "old", now - timedelta(hours=30))
    await history.record("fresh", "fresh", now - timedelta(hours=2))
    cleaner = HistoryCleaner(history, retention_hours=24, interval_s=3600, bus=bus)

    removed = await cleaner.run_once()

    assert removed == 1
    assert [event.removed for event in collector.of(HistoryCleaned)] == [1]
    assert await history.get("old") is None
    assert await history.get("fresh") is not None

    assert await cleaner.run_once() == 0
    assert len(collector.of(HistoryCleaned)) == 1


async def test_cleaner_periodic_run_repeats_and_survives_errors(
    history: HistoryRepository, bus: EventBus, collector: EventCollector
) -> None:
    class FlakyHistory:
        def __init__(self, inner: HistoryRepository) -> None:
            self.inner = inner
            self.calls = 0

        async def cleanup_older_than(self, cutoff: datetime) -> int:
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("database is locked")
            return await self.inner.cleanup_older_than(cutoff)

    flaky: Any = FlakyHistory(history)
    cleaner = HistoryCleaner(flaky, retention_hours=24, interval_s=0.02, bus=bus)
    old_time = utc_now() - timedelta(hours=48)
    await history.record("old-1", "old", old_time)
    stop_event = asyncio.Event()

    async def no_rows() -> bool:
        return await history.count() == 0

    task = asyncio.create_task(cleaner.run(stop_event))
    try:
        await wait_until(lambda: flaky.calls >= 2, message="cleaner retry after error")
        await wait_until(no_rows, message="old row removed")
        assert [event.removed for event in collector.of(HistoryCleaned)] == [1]

        # A row that becomes old later is removed by a subsequent iteration.
        await history.record("old-2", "old", old_time)
        await wait_until(no_rows, message="second cleanup")
        assert [event.removed for event in collector.of(HistoryCleaned)] == [1, 1]
    finally:
        stop_event.set()
        await asyncio.wait_for(task, timeout=2.0)
