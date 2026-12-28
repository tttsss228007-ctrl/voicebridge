from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Awaitable, Callable
from typing import Any

from voicebridge.config.settings import AppSettings
from voicebridge.discord.interface import IncomingMessage
from voicebridge.utils.time import utc_now


async def wait_until(
    predicate: Callable[[], Any],
    *,
    timeout: float = 3.0,
    interval: float = 0.005,
    message: str = "condition",
) -> None:
    """Poll a sync/async predicate until it is truthy or fail after timeout."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        result = predicate()
        if inspect.isawaitable(result):
            result = await result
        if result:
            return
        if loop.time() >= deadline:
            raise AssertionError(f"Timed out waiting for {message}")
        await asyncio.sleep(interval)


async def settle(delay: float = 0.02) -> None:
    """Give background tasks a chance to run (used to assert that nothing happens)."""
    await asyncio.sleep(delay)


def make_settings(tmp_path: Any, **overrides: Any) -> AppSettings:
    """Build AppSettings with fast timings and temp paths.

    Section overrides are passed as nested dicts, e.g. session={"initial_delay_ms": 0}.
    """
    data: dict[str, Any] = {
        "discord": {"adapter": "mock", "target_user_id": "100"},
        "tts": {"engine": "mock"},
        "queue": {"max_size": 5, "max_message_length": 50},
        "session": {
            "initial_delay_ms": 0,
            "connect_max_retries": 2,
            "reconnect_backoff_ms": 10,
            "error_cooldown_ms": 30,
        },
        "storage": {
            "database_path": str(tmp_path / "voicebridge.db"),
            "temp_dir": str(tmp_path / "tmp"),
            "cleanup_interval_s": 3600,
        },
        "api": {"enabled": False},
        "logging": {"level": "INFO", "format": "json"},
        "health": {
            "heartbeat_file": str(tmp_path / "heartbeat"),
            "heartbeat_interval_s": 0.5,
            "heartbeat_max_age_s": 5,
        },
    }
    for section, values in overrides.items():
        if isinstance(values, dict) and isinstance(data.get(section), dict):
            data[section].update(values)
        else:
            data[section] = values
    return AppSettings(**data)


def timestamp() -> float:
    return time.monotonic()


def make_message(
    *,
    message_id: str = "m-1",
    content: str = "!!! привет",
    author_id: str = "100",
    guild_id: str | None = "guild-1",
    channel_id: str = "channel-1",
    author_is_bot: bool = False,
    created_at: Any = None,
) -> IncomingMessage:
    return IncomingMessage(
        message_id=message_id,
        guild_id=guild_id,
        channel_id=channel_id,
        author_id=author_id,
        author_is_bot=author_is_bot,
        content=content,
        created_at=created_at or utc_now(),
    )
