from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from voicebridge.queue.models import QueueItemStatus
from voicebridge.storage.models import MessageHistoryRow, SettingRow
from voicebridge.utils.time import ensure_utc, utc_now

log = logging.getLogger(__name__)

_STALE_STATUSES = (
    QueueItemStatus.PENDING.value,
    QueueItemStatus.PROCESSING.value,
    QueueItemStatus.PLAYING.value,
)


def _to_db_utc(value: datetime) -> datetime:
    return ensure_utc(value).replace(tzinfo=None)


def _from_db_utc(value: datetime) -> datetime:
    return ensure_utc(value)


@dataclass(frozen=True, slots=True)
class HistoryEntry:
    message_id: str
    text: str
    received_at: datetime
    status: QueueItemStatus


class SettingsRepository:
    """JSON key/value settings persisted in SQLite."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    async def set(self, key: str, value: object) -> None:
        payload = json.dumps(value, ensure_ascii=False)
        now = _to_db_utc(utc_now())
        stmt = (
            sqlite_insert(SettingRow)
            .values(key=key, value=payload, updated_at=now)
            .on_conflict_do_update(
                index_elements=[SettingRow.key],
                set_={"value": payload, "updated_at": now},
            )
        )
        async with self._sessions() as session:
            await session.execute(stmt)
            await session.commit()

    async def get(self, key: str, default: object = None) -> object:
        async with self._sessions() as session:
            row = await session.get(SettingRow, key)
        if row is None:
            return default
        try:
            return json.loads(row.value)
        except json.JSONDecodeError:
            log.warning("Settings key %s contains invalid JSON; using default", key)
            return default

    async def get_many(self, keys: Iterable[str]) -> dict[str, object]:
        key_list = list(keys)
        if not key_list:
            return {}
        async with self._sessions() as session:
            rows = (await session.scalars(select(SettingRow).where(SettingRow.key.in_(key_list)))).all()
        result: dict[str, object] = {}
        for row in rows:
            try:
                result[row.key] = json.loads(row.value)
            except json.JSONDecodeError:
                log.warning("Settings key %s contains invalid JSON; skipped", row.key)
        return result

    async def delete(self, key: str) -> bool:
        stmt = delete(SettingRow).where(SettingRow.key == key)
        async with self._sessions() as session:
            result = await session.execute(stmt)
            await session.commit()
        return bool(result.rowcount)


class HistoryRepository:
    """Temporary message history with unique message_id (persistent dedup)."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    async def record(
        self,
        message_id: str,
        text: str,
        received_at: datetime,
        status: QueueItemStatus = QueueItemStatus.PENDING,
    ) -> bool:
        """Insert a new history row. Returns False if the message_id already exists."""
        stmt = (
            sqlite_insert(MessageHistoryRow)
            .values(
                message_id=message_id,
                text=text,
                received_at=_to_db_utc(received_at),
                status=status.value,
            )
            .on_conflict_do_nothing(index_elements=[MessageHistoryRow.message_id])
        )
        async with self._sessions() as session:
            result = await session.execute(stmt)
            await session.commit()
        return bool(result.rowcount)

    async def update_status(self, message_id: str, status: QueueItemStatus) -> bool:
        stmt = (
            update(MessageHistoryRow)
            .where(MessageHistoryRow.message_id == message_id)
            .values(status=status.value)
        )
        async with self._sessions() as session:
            result = await session.execute(stmt)
            await session.commit()
        return bool(result.rowcount)

    async def get(self, message_id: str) -> HistoryEntry | None:
        async with self._sessions() as session:
            row = await session.get(MessageHistoryRow, message_id)
        return self._to_entry(row) if row is not None else None

    async def delete(self, message_id: str) -> bool:
        stmt = delete(MessageHistoryRow).where(MessageHistoryRow.message_id == message_id)
        async with self._sessions() as session:
            result = await session.execute(stmt)
            await session.commit()
        return bool(result.rowcount)

    async def list_recent(self, limit: int = 100) -> list[HistoryEntry]:
        stmt = (
            select(MessageHistoryRow)
            .order_by(MessageHistoryRow.received_at.desc(), MessageHistoryRow.message_id.desc())
            .limit(limit)
        )
        async with self._sessions() as session:
            rows = (await session.scalars(stmt)).all()
        return [self._to_entry(row) for row in rows]

    async def count(self) -> int:
        from sqlalchemy import func

        async with self._sessions() as session:
            value = await session.scalar(select(func.count()).select_from(MessageHistoryRow))
        return int(value or 0)

    async def cleanup_older_than(self, cutoff: datetime) -> int:
        stmt = delete(MessageHistoryRow).where(MessageHistoryRow.received_at < _to_db_utc(cutoff))
        async with self._sessions() as session:
            result = await session.execute(stmt)
            await session.commit()
        return int(result.rowcount or 0)

    async def mark_stale_as_cancelled(self) -> int:
        stmt = (
            update(MessageHistoryRow)
            .where(MessageHistoryRow.status.in_(_STALE_STATUSES))
            .values(status=QueueItemStatus.CANCELLED.value)
        )
        async with self._sessions() as session:
            result = await session.execute(stmt)
            await session.commit()
        return int(result.rowcount or 0)

    @staticmethod
    def _to_entry(row: MessageHistoryRow) -> HistoryEntry:
        return HistoryEntry(
            message_id=row.message_id,
            text=row.text,
            received_at=_from_db_utc(row.received_at),
            status=QueueItemStatus(row.status),
        )
