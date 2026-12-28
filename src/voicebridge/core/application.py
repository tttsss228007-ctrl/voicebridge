from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from voicebridge import __version__
from voicebridge.commands.dedup import MessageDeduplicator
from voicebridge.commands.parser import CommandParser
from voicebridge.config.loader import ConfigError
from voicebridge.config.settings import AppSettings, Secrets
from voicebridge.core.event_bus import EventBus
from voicebridge.core.events import ErrorOccurred, ServiceStarted, ServiceStopping
from voicebridge.core.heartbeat import Heartbeat
from voicebridge.core.session_manager import SessionManager
from voicebridge.core.state_machine import State
from voicebridge.discord.interface import DiscordAdapter
from voicebridge.healthcheck import check_heartbeat_file
from voicebridge.logging.event_logger import EventLogger
from voicebridge.storage.cleanup import HistoryCleaner
from voicebridge.storage.database import Database
from voicebridge.storage.repositories import HistoryRepository, SettingsRepository
from voicebridge.tts.interface import TTSEngine, TTSError
from voicebridge.tts.preferences import EffectiveTTSSettings, TTSSettingsStore
from voicebridge.utils.tempfiles import prepare_temp_dir, safe_unlink

log = logging.getLogger(__name__)


def _error_type(exc: BaseException) -> str:
    if isinstance(exc, TTSError):
        return exc.code.value
    return type(exc).__name__


class Application:
    """Composition root and lifecycle owner: storage -> TTS -> adapter -> background tasks."""

    def __init__(
        self,
        settings: AppSettings,
        *,
        adapter: DiscordAdapter,
        tts: TTSEngine,
        secrets: Secrets | None = None,
        bus: EventBus | None = None,
    ) -> None:
        self.settings = settings
        self.adapter = adapter
        self.tts = tts
        self.secrets = secrets
        self.bus = bus or EventBus()

        self.database = Database(settings.storage.database_path)
        self.history = HistoryRepository(self.database.session_factory)
        self.settings_repo = SettingsRepository(self.database.session_factory)
        self.tts_settings = TTSSettingsStore(self.settings_repo, settings.tts)
        self.effective_tts: EffectiveTTSSettings | None = None
        self.cleaner = HistoryCleaner(
            self.history,
            retention_hours=settings.storage.history_retention_hours,
            interval_s=settings.storage.cleanup_interval_s,
            bus=self.bus,
        )
        self.heartbeat = Heartbeat(
            settings.health.heartbeat_file,
            interval_s=settings.health.heartbeat_interval_s,
        )
        self.session_manager: SessionManager | None = None

        self._event_logger = EventLogger()
        self._unsubscribers: list[Any] = []
        self._stop_event = asyncio.Event()
        self._cleaner_task: asyncio.Task[None] | None = None
        self._api_task: asyncio.Task[None] | None = None
        self._api_server: Any | None = None
        self._started = False
        self._stopped = False
        self._ready = False

    # ---- status --------------------------------------------------------
    async def status(self) -> dict[str, Any]:
        if not self._started or self._stopped:
            return {
                "ready": False,
                "state": State.STOPPING.value if self._stopped else State.STARTING.value,
            }
        heartbeat_ok, heartbeat_message = check_heartbeat_file(
            self.settings.health.heartbeat_file, self.settings.health.heartbeat_max_age_s
        )
        manager = self.session_manager
        state = manager.state.value if manager is not None else State.STARTING.value
        ready = bool(
            self._ready
            and heartbeat_ok
            and manager is not None
            and manager.state is not State.STOPPING
        )
        return {
            "ready": ready,
            "state": state,
            "heartbeat_ok": heartbeat_ok,
            "heartbeat": heartbeat_message,
            "active_session_id": manager.active_session_id if manager is not None else None,
        }

    # ---- lifecycle -----------------------------------------------------
    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._unsubscribers.append(self._event_logger.register(self.bus))
        try:
            await self.database.connect()
            stale = await self.history.mark_stale_as_cancelled()
            if stale:
                log.info("Marked %s stale history rows as CANCELLED", stale)
            prepare_temp_dir(self.settings.storage.temp_dir)

            target_user_id = self.settings.discord.target_user_id
            if not target_user_id:
                raise ConfigError("discord.target_user_id must be set")

            # Voice preferences live in SQLite: seeded from config on first run,
            # persisted voice/speed take priority over YAML on later runs.
            effective_tts = await self.tts_settings.load_or_seed()
            self.effective_tts = effective_tts
            log.info(
                "TTS settings: engine=%s voice=%s speed=%s",
                effective_tts.engine,
                effective_tts.voice,
                effective_tts.speed,
            )
            await self.tts.configure(voice=effective_tts.voice, speed=effective_tts.speed)
            await self.tts.validate()
            await self.tts.warmup()

            manager = SessionManager(
                adapter=self.adapter,
                tts=self.tts,
                history=self.history,
                bus=self.bus,
                target_user_id=target_user_id,
                parser=CommandParser(
                    prefix=self.settings.discord.command_prefix,
                    max_length=self.settings.queue.max_message_length,
                ),
                deduplicator=MessageDeduplicator(),
                queue_max_size=self.settings.queue.max_size,
                temp_dir=self.settings.storage.temp_dir,
                synthesis_timeout_s=self.settings.tts.synthesis_timeout_s,
                tts_voice=effective_tts.voice,
                tts_speed=effective_tts.speed,
                initial_delay_ms=self.settings.session.initial_delay_ms,
                connect_max_retries=self.settings.session.connect_max_retries,
                reconnect_backoff_ms=self.settings.session.reconnect_backoff_ms,
                error_cooldown_ms=self.settings.session.error_cooldown_ms,
                connect_timeout_s=self.settings.discord.connect_timeout_s,
                leave_timeout_s=self.settings.discord.leave_timeout_s,
            )
            self.session_manager = manager
            self.adapter.bind_events(manager)
            await manager.start()
            await self.adapter.start()

            await self.cleaner.run_once()
            self._cleaner_task = asyncio.create_task(
                self.cleaner.run(self._stop_event), name="voicebridge-history-cleaner"
            )
            await self.heartbeat.start()
            if self.settings.api.enabled:
                await self._start_api()
            self._ready = True
            await self.bus.publish(ServiceStarted(version=__version__))
        except Exception as exc:  # noqa: BLE001 - clean up partially started components
            await self.bus.publish(
                ErrorOccurred(
                    component="application",
                    error_type=_error_type(exc),
                    message="startup failed",
                )
            )
            await self.stop(reason="startup_failed")
            raise

    async def stop(self, *, reason: str = "shutdown") -> None:
        if not self._started or self._stopped:
            return
        self._stopped = True
        self._ready = False
        await self.bus.publish(ServiceStopping(reason=reason))

        await self._stop_api()

        self._stop_event.set()
        cleaner = self._cleaner_task
        self._cleaner_task = None
        if cleaner is not None and not cleaner.done():
            try:
                await asyncio.wait_for(cleaner, timeout=2.0)
            except TimeoutError:
                cleaner.cancel()
                await asyncio.gather(cleaner, return_exceptions=True)

        try:
            await self.heartbeat.stop()
        except Exception:  # noqa: BLE001
            log.exception("Heartbeat stop failed")

        if self.session_manager is not None:
            try:
                await self.session_manager.stop()
            except Exception:  # noqa: BLE001
                log.exception("Session manager stop failed")

        try:
            await self.adapter.close()
        except Exception:  # noqa: BLE001
            log.exception("Discord adapter close failed")

        try:
            await self.tts.close()
        except Exception:  # noqa: BLE001
            log.exception("TTS close failed")

        self._cleanup_temp_dir()

        try:
            await self.database.close()
        except Exception:  # noqa: BLE001
            log.exception("Database close failed")

        for unsubscribe in self._unsubscribers:
            unsubscribe()
        self._unsubscribers.clear()

    # ---- API -----------------------------------------------------------
    async def _start_api(self) -> None:
        import uvicorn

        from voicebridge.api.app import create_api_app

        port = self.settings.api.port
        env_port = os.environ.get("PORT")
        if env_port and env_port.isdigit():
            port = int(env_port)
        config = uvicorn.Config(
            create_api_app(self.status),
            host=self.settings.api.host,
            port=port,
            log_config=None,
            access_log=False,
        )
        class _NoSignalServer(uvicorn.Server):
            # Signal handling is owned by main(); uvicorn must not install its own handlers.
            @contextmanager
            def capture_signals(self) -> Iterator[None]:
                yield

        server = _NoSignalServer(config)
        self._api_server = server
        self._api_task = asyncio.create_task(server.serve(), name="voicebridge-api")
        for _ in range(100):
            if server.started:
                return
            if self._api_task.done():
                exc = self._api_task.exception() if not self._api_task.cancelled() else None
                raise RuntimeError(f"API server failed to start: {exc!r}")
            await asyncio.sleep(0.05)
        raise RuntimeError("API server did not start in time")

    async def _stop_api(self) -> None:
        server = self._api_server
        task = self._api_task
        self._api_server = None
        self._api_task = None
        if server is not None:
            server.should_exit = True
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(task, timeout=5.0)
            except (TimeoutError, asyncio.CancelledError):
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            except Exception:  # noqa: BLE001
                log.exception("API server stopped with an error")
        elif task is not None and task.exception() is not None:
            log.warning("API server task finished with an error")

    # ---- helpers -------------------------------------------------------
    def _cleanup_temp_dir(self) -> None:
        temp_dir = Path(self.settings.storage.temp_dir)
        try:
            entries = list(temp_dir.iterdir())
        except FileNotFoundError:
            return
        except OSError:
            log.exception("Failed to scan temp dir for cleanup")
            return
        for entry in entries:
            if entry.is_file() or entry.is_symlink():
                safe_unlink(entry)
