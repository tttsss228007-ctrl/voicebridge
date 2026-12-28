from __future__ import annotations

from typing import Any

import httpx

from voicebridge.api.app import create_api_app


async def test_health_endpoint_returns_ok() -> None:
    async def provider() -> dict[str, Any]:
        return {"ready": True}

    app = create_api_app(provider)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://voicebridge.test"
    ) as client:
        response = await client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_ready_endpoint_reflects_provider_state() -> None:
    info: dict[str, Any] = {
        "ready": True,
        "state": "IDLE",
        "heartbeat_ok": True,
        "active_session_id": None,
    }

    async def provider() -> dict[str, Any]:
        return dict(info)

    app = create_api_app(provider)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://voicebridge.test"
    ) as client:
        response = await client.get("/ready")
        assert response.status_code == 200
        assert response.json() == {
            "ready": True,
            "state": "IDLE",
            "heartbeat_ok": True,
            "active_session_id": None,
            "status": "ready",
        }

        info["ready"] = False
        info["state"] = "STOPPING"
        response = await client.get("/ready")
        assert response.status_code == 503
        assert response.json()["ready"] is False
        assert response.json()["status"] == "not_ready"
        assert response.json()["state"] == "STOPPING"


async def test_ready_endpoint_preserves_explicit_status() -> None:
    async def provider() -> dict[str, Any]:
        return {"ready": False, "status": "degraded"}

    app = create_api_app(provider)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://voicebridge.test"
    ) as client:
        response = await client.get("/ready")
    assert response.status_code == 503
    assert response.json() == {"ready": False, "status": "degraded"}
