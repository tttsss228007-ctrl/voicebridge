from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import FastAPI, Response

StatusProvider = Callable[[], Awaitable[dict[str, Any]]]


def create_api_app(status_provider: StatusProvider) -> FastAPI:
    """Minimal FastAPI app for liveness/readiness. Disabled by default in config."""
    app = FastAPI(title="VoiceBridge", docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/ready")
    async def ready(response: Response) -> dict[str, Any]:
        info = await status_provider()
        is_ready = bool(info.get("ready"))
        response.status_code = 200 if is_ready else 503
        payload = dict(info)
        payload.setdefault("status", "ready" if is_ready else "not_ready")
        return payload

    return app
