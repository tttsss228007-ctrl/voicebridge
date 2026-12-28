"""In-memory stand-ins for the parts of discord.py-self that the selfbot adapter uses.

No real `discord` import happens here: the adapter is tested against the same
duck-typed surface it uses with the real library (client.event, channel.connect,
voice_client.play/stop/disconnect, FFmpegPCMAudio-style source.cleanup).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any


class FakeEvents:
    """Records every normalized callback issued by the adapter."""

    def __init__(self) -> None:
        self.messages: list[Any] = []
        self.deleted: list[tuple[str, str | None]] = []
        self.voice_states: list[Any] = []
        self.disconnected = 0
        self.fail_disconnected = False
        self.message_event = asyncio.Event()
        self.voice_state_event = asyncio.Event()
        self.disconnected_event = asyncio.Event()

    async def on_voice_state(self, state: Any) -> None:
        self.voice_states.append(state)
        self.voice_state_event.set()

    async def on_message(self, message: Any) -> None:
        self.messages.append(message)
        self.message_event.set()

    async def on_message_deleted(self, message_id: str, channel_id: str | None) -> None:
        self.deleted.append((message_id, channel_id))

    async def on_voice_disconnected(self) -> None:
        self.disconnected += 1
        self.disconnected_event.set()
        if self.fail_disconnected:
            raise RuntimeError("on_voice_disconnected failed")


class FakeAudioSource:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.cleanup_calls = 0

    def cleanup(self) -> None:
        self.cleanup_calls += 1


class FakeVoiceClient:
    def __init__(
        self,
        client: FakeClient,
        channel: FakeChannel | None,
        *,
        connected: bool = True,
    ) -> None:
        self.client = client
        self.channel = channel
        self._connected = connected
        self.playing = False
        self.source: Any = None
        self.after: Any = None
        self.play_calls: list[Any] = []
        self.stop_calls = 0
        self.disconnect_calls: list[bool] = []
        self.cleanup_calls = 0
        self.play_error: BaseException | None = None
        self.stop_error: BaseException | None = None
        self.disconnect_error: BaseException | None = None
        self.disconnect_behavior = "ok"  # ok | hang | timeout | error
        self.on_disconnect: Any = None

    def is_connected(self) -> bool:
        return self._connected

    def is_playing(self) -> bool:
        return self.playing

    def play(self, source: Any, *, after: Any = None) -> None:
        self.play_calls.append(source)
        if self.play_error is not None:
            raise self.play_error
        if self.playing:
            raise RuntimeError("Already playing audio.")
        self.source = source
        self.after = after
        self.playing = True

    def finish(self, error: BaseException | None = None) -> None:
        """Simulate AudioPlayer's finalizer calling `after(error)`."""
        self.playing = False
        after = self.after
        self.after = None
        if after is not None:
            after(error)

    def stop(self) -> None:
        self.stop_calls += 1
        if self.stop_error is not None:
            raise self.stop_error
        if self.playing:
            self.finish(None)

    async def disconnect(self, *, force: bool = False) -> None:
        self.disconnect_calls.append(force)
        if self.on_disconnect is not None:
            self.on_disconnect(force)
        if self.disconnect_behavior == "hang":
            await asyncio.Event().wait()
        if self.disconnect_behavior == "timeout":
            raise TimeoutError("voice disconnect timed out")
        if self.disconnect_error is not None:
            raise self.disconnect_error
        self.playing = False
        self._connected = False
        self.channel = None
        self._remove_from_client()

    def cleanup(self) -> None:
        self.cleanup_calls += 1
        self._connected = False
        self.playing = False
        self._remove_from_client()

    def _remove_from_client(self) -> None:
        if self in self.client.voice_clients:
            self.client.voice_clients.remove(self)


class FakeChannel:
    def __init__(
        self, client: FakeClient, guild: FakeGuild, channel_id: int, name: str = ""
    ) -> None:
        self.client = client
        self.guild = guild
        self.id = channel_id
        self.name = name
        self.connect_calls: list[dict[str, Any]] = []
        self.connect_error: BaseException | None = None
        self.connect_behavior = "ok"  # ok | hang | timeout | register_then_raise | register_then_hang
        self.on_connect: Any = None
        self.on_release: Any = None
        self.release_event = asyncio.Event()
        self.stale_voice_clients: list[FakeVoiceClient] = []
        self.returned_voice_clients: list[FakeVoiceClient] = []

    async def connect(
        self,
        *,
        timeout: float = 30.0,
        reconnect: bool = True,
        cls: Any = None,
        self_deaf: bool = False,
        self_mute: bool = False,
        self_video: bool = False,
    ) -> FakeVoiceClient:
        self.connect_calls.append(
            {
                "timeout": timeout,
                "reconnect": reconnect,
                "self_deaf": self_deaf,
                "self_mute": self_mute,
            }
        )
        if self.on_connect is not None:
            self.on_connect()
        if self.connect_behavior in ("register_then_raise", "register_then_hang"):
            stale = FakeVoiceClient(self.client, self, connected=False)
            self.client.voice_clients.append(stale)
            self.stale_voice_clients.append(stale)
            if self.connect_behavior == "register_then_raise":
                raise ConnectionError("voice handshake failed")
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                # Real Connectable.connect leaves the voice client registered
                # when the outer task is cancelled (no cleanup on external cancel).
                raise
        if self.connect_behavior == "hang":
            await asyncio.Event().wait()
        if self.connect_behavior == "hang_until_release":
            await self.release_event.wait()
        if self.connect_error is not None:
            raise self.connect_error
        if self.connect_behavior == "timeout":
            raise TimeoutError("voice connect timed out")
        voice = FakeVoiceClient(self.client, self)
        self.client.voice_clients.append(voice)
        self.returned_voice_clients.append(voice)
        return voice


class FakeGuild:
    def __init__(self, client: FakeClient, guild_id: int, name: str = "") -> None:
        self._client = client
        self.id = guild_id
        self.name = name
        self._channels: dict[int, Any] = {}

    @property
    def voice_client(self) -> FakeVoiceClient | None:
        for voice in self._client.voice_clients:
            channel = getattr(voice, "channel", None)
            if channel is not None and getattr(channel, "guild", None) is self:
                return voice
        return None

    def add_channel(self, channel: Any) -> Any:
        self._channels[channel.id] = channel
        return channel

    def get_channel(self, channel_id: int) -> Any:
        return self._channels.get(channel_id)


class FakeClient:
    def __init__(self, *, user_id: int = 999, auto_ready: bool = True) -> None:
        self.user = SimpleNamespace(id=user_id)
        self.auto_ready = auto_ready
        self.handlers: dict[str, Any] = {}
        self.start_tokens: list[str] = []
        self.start_calls = 0
        self.start_error: BaseException | None = None
        self.start_return_immediately = False
        self.finish_error: BaseException | None = None
        self.task_cancelled = False
        self.close_calls = 0
        self.close_error: BaseException | None = None
        self.closed_flag = False
        self.closed_event = asyncio.Event()
        self.exit_event = asyncio.Event()
        self.close_unblocks_start = True
        self._guilds: dict[int, FakeGuild] = {}
        self._channels: dict[int, Any] = {}
        self.voice_clients: list[FakeVoiceClient] = []
        self.fetch_channel_error: BaseException | None = None
        self.fetch_channel_calls = 0

    # ---- discord.Client surface used by the adapter --------------------
    def event(self, coro: Any) -> Any:
        self.handlers[coro.__name__] = coro
        return coro

    async def start(self, token: str, *, reconnect: bool = True) -> None:
        self.start_calls += 1
        self.start_tokens.append(token)
        try:
            if self.start_error is not None:
                raise self.start_error
            if self.auto_ready:
                await self.handlers["on_ready"]()
            if self.start_return_immediately:
                return
            waiters = [
                asyncio.create_task(self.closed_event.wait()),
                asyncio.create_task(self.exit_event.wait()),
            ]
            try:
                await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for waiter in waiters:
                    if not waiter.done():
                        waiter.cancel()
                await asyncio.gather(*waiters, return_exceptions=True)
            if self.exit_event.is_set() and self.finish_error is not None:
                raise self.finish_error
        except asyncio.CancelledError:
            self.task_cancelled = True
            raise

    async def close(self) -> None:
        self.close_calls += 1
        if self.close_error is not None:
            raise self.close_error
        self.closed_flag = True
        if self.close_unblocks_start:
            self.closed_event.set()

    def get_guild(self, guild_id: int) -> FakeGuild | None:
        return self._guilds.get(guild_id)

    def get_channel(self, channel_id: int) -> Any:
        return self._channels.get(channel_id)

    async def fetch_channel(self, channel_id: int) -> Any:
        self.fetch_channel_calls += 1
        channel = self._channels.get(channel_id)
        if self.fetch_channel_error is not None:
            raise self.fetch_channel_error
        if channel is None:
            raise LookupError(f"Unknown channel {channel_id}")
        return channel

    # ---- test helpers ---------------------------------------------------
    def add_guild(self, guild: FakeGuild) -> FakeGuild:
        self._guilds[guild.id] = guild
        return guild

    def register_channel(self, channel: Any) -> Any:
        self._channels[channel.id] = channel
        return channel

    def add_voice_channel(self, guild_id: int, channel_id: int) -> FakeChannel:
        guild = self._guilds.get(guild_id)
        if guild is None:
            guild = self.add_guild(FakeGuild(self, guild_id))
        channel = FakeChannel(self, guild, channel_id)
        guild.add_channel(channel)
        self.register_channel(channel)
        return channel

    async def emit(self, event_name: str, *args: Any) -> Any:
        return await self.handlers[event_name](*args)


def make_message(
    *,
    message_id: int = 1,
    author_id: int = 100,
    bot: bool = False,
    content: str = "!!! привет",
    guild_id: int | None = 777,
    channel_id: int = 555,
    created_at: datetime | None = None,
    channel_attr: bool = True,
) -> SimpleNamespace:
    author = SimpleNamespace(id=author_id, bot=bot)
    channel = SimpleNamespace(id=channel_id) if channel_attr else None
    guild = SimpleNamespace(id=guild_id) if guild_id is not None else None
    return SimpleNamespace(
        id=message_id,
        author=author,
        channel=channel,
        channel_id=channel_id,
        guild=guild,
        content=content,
        created_at=created_at or datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
    )


def make_voice_member(member_id: int, *, guild_id: int | None = 777) -> SimpleNamespace:
    """Build the Member-like part of a voice_state_update event."""
    return SimpleNamespace(
        id=member_id, guild=SimpleNamespace(id=guild_id) if guild_id is not None else None
    )


def make_voice_side(
    channel_id: int | None, *, guild_id: int | None = 777, with_guild: bool = False
) -> SimpleNamespace:
    if channel_id is None:
        return SimpleNamespace(channel=None)
    channel = SimpleNamespace(id=channel_id)
    if with_guild:
        channel.guild = SimpleNamespace(id=guild_id)
    return SimpleNamespace(channel=channel)
