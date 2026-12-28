from __future__ import annotations

import asyncio
import builtins
import os
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.helpers import settle, wait_until
from tests.selfbot_fakes import (
    FakeAudioSource,
    FakeChannel,
    FakeClient,
    FakeEvents,
    FakeGuild,
    FakeVoiceClient,
    make_message,
    make_voice_member,
    make_voice_side,
)
from voicebridge.discord.interface import (
    AdapterNotAvailableError,
    AudioPlaybackError,
    IncomingMessage,
    VoiceState,
)
from voicebridge.discord.selfbot import SelfbotDiscordAdapter

TOKEN = "user-token-SECRET-value"
GUILD_ID = 777
CHANNEL_ID = 555
CHANNEL_ID_2 = 666
TARGET_ID = 100
SELF_ID = 999
REPO_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT = object()


@dataclass
class Harness:
    adapter: SelfbotDiscordAdapter
    client: FakeClient
    events: FakeEvents
    sources: list[FakeAudioSource] = field(default_factory=list)


def _default_source_factory(store: list[FakeAudioSource]) -> Callable[[Path], FakeAudioSource]:
    def _factory(path: Path) -> FakeAudioSource:
        source = FakeAudioSource(path)
        store.append(source)
        return source

    return _factory


@pytest.fixture
async def make_adapter() -> AsyncIterator[Callable[..., Any]]:
    created: list[SelfbotDiscordAdapter] = []

    async def _make(
        *,
        client: FakeClient | None = None,
        start: bool = True,
        target_user_id: str | None = None,
        audio_source_factory: Any = _DEFAULT,
        **kwargs: Any,
    ) -> Harness:
        fake_client = client if client is not None else FakeClient(user_id=SELF_ID)
        events = FakeEvents()
        sources: list[FakeAudioSource] = []
        factory = (
            _default_source_factory(sources)
            if audio_source_factory is _DEFAULT
            else audio_source_factory
        )
        params: dict[str, Any] = {
            "token": TOKEN,
            "target_user_id": target_user_id,
            "connect_timeout_s": 5.0,
            "leave_timeout_s": 1.0,
            "ready_timeout_s": 2.0,
            "ffmpeg_executable": "/usr/bin/ffmpeg",
            "client_factory": lambda: fake_client,
            "audio_source_factory": factory,
            "close_timeout_s": 0.5,
        }
        params.update(kwargs)
        adapter = SelfbotDiscordAdapter(**params)
        adapter.bind_events(events)
        created.append(adapter)
        if start:
            await adapter.start()
        return Harness(adapter=adapter, client=fake_client, events=events, sources=sources)

    try:
        yield _make
    finally:
        for adapter in created:
            await adapter.close()


def _audio_file(tmp_path: Path, name: str = "audio.wav") -> Path:
    path = tmp_path / name
    path.write_bytes(b"RIFFfake-wav")
    return path


def _own_leave_event() -> tuple[Any, Any, Any]:
    return (
        make_voice_member(SELF_ID, guild_id=GUILD_ID),
        make_voice_side(CHANNEL_ID),
        make_voice_side(None),
    )


# ---- constructor / lazy import ---------------------------------------------
def test_constructor_validates_and_normalizes_arguments() -> None:
    with pytest.raises(ValueError, match="token"):
        SelfbotDiscordAdapter(token="   ")
    with pytest.raises(ValueError, match="token"):
        SelfbotDiscordAdapter(token=None)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="target_user_id"):
        SelfbotDiscordAdapter(token=TOKEN, target_user_id="not-a-snowflake")
    with pytest.raises(ValueError, match="target_user_id"):
        SelfbotDiscordAdapter(token=TOKEN, target_user_id=" 12x ")
    for field_name in ("connect_timeout_s", "leave_timeout_s", "ready_timeout_s"):
        with pytest.raises(ValueError, match="timeouts"):
            SelfbotDiscordAdapter(token=TOKEN, **{field_name: 0})
    with pytest.raises(ValueError, match="ffmpeg"):
        SelfbotDiscordAdapter(token=TOKEN, ffmpeg_executable="  ")

    adapter = SelfbotDiscordAdapter(
        token=f"  {TOKEN}  ",
        target_user_id=f" {TARGET_ID} ",
        ffmpeg_executable="  /usr/bin/ffmpeg  ",
    )
    assert adapter._token == TOKEN
    assert adapter._target_user_id == str(TARGET_ID)
    assert adapter._ffmpeg_executable == "/usr/bin/ffmpeg"
    assert adapter.is_voice_connected is False
    assert TOKEN not in repr(adapter)


def test_importing_selfbot_module_does_not_import_discord() -> None:
    code = (
        "import builtins, sys\n"
        "real_import = builtins.__import__\n"
        "def blocked(name, *args, **kwargs):\n"
        "    if name == 'discord' or name.startswith('discord.'):\n"
        "        raise ImportError('discord blocked')\n"
        "    return real_import(name, *args, **kwargs)\n"
        "builtins.__import__ = blocked\n"
        "import voicebridge.discord.selfbot as module\n"
        "assert module.SelfbotDiscordAdapter is not None\n"
        "assert 'discord' not in sys.modules\n"
        "print('ok')\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONIOENCODING"] = "utf-8"
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


async def test_start_without_discord_installed_raises_adapter_not_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_import = builtins.__import__

    def blocked(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "discord" or name.startswith("discord."):
            raise ImportError("No module named 'discord'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", blocked)
    adapter = SelfbotDiscordAdapter(token=TOKEN)
    adapter.bind_events(FakeEvents())
    with pytest.raises(AdapterNotAvailableError, match="selfbot"):
        await adapter.start()
    assert adapter._started is False
    assert adapter._client is None
    assert adapter._client_task is None
    await adapter.close()


async def test_start_without_discord_and_without_source_factory_fails_play_audio(
    make_adapter: Callable[..., Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = await make_adapter(audio_source_factory=None)
    h.client.add_voice_channel(GUILD_ID, CHANNEL_ID)
    await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))
    path = _audio_file(tmp_path)

    real_import = builtins.__import__

    def blocked(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "discord" or name.startswith("discord."):
            raise ImportError("No module named 'discord'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", blocked)
    with pytest.raises(AdapterNotAvailableError, match="selfbot"):
        await h.adapter.play_audio(path)


# ---- lifecycle --------------------------------------------------------------
async def test_start_connects_registers_handlers_and_is_idempotent(
    make_adapter: Callable[..., Any],
) -> None:
    h = await make_adapter()
    assert h.client.start_calls == 1
    assert h.client.start_tokens == [TOKEN]
    assert set(h.client.handlers) == {
        "on_ready",
        "on_disconnect",
        "on_resumed",
        "on_message",
        "on_voice_state_update",
        "on_raw_message_delete",
    }
    assert h.adapter._gateway_ready is True
    assert h.adapter._started is True

    await h.adapter.start()
    assert h.client.start_calls == 1
    assert h.adapter._gateway_ready is True


async def test_gateway_disconnect_and_resume_update_state(
    make_adapter: Callable[..., Any],
) -> None:
    h = await make_adapter()
    await h.client.emit("on_disconnect")
    assert h.adapter._gateway_ready is False
    await h.client.emit("on_resumed")
    assert h.adapter._gateway_ready is True
    await h.client.emit("on_disconnect")
    assert h.adapter._gateway_ready is False
    await h.client.emit("on_ready")
    assert h.adapter._gateway_ready is True


async def test_start_times_out_when_ready_never_arrives(
    make_adapter: Callable[..., Any],
) -> None:
    client = FakeClient(user_id=SELF_ID, auto_ready=False)
    h = await make_adapter(client=client, start=False, ready_timeout_s=0.05)
    started = time.monotonic()
    with pytest.raises(TimeoutError, match="did not become ready"):
        await h.adapter.start()
    assert time.monotonic() - started < 1.0

    assert h.adapter._closed is True
    assert h.adapter._started is False
    assert h.adapter._client is None
    assert h.adapter._client_task is None
    assert client.close_calls == 1
    assert client.closed_flag is True
    await settle(0.02)


async def test_start_reports_login_failure_and_redacts_token(
    make_adapter: Callable[..., Any],
) -> None:
    client = FakeClient(user_id=SELF_ID)
    client.start_error = RuntimeError(f"LoginFailure: {TOKEN} is invalid")
    h = await make_adapter(client=client, start=False)
    with pytest.raises(ConnectionError, match="stopped before becoming ready") as exc_info:
        await h.adapter.start()
    message = str(exc_info.value)
    assert "LoginFailure" in message
    assert TOKEN not in message
    assert "[REDACTED]" in message
    assert h.adapter._closed is True
    assert h.adapter._client_task is None
    assert client.close_calls == 1


async def test_start_reports_client_task_that_returns_before_ready(
    make_adapter: Callable[..., Any],
) -> None:
    client = FakeClient(user_id=SELF_ID, auto_ready=False)
    client.start_return_immediately = True
    h = await make_adapter(client=client, start=False)
    with pytest.raises(ConnectionError, match="stopped before becoming ready"):
        await h.adapter.start()
    assert h.adapter._closed is True
    assert client.close_calls == 1


async def test_close_before_start_and_start_after_close(
    make_adapter: Callable[..., Any],
) -> None:
    h = await make_adapter(start=False)
    await h.adapter.close()
    assert h.client.close_calls == 0
    assert h.adapter._closed is True
    with pytest.raises(RuntimeError, match="closed"):
        await h.adapter.start()
    assert h.client.start_calls == 0
    await h.adapter.close()
    assert h.client.close_calls == 0


async def test_close_stops_playback_leaves_voice_and_is_idempotent(
    make_adapter: Callable[..., Any], tmp_path: Path
) -> None:
    h = await make_adapter()
    channel = h.client.add_voice_channel(GUILD_ID, CHANNEL_ID)
    await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))
    voice = channel.returned_voice_clients[0]
    play_task = asyncio.create_task(h.adapter.play_audio(_audio_file(tmp_path)))
    await wait_until(lambda: voice.playing, message="playback started")

    await h.adapter.close()

    assert voice.stop_calls >= 1
    assert voice.disconnect_calls == [True]
    assert h.client.voice_clients == []
    assert h.client.close_calls == 1
    assert h.client.closed_flag is True
    assert h.adapter._client is None
    assert h.adapter._client_task is None
    assert h.adapter._voice_client is None
    assert h.adapter._playback is None
    assert h.adapter._closed is True
    assert h.adapter.is_voice_connected is False
    await asyncio.wait_for(play_task, timeout=1.0)
    assert h.events.disconnected == 0

    stop_calls_after_close = voice.stop_calls
    await h.adapter.close()
    assert h.client.close_calls == 1
    assert voice.disconnect_calls == [True]
    assert voice.stop_calls == stop_calls_after_close


async def test_close_suppresses_self_disconnect_event(
    make_adapter: Callable[..., Any],
) -> None:
    h = await make_adapter()
    channel = h.client.add_voice_channel(GUILD_ID, CHANNEL_ID)
    await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))
    await h.adapter.close()
    assert channel.returned_voice_clients[0].disconnect_calls == [True]

    # A late gateway event after close must not surface as a disconnect.
    await h.client.emit("on_voice_state_update", *_own_leave_event())
    assert h.events.disconnected == 0


async def test_close_cancels_hung_client_task_and_ignores_close_errors(
    make_adapter: Callable[..., Any],
) -> None:
    h = await make_adapter(start=False, close_timeout_s=0.05)
    h.client.close_unblocks_start = False
    h.client.close_error = RuntimeError("close failed")
    await h.adapter.start()

    started = time.monotonic()
    await h.adapter.close()

    assert time.monotonic() - started < 1.0
    assert h.client.close_calls == 1
    assert h.client.task_cancelled is True
    assert h.adapter._client_task is None
    assert h.adapter._client is None
    assert h.adapter._closed is True


async def test_unexpected_client_exit_notifies_voice_disconnected(
    make_adapter: Callable[..., Any], tmp_path: Path
) -> None:
    h = await make_adapter()
    channel = h.client.add_voice_channel(GUILD_ID, CHANNEL_ID)
    await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))
    voice = channel.returned_voice_clients[0]
    play_task = asyncio.create_task(h.adapter.play_audio(_audio_file(tmp_path)))
    await wait_until(lambda: voice.playing, message="playback started")

    h.client.finish_error = ConnectionError("gateway gone")
    h.client.exit_event.set()

    await wait_until(lambda: h.events.disconnected == 1, message="voice disconnect event")
    await asyncio.wait_for(play_task, timeout=1.0)
    assert voice.stop_calls >= 1
    assert h.adapter._playback is None
    assert h.adapter._closing is False


async def test_unexpected_client_exit_survives_failing_event_handler(
    make_adapter: Callable[..., Any],
) -> None:
    h = await make_adapter()
    h.client.add_voice_channel(GUILD_ID, CHANNEL_ID)
    await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))
    h.events.fail_disconnected = True
    h.client.exit_event.set()
    await wait_until(lambda: h.events.disconnected == 1, message="disconnect handler")
    await settle(0.03)
    assert h.adapter._closing is False
    await h.adapter.close()
    assert h.events.disconnected == 1


# ---- event normalization ----------------------------------------------------
async def test_on_message_maps_fields_and_dm_guild(
    make_adapter: Callable[..., Any],
) -> None:
    h = await make_adapter()
    created = datetime(2026, 2, 3, 4, 5, 6, tzinfo=timezone.utc)
    await h.client.emit(
        "on_message",
        make_message(
            message_id=123456789,
            author_id=456,
            bot=True,
            content="!!! тест",
            guild_id=777,
            channel_id=555,
            created_at=created,
        ),
    )
    assert len(h.events.messages) == 1
    incoming = h.events.messages[0]
    assert isinstance(incoming, IncomingMessage)
    assert incoming == IncomingMessage(
        message_id="123456789",
        guild_id="777",
        channel_id="555",
        author_id="456",
        author_is_bot=True,
        content="!!! тест",
        created_at=created,
    )

    await h.client.emit("on_message", make_message(message_id=2, guild_id=None, channel_id=9))
    dm = h.events.messages[1]
    assert dm.guild_id is None
    assert dm.channel_id == "9"

    # Fallback to message.channel_id when message.channel is missing.
    await h.client.emit(
        "on_message",
        make_message(message_id=3, guild_id=777, channel_id=42, channel_attr=False),
    )
    assert h.events.messages[2].channel_id == "42"


async def test_on_message_ignores_incomplete_messages(
    make_adapter: Callable[..., Any],
) -> None:
    h = await make_adapter()
    await h.client.emit("on_message", SimpleNamespace(id=1, content="!!!", channel=None))
    await h.client.emit(
        "on_message",
        SimpleNamespace(
            id=None,
            author=SimpleNamespace(id=1, bot=False),
            channel=SimpleNamespace(id=5),
            content="!!!",
        ),
    )
    await h.client.emit(
        "on_message",
        SimpleNamespace(
            id=2,
            author=SimpleNamespace(id=1, bot=False),
            channel=None,
            channel_id=None,
            content="!!!",
        ),
    )
    assert h.events.messages == []


async def test_on_message_filters_non_target_when_target_configured(
    make_adapter: Callable[..., Any],
) -> None:
    h = await make_adapter(target_user_id=str(TARGET_ID))
    await h.client.emit("on_message", make_message(author_id=200))
    assert h.events.messages == []
    await h.client.emit("on_message", make_message(author_id=TARGET_ID))
    assert len(h.events.messages) == 1
    assert h.events.messages[0].author_id == str(TARGET_ID)


async def test_on_raw_message_delete_forwards_ids(
    make_adapter: Callable[..., Any],
) -> None:
    h = await make_adapter()
    await h.client.emit(
        "on_raw_message_delete", SimpleNamespace(message_id=42, channel_id=555)
    )
    await h.client.emit("on_raw_message_delete", SimpleNamespace(message_id=43, channel_id=None))
    await h.client.emit("on_raw_message_delete", SimpleNamespace(channel_id=555))
    assert h.events.deleted == [("42", "555"), ("43", None)]


async def test_on_voice_state_update_target_join_move_leave(
    make_adapter: Callable[..., Any],
) -> None:
    h = await make_adapter(target_user_id=str(TARGET_ID))
    member = make_voice_member(TARGET_ID, guild_id=GUILD_ID)
    await h.client.emit("on_voice_state_update", member, make_voice_side(None), make_voice_side(CHANNEL_ID))
    await h.client.emit(
        "on_voice_state_update", member, make_voice_side(CHANNEL_ID), make_voice_side(CHANNEL_ID_2)
    )
    await h.client.emit(
        "on_voice_state_update", member, make_voice_side(CHANNEL_ID_2), make_voice_side(None)
    )
    assert [(s.user_id, s.guild_id, s.channel_id) for s in h.events.voice_states] == [
        (str(TARGET_ID), str(GUILD_ID), str(CHANNEL_ID)),
        (str(TARGET_ID), str(GUILD_ID), str(CHANNEL_ID_2)),
        (str(TARGET_ID), str(GUILD_ID), None),
    ]
    assert all(isinstance(state, VoiceState) for state in h.events.voice_states)

    # Other users are filtered when target_user_id is configured.
    other = make_voice_member(200, guild_id=GUILD_ID)
    await h.client.emit("on_voice_state_update", other, make_voice_side(None), make_voice_side(CHANNEL_ID))
    assert len(h.events.voice_states) == 3


async def test_on_voice_state_update_without_target_forwards_others(
    make_adapter: Callable[..., Any],
) -> None:
    h = await make_adapter()
    other = make_voice_member(200, guild_id=GUILD_ID)
    await h.client.emit("on_voice_state_update", other, make_voice_side(None), make_voice_side(CHANNEL_ID))
    assert [(s.user_id, s.guild_id, s.channel_id) for s in h.events.voice_states] == [
        ("200", str(GUILD_ID), str(CHANNEL_ID))
    ]


async def test_on_voice_state_update_guild_id_fallback(
    make_adapter: Callable[..., Any],
) -> None:
    h = await make_adapter(target_user_id=str(TARGET_ID))
    member_without_guild = make_voice_member(TARGET_ID, guild_id=None)
    await h.client.emit(
        "on_voice_state_update",
        member_without_guild,
        make_voice_side(None),
        make_voice_side(CHANNEL_ID, guild_id=888, with_guild=True),
    )
    await h.client.emit(
        "on_voice_state_update",
        member_without_guild,
        make_voice_side(None),
        make_voice_side(None),
    )
    assert [(s.guild_id, s.channel_id) for s in h.events.voice_states] == [
        ("888", str(CHANNEL_ID)),
        ("", None),
    ]


async def test_self_voice_leave_emits_voice_disconnected_and_stops_playback(
    make_adapter: Callable[..., Any], tmp_path: Path
) -> None:
    h = await make_adapter()
    channel = h.client.add_voice_channel(GUILD_ID, CHANNEL_ID)
    await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))
    voice = channel.returned_voice_clients[0]
    play_task = asyncio.create_task(h.adapter.play_audio(_audio_file(tmp_path)))
    await wait_until(lambda: voice.playing, message="playback started")

    await h.client.emit("on_voice_state_update", *_own_leave_event())

    assert h.events.disconnected == 1
    assert h.events.voice_states == []
    assert voice.stop_calls >= 1
    await asyncio.wait_for(play_task, timeout=1.0)
    assert h.adapter._playback is None


async def test_self_disconnect_is_suppressed_before_join_and_after_leave(
    make_adapter: Callable[..., Any],
) -> None:
    h = await make_adapter()
    await h.client.emit("on_voice_state_update", *_own_leave_event())
    assert h.events.disconnected == 0

    h.client.add_voice_channel(GUILD_ID, CHANNEL_ID)
    await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))

    # Own channel move / join are not disconnects.
    own_member = make_voice_member(SELF_ID, guild_id=GUILD_ID)
    await h.client.emit(
        "on_voice_state_update", own_member, make_voice_side(CHANNEL_ID), make_voice_side(CHANNEL_ID_2)
    )
    await h.client.emit(
        "on_voice_state_update", own_member, make_voice_side(None), make_voice_side(CHANNEL_ID)
    )
    assert h.events.disconnected == 0

    await h.adapter.leave_voice()
    await h.client.emit("on_voice_state_update", *_own_leave_event())
    assert h.events.disconnected == 0


async def test_stale_self_leave_event_for_previous_channel_is_ignored(
    make_adapter: Callable[..., Any],
) -> None:
    h = await make_adapter()
    h.client.add_voice_channel(GUILD_ID, CHANNEL_ID)
    h.client.add_voice_channel(GUILD_ID, CHANNEL_ID_2)
    await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))
    await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID_2))
    own_member = make_voice_member(SELF_ID, guild_id=GUILD_ID)

    # Late gateway event from the old channel must not end the new session.
    await h.client.emit(
        "on_voice_state_update", own_member, make_voice_side(CHANNEL_ID), make_voice_side(None)
    )
    assert h.events.disconnected == 0

    # Leaving the channel we are actually connected to is reported.
    await h.client.emit(
        "on_voice_state_update", own_member, make_voice_side(CHANNEL_ID_2), make_voice_side(None)
    )
    assert h.events.disconnected == 1


async def test_self_disconnect_handler_error_is_logged_not_raised(
    make_adapter: Callable[..., Any],
) -> None:
    h = await make_adapter()
    h.client.add_voice_channel(GUILD_ID, CHANNEL_ID)
    await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))
    h.events.fail_disconnected = True
    await h.client.emit("on_voice_state_update", *_own_leave_event())
    assert h.events.disconnected == 1


# ---- join_voice -------------------------------------------------------------
async def test_join_voice_connects_with_options_and_is_idempotent(
    make_adapter: Callable[..., Any],
) -> None:
    h = await make_adapter(connect_timeout_s=6.0, self_deaf=True, self_mute=True)
    channel = h.client.add_voice_channel(GUILD_ID, CHANNEL_ID)

    await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))

    assert channel.connect_calls == [
        {"timeout": 5.5, "reconnect": True, "self_deaf": True, "self_mute": True}
    ]
    voice = channel.returned_voice_clients[0]
    assert h.adapter._voice_client is voice
    assert h.adapter.is_voice_connected is True
    assert h.adapter._suppress_self_disconnect is False

    await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))
    assert len(channel.connect_calls) == 1
    assert voice.disconnect_calls == []
    assert len(h.client.voice_clients) == 1

    # Existing connected voice client on the same channel is reused even if
    # the adapter lost its own reference.
    h.adapter._voice_client = None
    await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))
    assert len(channel.connect_calls) == 1
    assert h.adapter._voice_client is voice


async def test_join_voice_inner_timeout_has_minimum(
    make_adapter: Callable[..., Any],
) -> None:
    h = await make_adapter(connect_timeout_s=0.1)
    channel = h.client.add_voice_channel(GUILD_ID, CHANNEL_ID)
    await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))
    assert channel.connect_calls[0]["timeout"] == pytest.approx(0.05)


async def test_join_voice_channel_lookup_falls_back_to_client_and_fetch(
    make_adapter: Callable[..., Any],
) -> None:
    h = await make_adapter()
    guild = h.client.add_guild(FakeGuild(h.client, GUILD_ID))
    channel = FakeChannel(h.client, guild, CHANNEL_ID)
    h.client.register_channel(channel)

    # Not in guild cache, but client.get_channel finds it.
    await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))
    assert len(channel.connect_calls) == 1
    await h.adapter.leave_voice()

    # Neither guild nor client cache; client.fetch_channel is used.
    h.client.get_channel = lambda channel_id: None  # type: ignore[method-assign]
    await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))
    assert len(channel.connect_calls) == 2
    assert h.client.fetch_channel_calls == 1
    assert h.adapter.is_voice_connected is True


async def test_join_voice_validation_and_lookup_errors(
    make_adapter: Callable[..., Any],
) -> None:
    h = await make_adapter(start=False)
    with pytest.raises(ConnectionError, match="not started"):
        await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))

    h = await make_adapter()
    with pytest.raises(ValueError, match="Invalid"):
        await h.adapter.join_voice("abc", str(CHANNEL_ID))
    with pytest.raises(ValueError, match="Invalid"):
        await h.adapter.join_voice(str(GUILD_ID), "55.5")
    with pytest.raises(ConnectionError, match="guild"):
        await h.adapter.join_voice("404", str(CHANNEL_ID))

    guild = h.client.add_guild(FakeGuild(h.client, GUILD_ID))
    with pytest.raises(ConnectionError, match="voice channel"):
        await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))

    # Channel object without connect() -> clear error.
    guild.get_channel = lambda channel_id: SimpleNamespace(id=channel_id)  # type: ignore[method-assign]
    with pytest.raises(ConnectionError, match="not a connectable"):
        await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))

    # fetch_channel failure -> ConnectionError.
    h.client.fetch_channel_error = RuntimeError("gateway down")
    with pytest.raises(ConnectionError, match="voice channel"):
        await h.adapter.join_voice(str(GUILD_ID), str(999))


async def test_join_voice_connect_failure_cleans_stale_voice_clients(
    make_adapter: Callable[..., Any],
) -> None:
    h = await make_adapter()
    channel = h.client.add_voice_channel(GUILD_ID, CHANNEL_ID)
    channel.connect_behavior = "register_then_raise"

    with pytest.raises(ConnectionError, match="handshake failed"):
        await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))

    stale = channel.stale_voice_clients[0]
    assert stale.disconnect_calls == [True]
    assert h.client.voice_clients == []
    assert h.adapter._voice_client is None
    assert h.adapter.is_voice_connected is False
    assert h.adapter._suppress_self_disconnect is True

    # Timeout and connect errors propagate and leave no state behind.
    h2 = await make_adapter()
    channel2 = h2.client.add_voice_channel(GUILD_ID, CHANNEL_ID)
    channel2.connect_behavior = "timeout"
    with pytest.raises(TimeoutError):
        await h2.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))
    assert h2.client.voice_clients == []
    assert h2.adapter._voice_client is None

    channel2.connect_behavior = "ok"
    channel2.connect_error = RuntimeError("boom")
    with pytest.raises(RuntimeError, match="boom"):
        await h2.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))
    assert h2.client.voice_clients == []
    assert h2.adapter.is_voice_connected is False


async def test_join_voice_cancellation_cleans_up_stale_voice_client(
    make_adapter: Callable[..., Any],
) -> None:
    h = await make_adapter()
    channel = h.client.add_voice_channel(GUILD_ID, CHANNEL_ID)
    channel.connect_behavior = "register_then_hang"

    join_task = asyncio.create_task(h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID)))
    await wait_until(lambda: channel.stale_voice_clients, message="connect started")
    stale = channel.stale_voice_clients[0]
    join_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await join_task
    assert stale.disconnect_calls == [True]
    assert h.client.voice_clients == []
    assert h.adapter._voice_client is None
    assert h.adapter.is_voice_connected is False
    assert h.adapter._suppress_self_disconnect is True


async def test_join_voice_switches_channel_suppressing_self_disconnect(
    make_adapter: Callable[..., Any],
) -> None:
    h = await make_adapter()
    ch1 = h.client.add_voice_channel(GUILD_ID, CHANNEL_ID)
    ch2 = h.client.add_voice_channel(GUILD_ID, CHANNEL_ID_2)
    await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))
    voice1 = ch1.returned_voice_clients[0]
    observations: list[bool] = []
    voice1.on_disconnect = lambda force: observations.append(
        h.adapter._suppress_self_disconnect
    )
    ch2.on_connect = lambda: observations.append(h.adapter._suppress_self_disconnect)

    await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID_2))

    assert voice1.disconnect_calls == [True]
    assert observations == [True, True]
    assert len(ch2.connect_calls) == 1
    voice2 = ch2.returned_voice_clients[0]
    assert h.adapter._voice_client is voice2
    assert h.adapter._suppress_self_disconnect is False
    assert h.client.voice_clients == [voice2]
    assert h.adapter.is_voice_connected is True


async def test_join_voice_disconnects_stale_disconnected_voice_client(
    make_adapter: Callable[..., Any],
) -> None:
    h = await make_adapter()
    channel = h.client.add_voice_channel(GUILD_ID, CHANNEL_ID)
    stale = FakeVoiceClient(h.client, None, connected=False)
    h.client.voice_clients.append(stale)

    await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))

    assert stale.disconnect_calls == [True]
    assert h.adapter._voice_client is channel.returned_voice_clients[0]
    assert h.client.voice_clients == [channel.returned_voice_clients[0]]


# ---- leave_voice ------------------------------------------------------------
async def test_leave_voice_without_connection_is_noop(
    make_adapter: Callable[..., Any],
) -> None:
    h = await make_adapter()
    await h.adapter.leave_voice()
    await h.adapter.leave_voice()
    assert h.client.voice_clients == []
    assert h.adapter.is_voice_connected is False
    assert h.adapter._suppress_self_disconnect is True


async def test_leave_voice_disconnects_forcefully_and_is_idempotent(
    make_adapter: Callable[..., Any],
) -> None:
    h = await make_adapter()
    channel = h.client.add_voice_channel(GUILD_ID, CHANNEL_ID)
    await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))
    voice = channel.returned_voice_clients[0]

    await h.adapter.leave_voice()

    assert voice.disconnect_calls == [True]
    assert h.client.voice_clients == []
    assert h.adapter._voice_client is None
    assert h.adapter.is_voice_connected is False
    assert h.adapter._suppress_self_disconnect is True

    await h.adapter.leave_voice()
    assert voice.disconnect_calls == [True]


@pytest.mark.parametrize("behavior", ["hang", "timeout", "error"])
async def test_leave_voice_survives_disconnect_failures(
    make_adapter: Callable[..., Any], behavior: str
) -> None:
    h = await make_adapter(leave_timeout_s=0.05)
    channel = h.client.add_voice_channel(GUILD_ID, CHANNEL_ID)
    await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))
    voice = channel.returned_voice_clients[0]
    if behavior == "error":
        voice.disconnect_error = RuntimeError("disconnect failed")
    else:
        voice.disconnect_behavior = behavior

    started = time.monotonic()
    await h.adapter.leave_voice()

    assert time.monotonic() - started < 1.0
    assert voice.disconnect_calls == [True]
    assert voice.cleanup_calls == 1
    assert h.client.voice_clients == []
    assert h.adapter._voice_client is None
    assert h.adapter.is_voice_connected is False


async def test_leave_voice_stops_active_playback(
    make_adapter: Callable[..., Any], tmp_path: Path
) -> None:
    h = await make_adapter()
    channel = h.client.add_voice_channel(GUILD_ID, CHANNEL_ID)
    await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))
    voice = channel.returned_voice_clients[0]
    play_task = asyncio.create_task(h.adapter.play_audio(_audio_file(tmp_path)))
    await wait_until(lambda: voice.playing, message="playback started")

    await h.adapter.leave_voice()

    await asyncio.wait_for(play_task, timeout=1.0)
    assert voice.stop_calls >= 1
    assert voice.disconnect_calls == [True]
    assert h.adapter._playback is None
    assert h.adapter.is_voice_connected is False


# ---- play_audio / stop_playback --------------------------------------------
async def test_play_audio_waits_for_after_callback_from_player_thread(
    make_adapter: Callable[..., Any], tmp_path: Path
) -> None:
    h = await make_adapter()
    channel = h.client.add_voice_channel(GUILD_ID, CHANNEL_ID)
    await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))
    voice = channel.returned_voice_clients[0]
    path = _audio_file(tmp_path)

    play_task = asyncio.create_task(h.adapter.play_audio(path))
    await wait_until(lambda: voice.playing, message="playback started")

    assert len(h.sources) == 1
    assert h.sources[0].path == path
    assert voice.play_calls == [h.sources[0]]
    assert voice.after is not None
    assert not play_task.done()

    # AudioPlayer calls `after` from its own thread.
    thread = threading.Thread(target=voice.finish, args=(None,))
    thread.start()
    thread.join(timeout=2.0)
    await asyncio.wait_for(play_task, timeout=1.0)

    assert voice.playing is False
    assert h.adapter._playback is None

    # A subsequent playback works after the state was reset.
    second = asyncio.create_task(h.adapter.play_audio(_audio_file(tmp_path, "second.wav")))
    await wait_until(lambda: voice.playing, message="second playback started")
    voice.finish(None)
    await asyncio.wait_for(second, timeout=1.0)
    assert len(h.sources) == 2


async def test_play_audio_rejects_missing_file_and_disconnected_state(
    make_adapter: Callable[..., Any], tmp_path: Path
) -> None:
    h = await make_adapter()
    path = _audio_file(tmp_path)

    with pytest.raises(AudioPlaybackError, match="Not connected"):
        await h.adapter.play_audio(path)

    h.client.add_voice_channel(GUILD_ID, CHANNEL_ID)
    await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))
    with pytest.raises(AudioPlaybackError, match="does not exist"):
        await h.adapter.play_audio(tmp_path / "missing.wav")
    assert h.sources == []


async def test_play_audio_rejects_concurrent_playback(
    make_adapter: Callable[..., Any], tmp_path: Path
) -> None:
    h = await make_adapter()
    channel = h.client.add_voice_channel(GUILD_ID, CHANNEL_ID)
    await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))
    voice = channel.returned_voice_clients[0]

    first = asyncio.create_task(h.adapter.play_audio(_audio_file(tmp_path, "one.wav")))
    await wait_until(lambda: voice.playing, message="playback started")
    with pytest.raises(AudioPlaybackError, match="already in progress"):
        await h.adapter.play_audio(_audio_file(tmp_path, "two.wav"))
    voice.finish(None)
    await asyncio.wait_for(first, timeout=1.0)

    # Even without adapter state, an already playing voice client is respected.
    voice.playing = True
    with pytest.raises(AudioPlaybackError, match="already in progress"):
        await h.adapter.play_audio(_audio_file(tmp_path, "three.wav"))
    assert len(h.sources) == 1


async def test_play_audio_wraps_source_factory_error(
    make_adapter: Callable[..., Any], tmp_path: Path
) -> None:
    def broken_factory(path: Path) -> Any:
        raise OSError("ffmpeg was not found")

    h = await make_adapter(audio_source_factory=broken_factory)
    channel = h.client.add_voice_channel(GUILD_ID, CHANNEL_ID)
    await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))
    voice = channel.returned_voice_clients[0]

    with pytest.raises(AudioPlaybackError, match="ffmpeg") as exc_info:
        await h.adapter.play_audio(_audio_file(tmp_path))

    assert isinstance(exc_info.value.__cause__, OSError)
    assert voice.play_calls == []
    assert h.adapter._playback is None


async def test_play_audio_cleans_source_when_voice_play_fails(
    make_adapter: Callable[..., Any], tmp_path: Path
) -> None:
    h = await make_adapter()
    channel = h.client.add_voice_channel(GUILD_ID, CHANNEL_ID)
    await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))
    voice = channel.returned_voice_clients[0]
    voice.play_error = RuntimeError("OpusNotLoaded")

    with pytest.raises(AudioPlaybackError, match="Failed to start audio playback") as exc_info:
        await h.adapter.play_audio(_audio_file(tmp_path))

    assert isinstance(exc_info.value.__cause__, RuntimeError)
    assert h.sources[-1].cleanup_calls == 1
    assert h.adapter._playback is None
    assert voice.playing is False

    # Recovery: the next attempt succeeds.
    voice.play_error = None
    task = asyncio.create_task(h.adapter.play_audio(_audio_file(tmp_path, "ok.wav")))
    await wait_until(lambda: voice.playing, message="retry playback")
    voice.finish(None)
    await asyncio.wait_for(task, timeout=1.0)


async def test_play_audio_reports_player_error_from_after(
    make_adapter: Callable[..., Any], tmp_path: Path
) -> None:
    h = await make_adapter()
    channel = h.client.add_voice_channel(GUILD_ID, CHANNEL_ID)
    await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))
    voice = channel.returned_voice_clients[0]

    play_task = asyncio.create_task(h.adapter.play_audio(_audio_file(tmp_path)))
    await wait_until(lambda: voice.playing, message="playback started")
    decode_error = RuntimeError("decode failed")
    voice.finish(decode_error)

    with pytest.raises(AudioPlaybackError, match="RuntimeError") as exc_info:
        await play_task
    assert exc_info.value.__cause__ is decode_error
    assert h.adapter._playback is None


async def test_stop_playback_resolves_play_task_and_is_idempotent(
    make_adapter: Callable[..., Any], tmp_path: Path
) -> None:
    h = await make_adapter()
    channel = h.client.add_voice_channel(GUILD_ID, CHANNEL_ID)
    await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))
    voice = channel.returned_voice_clients[0]

    await h.adapter.stop_playback()
    assert voice.stop_calls == 0

    play_task = asyncio.create_task(h.adapter.play_audio(_audio_file(tmp_path)))
    await wait_until(lambda: voice.playing, message="playback started")
    await h.adapter.stop_playback()
    await h.adapter.stop_playback()
    await asyncio.wait_for(play_task, timeout=1.0)

    assert voice.stop_calls == 1
    assert h.adapter._playback is None
    assert voice.playing is False


async def test_stop_playback_when_voice_stop_raises_still_resolves_play_task(
    make_adapter: Callable[..., Any], tmp_path: Path
) -> None:
    h = await make_adapter()
    channel = h.client.add_voice_channel(GUILD_ID, CHANNEL_ID)
    await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))
    voice = channel.returned_voice_clients[0]
    play_task = asyncio.create_task(h.adapter.play_audio(_audio_file(tmp_path)))
    await wait_until(lambda: voice.playing, message="playback started")
    voice.stop_error = RuntimeError("stop failed")

    await h.adapter.stop_playback()
    await asyncio.wait_for(play_task, timeout=1.0)

    assert voice.stop_calls == 1
    assert h.adapter._playback is None


async def test_stop_playback_without_voice_client_resolves_play_task(
    make_adapter: Callable[..., Any], tmp_path: Path
) -> None:
    h = await make_adapter()
    channel = h.client.add_voice_channel(GUILD_ID, CHANNEL_ID)
    await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))
    voice = channel.returned_voice_clients[0]
    play_task = asyncio.create_task(h.adapter.play_audio(_audio_file(tmp_path)))
    await wait_until(lambda: voice.playing, message="playback started")
    h.adapter._voice_client = None

    await h.adapter.stop_playback()
    await asyncio.wait_for(play_task, timeout=1.0)

    assert voice.stop_calls == 0
    assert h.adapter._playback is None


async def test_play_audio_cancellation_stops_voice_and_clears_state(
    make_adapter: Callable[..., Any], tmp_path: Path
) -> None:
    h = await make_adapter()
    channel = h.client.add_voice_channel(GUILD_ID, CHANNEL_ID)
    await h.adapter.join_voice(str(GUILD_ID), str(CHANNEL_ID))
    voice = channel.returned_voice_clients[0]
    play_task = asyncio.create_task(h.adapter.play_audio(_audio_file(tmp_path)))
    await wait_until(lambda: voice.playing, message="playback started")

    play_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await play_task

    assert voice.stop_calls == 1
    assert voice.playing is False
    assert h.adapter._playback is None
    await settle(0.01)
