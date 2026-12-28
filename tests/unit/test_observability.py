from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
import time
from dataclasses import fields
from pathlib import Path
from typing import Any

import pytest
import structlog

from voicebridge import __version__
from voicebridge.core.event_bus import EventBus
from voicebridge.core.events import (
    CommandReceived,
    CommandRejected,
    ErrorOccurred,
    Event,
    HistoryCleaned,
    QueueItemAdded,
    QueueItemCancelIgnored,
    QueueItemCancelled,
    QueueItemCompleted,
    QueueItemFailed,
    ReconnectScheduled,
    ServiceStarted,
    ServiceStopping,
    StateChanged,
    TargetDetected,
    TargetLeft,
    TTSGenerationCompleted,
    TTSGenerationFailed,
    TTSGenerationStarted,
    VoiceSessionEnded,
    VoiceSessionStarted,
)
from voicebridge.core.heartbeat import Heartbeat
from voicebridge.core.state_machine import State
from voicebridge.healthcheck import check_heartbeat_file, main
from voicebridge.logging.event_logger import EVENT_LOG_NAMES, EventLogger
from voicebridge.logging.setup import configure_logging


def _all_event_types() -> set[type[Event]]:
    found: set[type[Event]] = set()
    stack = list(Event.__subclasses__())
    while stack:
        cls = stack.pop()
        found.add(cls)
        stack.extend(cls.__subclasses__())
    return found


def _sample_events() -> list[Event]:
    return [
        ServiceStarted(version=__version__),
        ServiceStopping(reason="shutdown"),
        StateChanged(previous=State.STARTING, current=State.IDLE, reason="initialized"),
        TargetDetected(user_id="100", guild_id="g", channel_id="c"),
        TargetLeft(user_id="100", guild_id=None, channel_id=None),
        CommandReceived(
            message_id="m1", guild_id="g", channel_id="c", author_id="100", text_length=12
        ),
        CommandRejected(message_id="m1", reason="too_long"),
        VoiceSessionStarted(session_id=1, guild_id="g", channel_id="c"),
        VoiceSessionEnded(session_id=1, reason="target_left_voice", duration_ms=1500),
        TTSGenerationStarted(job_id="1-1", session_id=1, engine="piper"),
        TTSGenerationCompleted(job_id="1-1", session_id=1, engine="piper", duration_ms=120),
        TTSGenerationFailed(job_id="1-1", session_id=1, engine="piper", error_type="TIMEOUT"),
        QueueItemAdded(item_id="1-1", message_id="m1", session_id=1, queue_size=1),
        QueueItemCancelled(
            item_id="1-1", message_id="m1", session_id=1, reason="message_deleted"
        ),
        QueueItemCompleted(item_id="1-1", message_id="m1", session_id=1),
        QueueItemFailed(
            item_id="1-1", message_id="m1", session_id=1, error_type="SYNTHESIS_FAILED"
        ),
        QueueItemCancelIgnored(
            item_id="1-1", message_id="m1", session_id=1, reason="already_playing"
        ),
        ReconnectScheduled(session_id=1, attempt=1, delay_ms=1000, reason="ConnectionError"),
        ErrorOccurred(
            component="session_manager", error_type="ConnectionError", message="connect_failed"
        ),
        HistoryCleaned(removed=4),
    ]


def test_every_event_type_has_a_log_name() -> None:
    event_types = _all_event_types()
    assert set(EVENT_LOG_NAMES) == event_types
    assert len(set(EVENT_LOG_NAMES.values())) == len(EVENT_LOG_NAMES)


def test_events_never_expose_message_text_or_secrets() -> None:
    forbidden = {"text", "content", "token", "secret", "user_token", "bot_token", "password"}
    for event_type in _all_event_types():
        names = {field.name for field in fields(event_type)}  # type: ignore[arg-type]
        assert not (names & forbidden), event_type


class _RecordingLogger:
    def __init__(self) -> None:
        self.records: list[tuple[str, dict[str, Any]]] = []

    def info(self, event: str, **kwargs: Any) -> None:
        self.records.append((event, kwargs))


async def test_event_logger_emits_one_named_record_per_event(bus: EventBus) -> None:
    fake = _RecordingLogger()
    EventLogger(fake, service="voicebridge").register(bus)
    samples = _sample_events()

    for event in samples:
        await bus.publish(event)

    expected_names = [EVENT_LOG_NAMES[type(event)] for event in samples]
    assert [name for name, _ in fake.records] == expected_names
    assert all(kwargs["service"] == "voicebridge" for _, kwargs in fake.records)

    by_name = {name: kwargs for name, kwargs in fake.records}
    state = by_name["STATE_CHANGED"]
    assert state["previous"] == "STARTING"
    assert state["current"] == "IDLE"
    assert state["reason"] == "initialized"

    assert "voice" not in by_name["TTS_GENERATION_STARTED"]  # None fields are omitted
    left = by_name["TARGET_LEFT"]
    assert left["user_id"] == "100"
    assert "guild_id" not in left and "channel_id" not in left

    received = by_name["COMMAND_RECEIVED"]
    assert received["text_length"] == 12
    assert "text" not in received and "content" not in received
    assert "m1" in received["message_id"]


async def test_event_logger_truncates_error_message(bus: EventBus) -> None:
    fake = _RecordingLogger()
    EventLogger(fake).register(bus)
    await bus.publish(ErrorOccurred(component="x", error_type="E", message="о" * 500))
    assert len(fake.records[0][1]["message"]) == 200


async def test_event_logger_ignores_base_event(bus: EventBus) -> None:
    fake = _RecordingLogger()
    logger = EventLogger(fake)
    logger.register(bus)
    await bus.publish(Event())
    assert fake.records == []


def test_configure_logging_json_output(capsys: pytest.CaptureFixture[str]) -> None:
    root = logging.getLogger()
    old_handlers = list(root.handlers)
    old_level = root.level
    structlog.reset_defaults()
    try:
        configure_logging("INFO", "json")
        structlog.get_logger("voicebridge.test.json").info("HELLO_EVENT", foo="bar", число=3)
        logging.getLogger("voicebridge.test.stdlib").warning("plain stdlib %s", "message")
        # Below the configured level: must not be emitted.
        structlog.get_logger("voicebridge.test.json").debug("HIDDEN_DEBUG")
        lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    finally:
        structlog.reset_defaults()
        for handler in list(root.handlers):
            root.removeHandler(handler)
        for handler in old_handlers:
            root.addHandler(handler)
        root.setLevel(old_level)

    records = [json.loads(line) for line in lines]
    assert [record["event"] for record in records] == ["HELLO_EVENT", "plain stdlib message"]
    assert records[0]["foo"] == "bar"
    assert records[0]["число"] == 3
    assert records[0]["level"] == "info"
    assert records[0]["timestamp"].endswith("Z")
    assert records[1]["level"] == "warning"


def test_configure_logging_console_output_and_level_fallback(
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = logging.getLogger()
    old_handlers = list(root.handlers)
    old_level = root.level
    structlog.reset_defaults()
    try:
        configure_logging("LOUD", "console")  # unknown level falls back to INFO
        assert root.level == logging.INFO
        structlog.get_logger("voicebridge.test.console").info("CONSOLE_EVENT", answer=42)
        out = capsys.readouterr().out
    finally:
        structlog.reset_defaults()
        for handler in list(root.handlers):
            root.removeHandler(handler)
        for handler in old_handlers:
            root.addHandler(handler)
        root.setLevel(old_level)

    assert "CONSOLE_EVENT" in out
    assert "answer=42" in out


async def test_heartbeat_writes_periodically_and_removes_file(tmp_path: Path) -> None:
    path = tmp_path / "nested" / ".heartbeat"
    heartbeat = Heartbeat(path, interval_s=0.02)
    assert not heartbeat.is_running

    await heartbeat.start()
    await heartbeat.start()  # idempotent
    try:
        assert heartbeat.is_running
        assert path.is_file()
        first = float(path.read_text(encoding="utf-8"))
        assert abs(first - time.time()) < 5
        await asyncio.sleep(0.12)
        second = float(path.read_text(encoding="utf-8"))
    finally:
        await heartbeat.stop()

    assert second > first
    assert not heartbeat.is_running
    assert not path.exists()
    assert list(path.parent.iterdir()) == []
    await heartbeat.stop()  # idempotent


def test_heartbeat_write_is_atomic_and_leaves_no_tmp(tmp_path: Path) -> None:
    path = tmp_path / ".heartbeat"
    heartbeat = Heartbeat(path, interval_s=10)
    heartbeat.write()
    heartbeat.write()
    assert path.is_file()
    assert [entry.name for entry in tmp_path.iterdir()] == [".heartbeat"]
    assert abs(float(path.read_text(encoding="utf-8")) - time.time()) < 5


def test_check_heartbeat_file_missing_and_corrupted(tmp_path: Path) -> None:
    ok, message = check_heartbeat_file(tmp_path / "absent", 30.0)
    assert not ok and "not found" in message

    broken = tmp_path / "broken"
    broken.write_text("not-a-number", encoding="utf-8")
    ok, message = check_heartbeat_file(broken, 30.0)
    assert not ok and "corrupted" in message


def test_check_heartbeat_file_ok_stale_future_and_boundaries(tmp_path: Path) -> None:
    path = tmp_path / "hb"
    now = 1_000_000.0

    path.write_text(f"{now - 5:.6f}", encoding="utf-8")
    ok, message = check_heartbeat_file(path, 30.0, now=now)
    assert ok and "5.0s old" in message

    path.write_text(f"{now - 30:.6f}", encoding="utf-8")
    ok, _ = check_heartbeat_file(path, 30.0, now=now)  # exactly at the limit is still fresh
    assert ok

    path.write_text(f"{now - 31:.6f}", encoding="utf-8")
    ok, message = check_heartbeat_file(path, 30.0, now=now)
    assert not ok and "stale" in message

    path.write_text(f"{now + 31:.6f}", encoding="utf-8")
    ok, message = check_heartbeat_file(path, 30.0, now=now)
    assert not ok and "future" in message


def test_healthcheck_main_exit_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / ".heartbeat"
    path.write_text(f"{time.time():.6f}", encoding="utf-8")
    monkeypatch.setenv("VOICEBRIDGE_HEARTBEAT_FILE", str(path))
    monkeypatch.setenv("VOICEBRIDGE_HEARTBEAT_MAX_AGE_S", "30")

    assert main() == 0
    captured = capsys.readouterr()
    assert "heartbeat ok" in captured.out
    assert captured.err == ""

    path.write_text(f"{time.time() - 100:.6f}", encoding="utf-8")
    assert main() == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "stale" in captured.err

    monkeypatch.setenv("VOICEBRIDGE_HEARTBEAT_MAX_AGE_S", "abc")
    assert main() == 2
    assert "invalid" in capsys.readouterr().err


def test_healthcheck_module_runs_as_subprocess(tmp_path: Path) -> None:
    path = tmp_path / ".heartbeat"
    path.write_text(f"{time.time():.6f}", encoding="utf-8")
    env = {
        **os.environ,
        "VOICEBRIDGE_HEARTBEAT_FILE": str(path),
        "VOICEBRIDGE_HEARTBEAT_MAX_AGE_S": "30",
    }
    proc = subprocess.run(
        [sys.executable, "-m", "voicebridge.healthcheck"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert "heartbeat ok" in proc.stdout

    path.unlink()
    proc = subprocess.run(
        [sys.executable, "-m", "voicebridge.healthcheck"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 1
    assert "not found" in proc.stderr
