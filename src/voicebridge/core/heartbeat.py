from __future__ import annotations

import asyncio
import logging
import os
import time
from pathlib import Path

from voicebridge.utils.tempfiles import safe_unlink

log = logging.getLogger(__name__)


class Heartbeat:
    """Writes a timestamp file periodically; used by Docker HEALTHCHECK without an HTTP server."""

    def __init__(self, path: Path, *, interval_s: float = 10.0) -> None:
        self.path = Path(path)
        self.interval_s = interval_s
        self._stop: asyncio.Event | None = None
        self._task: asyncio.Task[None] | None = None

    def write(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(f"{time.time():.6f}", encoding="utf-8")
        os.replace(tmp, self.path)

    async def start(self) -> None:
        if self._task is not None:
            return
        self.write()
        self._stop = asyncio.Event()
        self._task = asyncio.create_task(self._run(), name="voicebridge-heartbeat")

    async def _run(self) -> None:
        assert self._stop is not None
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval_s)
            except TimeoutError:
                try:
                    self.write()
                except OSError:
                    log.exception("Failed to write heartbeat file")

    async def stop(self) -> None:
        if self._stop is not None:
            self._stop.set()
        task = self._task
        self._task = None
        if task is not None:
            try:
                await asyncio.wait_for(task, timeout=2.0)
            except (TimeoutError, asyncio.CancelledError):
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        safe_unlink(self.path)

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()
