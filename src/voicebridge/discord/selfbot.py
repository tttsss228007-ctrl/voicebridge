from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from voicebridge.discord.interface import (
    AdapterNotAvailableError,
    AudioPlaybackError,
    DiscordAdapter,
    IncomingMessage,
    VoiceState,
)
from voicebridge.utils.time import utc_now

log = logging.getLogger(__name__)

# Extra time given to SessionManager's outer wait_for before the adapter's
# inner voice-connect timeout kicks in; lets discord.py-self clean up itself.
_CONNECT_TIMEOUT_MARGIN_S = 0.5


@dataclass(slots=True)
class _Playback:
    future: asyncio.Future[None]
    path: Path
    source: Any | None = None
    error: BaseException | None = None
    stop_requested: bool = False
    finished: bool = False


class SelfbotDiscordAdapter(DiscordAdapter):
    """Discord user-account adapter built on discord.py-self.

    The `discord` module is imported lazily in start(), so the rest of
    VoiceBridge and the test-suite work without the optional `selfbot` extra.
    `client_factory` / `audio_source_factory` exist for tests.

    WARNING: using a user token (selfbot) violates Discord ToS and may result in
    account termination. Use at your own risk.
    """

    def __init__(
        self,
        *,
        token: str,
        target_user_id: str | None = None,
        connect_timeout_s: float = 15.0,
        leave_timeout_s: float = 10.0,
        ready_timeout_s: float = 60.0,
        ffmpeg_executable: str = "ffmpeg",
        self_deaf: bool = False,
        self_mute: bool = False,
        close_timeout_s: float = 5.0,
        client_factory: Callable[[], Any] | None = None,
        audio_source_factory: Callable[[Path], Any] | None = None,
    ) -> None:
        super().__init__()
        normalized_token = token.strip() if isinstance(token, str) else ""
        if not normalized_token:
            raise ValueError("Discord user token must not be empty")
        normalized_target = target_user_id.strip() if target_user_id else None
        if normalized_target is not None and not normalized_target.isdigit():
            raise ValueError("target_user_id must be a numeric Discord snowflake")
        if connect_timeout_s <= 0 or leave_timeout_s <= 0 or ready_timeout_s <= 0:
            raise ValueError("timeouts must be positive")
        normalized_ffmpeg = ffmpeg_executable.strip() if isinstance(ffmpeg_executable, str) else ""
        if not normalized_ffmpeg:
            raise ValueError("ffmpeg_executable must not be empty")

        self._token = normalized_token
        self._target_user_id = normalized_target
        self._connect_timeout_s = float(connect_timeout_s)
        self._leave_timeout_s = float(leave_timeout_s)
        self._ready_timeout_s = float(ready_timeout_s)
        self._ffmpeg_executable = normalized_ffmpeg
        self._self_deaf = bool(self_deaf)
        self._self_mute = bool(self_mute)
        self._close_timeout_s = max(0.01, float(close_timeout_s))
        self._client_factory = client_factory
        self._audio_source_factory = audio_source_factory

        self._client: Any | None = None
        self._client_task: asyncio.Task[None] | None = None
        self._ready_event: asyncio.Event | None = None
        self._voice_client: Any | None = None
        self._playback: _Playback | None = None

        self._started = False
        self._closed = False
        self._closing = False
        self._gateway_ready = False
        # Suppress own-user "left voice" notifications until we actually join.
        self._suppress_self_disconnect = True

    # ---- lifecycle -----------------------------------------------------
    async def start(self) -> None:
        if self._closed:
            raise RuntimeError("SelfbotDiscordAdapter is closed")
        if self._started:
            return
        if self._client is None:
            self._client = self._build_client()
        client = self._client
        self._ready_event = asyncio.Event()
        self._register_events(client)
        self._started = True
        self._client_task = asyncio.create_task(
            self._run_client(), name="voicebridge-discord-client"
        )
        self._client_task.add_done_callback(self._on_client_task_done)
        try:
            await self._wait_until_ready()
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._closing = True
        self._started = False
        self._gateway_ready = False
        self._suppress_self_disconnect = True

        self._stop_current_playback_sync()
        try:
            await self.leave_voice()
        except Exception:  # noqa: BLE001 - close is best-effort
            log.exception("Failed to leave Discord voice while closing")

        client = self._client
        task = self._client_task
        try:
            if client is not None:
                close_method = getattr(client, "close", None)
                if callable(close_method):
                    try:
                        result = close_method()
                        if asyncio.iscoroutine(result) or isinstance(result, asyncio.Future):
                            await asyncio.wait_for(result, timeout=self._close_timeout_s)
                    except Exception:  # noqa: BLE001 - close is best-effort
                        log.exception("Failed to close Discord client")

            if task is not None and not task.done():
                done, _ = await asyncio.wait({task}, timeout=self._close_timeout_s)
                if not done:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            if task is not None and task.done() and not task.cancelled():
                with suppress(Exception):
                    task.exception()
        finally:
            if task is not None and not task.done():
                task.cancel()
            self._client_task = None
            playback = self._playback
            if playback is not None:
                playback.stop_requested = True
                self._finish_playback(playback, None)
                self._playback = None
            self._voice_client = None
            self._client = None
            if self._ready_event is not None:
                self._ready_event.clear()

    # ---- client construction / startup ---------------------------------
    def _build_client(self) -> Any:
        if self._client_factory is not None:
            return self._client_factory()
        try:
            import discord
        except ImportError as exc:
            raise AdapterNotAvailableError(
                "discord.py-self is not installed; install the selfbot extra: "
                "pip install 'voicebridge[selfbot]'"
            ) from exc
        # Do not chunk all guild members at startup: the adapter only needs
        # messages and voice state updates, and chunking large guilds delays
        # READY and wastes memory on small hosts.
        return discord.Client(chunk_guilds_at_startup=False)

    def _create_audio_source(self, path: Path) -> Any:
        factory = self._audio_source_factory
        if factory is None:
            try:
                import discord
            except ImportError as exc:
                raise AdapterNotAvailableError(
                    "discord.py-self is not installed; install the selfbot extra: "
                    "pip install 'voicebridge[selfbot]'"
                ) from exc
            executable = self._ffmpeg_executable

            def _default_factory(source_path: Path) -> Any:
                return discord.FFmpegPCMAudio(str(source_path), executable=executable)

            factory = _default_factory
            self._audio_source_factory = factory
        return factory(path)

    def _register_events(self, client: Any) -> None:
        register = getattr(client, "event", None)
        if not callable(register):
            raise TypeError("Discord client does not provide event() registration")

        async def on_ready() -> None:
            self._gateway_ready = True
            if self._ready_event is not None:
                self._ready_event.set()
            user = getattr(client, "user", None)
            log.info("Discord selfbot connected (user_id=%s)", getattr(user, "id", "unknown"))

        async def on_disconnect() -> None:
            self._gateway_ready = False
            log.warning("Discord gateway disconnected; discord.py-self will reconnect")

        async def on_resumed() -> None:
            self._gateway_ready = True
            log.info("Discord gateway connection resumed")

        async def on_message(message: Any) -> None:
            await self._handle_message(message)

        async def on_voice_state_update(member: Any, before: Any, after: Any) -> None:
            await self._handle_voice_state_update(member, before, after)

        async def on_raw_message_delete(payload: Any) -> None:
            await self._handle_raw_message_delete(payload)

        for handler in (
            on_ready,
            on_disconnect,
            on_resumed,
            on_message,
            on_voice_state_update,
            on_raw_message_delete,
        ):
            register(handler)

    async def _run_client(self) -> None:
        client = self._client
        if client is None:
            raise RuntimeError("Discord client is not initialized")
        try:
            await client.start(self._token)
        except asyncio.CancelledError:
            raise
        finally:
            self._gateway_ready = False

    async def _wait_until_ready(self) -> None:
        ready_event = self._ready_event
        task = self._client_task
        if ready_event is None or task is None:
            raise RuntimeError("Discord client is not started")
        ready_waiter = asyncio.create_task(
            ready_event.wait(), name="voicebridge-discord-ready"
        )
        try:
            done, _ = await asyncio.wait(
                {ready_waiter, task},
                timeout=self._ready_timeout_s,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if ready_waiter in done and ready_event.is_set():
                return
            if task in done:
                if task.cancelled():
                    raise ConnectionError("Discord client stopped before becoming ready")
                exc = task.exception()
                if exc is not None:
                    detail = str(exc).replace(self._token, "[REDACTED]")[:200]
                    raise ConnectionError(
                        "Discord client stopped before becoming ready: "
                        f"{type(exc).__name__}: {detail}"
                    ) from exc
                raise ConnectionError("Discord client stopped before becoming ready")
            raise TimeoutError(
                f"Discord client did not become ready within {self._ready_timeout_s:g}s"
            )
        finally:
            if not ready_waiter.done():
                ready_waiter.cancel()
            with suppress(asyncio.CancelledError):
                await ready_waiter

    def _on_client_task_done(self, task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if self._closing or self._closed:
            return
        if exc is not None:
            log.error("Discord client task stopped with %s", type(exc).__name__)
        else:
            log.warning("Discord client task stopped unexpectedly")
        if self._voice_client is None or self._events is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.create_task(
            self._emit_voice_disconnected(), name="voicebridge-selfbot-gateway-lost"
        )

    async def _emit_voice_disconnected(self) -> None:
        if self._closing or self._closed:
            return
        self._stop_current_playback_sync()
        events = self._events
        if events is None:
            return
        try:
            await events.on_voice_disconnected()
        except Exception:  # noqa: BLE001 - event handler failures must not crash callbacks
            log.exception("on_voice_disconnected handler failed")

    # ---- DiscordEvents source callbacks --------------------------------
    async def _handle_message(self, message: Any) -> None:
        author = getattr(message, "author", None)
        if author is None:
            return
        author_id = getattr(author, "id", None)
        if author_id is None:
            return
        if self._target_user_id is not None and str(author_id) != self._target_user_id:
            return
        channel = getattr(message, "channel", None)
        channel_id = getattr(channel, "id", None)
        if channel_id is None:
            channel_id = getattr(message, "channel_id", None)
        message_id = getattr(message, "id", None)
        if channel_id is None or message_id is None:
            return
        guild = getattr(message, "guild", None)
        guild_id = getattr(guild, "id", None)
        content = getattr(message, "content", None)
        if not isinstance(content, str):
            content = "" if content is None else str(content)
        created_at = getattr(message, "created_at", None)
        incoming = IncomingMessage(
            message_id=str(message_id),
            guild_id=str(guild_id) if guild_id is not None else None,
            channel_id=str(channel_id),
            author_id=str(author_id),
            author_is_bot=bool(getattr(author, "bot", False)),
            content=content,
            created_at=created_at if created_at is not None else utc_now(),
        )
        await self._require_events().on_message(incoming)

    async def _handle_raw_message_delete(self, payload: Any) -> None:
        message_id = getattr(payload, "message_id", None)
        if message_id is None:
            return
        channel_id = getattr(payload, "channel_id", None)
        await self._require_events().on_message_deleted(
            str(message_id), str(channel_id) if channel_id is not None else None
        )

    async def _handle_voice_state_update(
        self, member: Any, before: Any, after: Any
    ) -> None:
        member_id = getattr(member, "id", None)
        if member_id is None:
            return
        before_channel = getattr(before, "channel", None)
        after_channel = getattr(after, "channel", None)

        self_user = getattr(self._client, "user", None) if self._client is not None else None
        self_user_id = getattr(self_user, "id", None)
        if self_user_id is not None and member_id == self_user_id:
            if (
                after_channel is None
                and before_channel is not None
                and not self._suppress_self_disconnect
            ):
                # Ignore a stale leave event for a channel we already left while
                # switching to another voice channel.
                before_id = getattr(before_channel, "id", None)
                current_channel = getattr(self._voice_client, "channel", None)
                current_id = getattr(current_channel, "id", None)
                if current_id is None or before_id is None or current_id == before_id:
                    self._stop_current_playback_sync()
                    events = self._events
                    if events is not None:
                        try:
                            await events.on_voice_disconnected()
                        except Exception:  # noqa: BLE001
                            log.exception("on_voice_disconnected handler failed")
            return

        if self._target_user_id is not None and str(member_id) != self._target_user_id:
            return

        guild = getattr(member, "guild", None)
        guild_id = getattr(guild, "id", None)
        if guild_id is None and after_channel is not None:
            guild_id = getattr(getattr(after_channel, "guild", None), "id", None)
        if guild_id is None and before_channel is not None:
            guild_id = getattr(getattr(before_channel, "guild", None), "id", None)
        channel_id = getattr(after_channel, "id", None) if after_channel is not None else None
        state = VoiceState(
            user_id=str(member_id),
            guild_id=str(guild_id) if guild_id is not None else "",
            channel_id=str(channel_id) if channel_id is not None else None,
        )
        await self._require_events().on_voice_state(state)

    # ---- voice ---------------------------------------------------------
    @property
    def is_voice_connected(self) -> bool:
        voice = self._voice_client
        return voice is not None and self._is_voice_connected(voice)

    @staticmethod
    def _is_voice_connected(voice: Any) -> bool:
        checker = getattr(voice, "is_connected", None)
        if not callable(checker):
            return False
        try:
            return bool(checker())
        except Exception:  # noqa: BLE001 - treat broken checks as disconnected
            return False

    @staticmethod
    def _is_voice_playing(voice: Any) -> bool:
        checker = getattr(voice, "is_playing", None)
        if not callable(checker):
            return False
        try:
            return bool(checker())
        except Exception:  # noqa: BLE001
            return False

    def _inner_connect_timeout(self) -> float:
        return max(0.05, self._connect_timeout_s - _CONNECT_TIMEOUT_MARGIN_S)

    def _candidates_voice_clients(self, client: Any, guild: Any = None) -> list[Any]:
        result: list[Any] = []
        for voice in (
            self._voice_client,
            getattr(guild, "voice_client", None) if guild is not None else None,
        ):
            if voice is not None and not any(voice is item for item in result):
                result.append(voice)
        if client is not None:
            voice_clients = getattr(client, "voice_clients", None) or ()
            try:
                for voice in voice_clients:
                    if voice is not None and not any(voice is item for item in result):
                        result.append(voice)
            except TypeError:
                pass
        return result

    async def join_voice(self, guild_id: str, channel_id: str) -> None:
        client = self._client
        if client is None or self._closed or not self._started:
            raise ConnectionError("Discord client is not started")
        try:
            guild_id_int = int(guild_id)
            channel_id_int = int(channel_id)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"Invalid Discord guild/channel id: {guild_id!r}/{channel_id!r}"
            ) from exc

        guild = None
        get_guild = getattr(client, "get_guild", None)
        if callable(get_guild):
            guild = get_guild(guild_id_int)
        if guild is None:
            raise ConnectionError(f"Discord guild {guild_id} is not available")

        channel = None
        guild_get_channel = getattr(guild, "get_channel", None)
        if callable(guild_get_channel):
            channel = guild_get_channel(channel_id_int)
        if channel is None:
            client_get_channel = getattr(client, "get_channel", None)
            if callable(client_get_channel):
                channel = client_get_channel(channel_id_int)
        if channel is None:
            fetch_channel = getattr(client, "fetch_channel", None)
            if callable(fetch_channel):
                try:
                    channel = await fetch_channel(channel_id_int)
                except Exception as exc:  # noqa: BLE001 - normalize lookup failures
                    raise ConnectionError(
                        f"Discord voice channel {channel_id} is not available"
                    ) from exc
        if channel is None:
            raise ConnectionError(f"Discord voice channel {channel_id} is not available")
        connect = getattr(channel, "connect", None)
        if not callable(connect):
            raise ConnectionError(
                f"Discord channel {channel_id} is not a connectable voice channel"
            )

        # Silence own-user leave notifications while switching/cleaning up.
        self._suppress_self_disconnect = True
        for existing in self._candidates_voice_clients(client, guild):
            existing_channel = getattr(existing, "channel", None)
            existing_channel_id = getattr(existing_channel, "id", None)
            if self._is_voice_connected(existing) and existing_channel_id == channel_id_int:
                self._voice_client = existing
                self._suppress_self_disconnect = False
                return
            await self._disconnect_voice_client(existing, timeout=self._leave_timeout_s)
        self._voice_client = None

        try:
            voice = await connect(
                timeout=self._inner_connect_timeout(),
                reconnect=True,
                self_deaf=self._self_deaf,
                self_mute=self._self_mute,
            )
        except asyncio.CancelledError:
            await self._cleanup_failed_join(client, guild)
            raise
        except Exception:
            await self._cleanup_failed_join(client, guild)
            raise
        if voice is None:
            await self._cleanup_failed_join(client, guild)
            raise ConnectionError("Discord voice connect returned no voice client")
        self._voice_client = voice
        self._suppress_self_disconnect = False
        log.info(
            "Connected to Discord voice channel %s in guild %s", channel_id, guild_id
        )

    async def _cleanup_failed_join(self, client: Any, guild: Any) -> None:
        self._suppress_self_disconnect = True
        timeout = min(1.0, self._leave_timeout_s)
        for voice in self._candidates_voice_clients(client, guild):
            try:
                await self._disconnect_voice_client(voice, timeout=timeout)
            except BaseException:  # noqa: BLE001 - preserve the original failure
                pass
        self._voice_client = None

    async def leave_voice(self) -> None:
        self._suppress_self_disconnect = True
        self._stop_current_playback_sync()
        candidates = self._candidates_voice_clients(self._client)
        try:
            for voice in candidates:
                await self._disconnect_voice_client(voice, timeout=self._leave_timeout_s)
        finally:
            self._voice_client = None

    @staticmethod
    def _cleanup_voice_client(voice: Any) -> None:
        cleanup = getattr(voice, "cleanup", None)
        if callable(cleanup):
            with suppress(Exception):
                cleanup()

    async def _disconnect_voice_client(self, voice: Any, *, timeout: float) -> None:
        stop = getattr(voice, "stop", None)
        if callable(stop):
            with suppress(Exception):
                stop()
        disconnect = getattr(voice, "disconnect", None)
        if not callable(disconnect):
            self._cleanup_voice_client(voice)
            return
        try:
            result = disconnect(force=True)
            if asyncio.iscoroutine(result) or isinstance(result, asyncio.Future):
                await asyncio.wait_for(result, timeout=max(0.01, timeout))
        except asyncio.CancelledError:
            self._cleanup_voice_client(voice)
            raise
        except TimeoutError:
            log.warning("Timed out waiting for Discord voice disconnect confirmation")
            self._cleanup_voice_client(voice)
        except Exception as exc:  # noqa: BLE001 - disconnect is best-effort
            log.warning("Discord voice disconnect failed: %s", type(exc).__name__)
            self._cleanup_voice_client(voice)

    # ---- playback ------------------------------------------------------
    async def play_audio(self, path: Path) -> None:
        path = Path(path)
        if not path.is_file():
            raise AudioPlaybackError(f"Audio file does not exist: {path.name}")
        voice = self._voice_client
        if voice is None or not self._is_voice_connected(voice):
            raise AudioPlaybackError("Not connected to Discord voice")
        if self._playback is not None or self._is_voice_playing(voice):
            raise AudioPlaybackError("Audio playback is already in progress")
        try:
            source = self._create_audio_source(path)
        except AdapterNotAvailableError:
            raise
        except Exception as exc:  # noqa: BLE001 - normalize source/ffmpeg failures
            raise AudioPlaybackError(
                "Failed to create audio source; check that ffmpeg is installed"
            ) from exc

        loop = asyncio.get_running_loop()
        playback = _Playback(future=loop.create_future(), path=path, source=source)
        self._playback = playback

        def _after(error: BaseException | None) -> None:
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(self._finish_playback, playback, error)

        try:
            voice.play(source, after=_after)
        except Exception as exc:  # noqa: BLE001 - normalize discord playback failures
            if self._playback is playback:
                self._playback = None
            cleanup = getattr(source, "cleanup", None)
            if callable(cleanup):
                with suppress(Exception):
                    cleanup()
            raise AudioPlaybackError(
                f"Failed to start audio playback: {type(exc).__name__}"
            ) from exc

        try:
            await playback.future
        except asyncio.CancelledError:
            playback.stop_requested = True
            stop = getattr(voice, "stop", None)
            if callable(stop):
                with suppress(Exception):
                    stop()
            raise
        finally:
            if self._playback is playback:
                self._playback = None
        if playback.error is not None and not playback.stop_requested:
            raise AudioPlaybackError(
                f"Audio playback failed: {type(playback.error).__name__}"
            ) from playback.error

    def _finish_playback(self, playback: _Playback, error: BaseException | None) -> None:
        if playback.finished:
            return
        playback.finished = True
        playback.error = error
        if not playback.future.done():
            playback.future.set_result(None)

    def _stop_current_playback_sync(self) -> None:
        playback = self._playback
        if playback is None or playback.stop_requested:
            return
        playback.stop_requested = True
        voice = self._voice_client
        if voice is None:
            self._finish_playback(playback, None)
            return
        stop = getattr(voice, "stop", None)
        if callable(stop):
            try:
                stop()
            except Exception:  # noqa: BLE001 - never leave the wait hanging
                log.exception("Failed to stop Discord voice playback")
                self._finish_playback(playback, None)
        else:
            self._finish_playback(playback, None)

    async def stop_playback(self) -> None:
        self._stop_current_playback_sync()


__all__ = ["SelfbotDiscordAdapter"]
