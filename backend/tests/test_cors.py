import asyncio
from uuid import uuid4

import httpx
import pytest
from fastapi import Request

from briefready.api.common import owner_token
from briefready.config import cors_allowed_origins
from briefready.main import create_app


def test_cors_allows_frontend_headers_without_bypassing_auth(monkeypatch):
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "https://briefready.vercel.app/, https://preview.example.test")
    allowed = "https://briefready.vercel.app"
    path = f"/api/projects/{uuid4()}/brief/pdf"
    app = create_app()

    @app.app.get("/api/cors-test")
    async def protected(request: Request):
        owner_token(request.headers.get("Authorization"))

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://api.example.test") as client:
            options = {"Access-Control-Request-Method": "POST",
                       "Access-Control-Request-Headers": "authorization, content-type, idempotency-key, x-share-token"}
            preflight = await client.options(path, headers={"Origin": allowed, **options})
            assert preflight.status_code == 200
            assert preflight.headers["access-control-allow-origin"] == allowed
            assert "idempotency-key" in preflight.headers["access-control-allow-headers"].lower()
            rejected = await client.options(path, headers={"Origin": "https://unlisted.example.test", **options})
            assert rejected.status_code == 400
            assert "access-control-allow-origin" not in rejected.headers

            owner_required = await client.get("/api/cors-test", headers={"Origin": allowed})
            assert owner_required.status_code == 401
            assert owner_required.headers["access-control-allow-origin"] == allowed
            assert owner_required.headers["access-control-expose-headers"] == "Content-Disposition"
            assert "access-control-allow-credentials" not in owner_required.headers

    asyncio.run(exercise())


@pytest.mark.parametrize("invalid", ["*", "https://*.vercel.app", "https://example.test/app", "null"])
def test_cors_rejects_invalid_allowlist_values(monkeypatch, invalid):
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", invalid)
    with pytest.raises(ValueError, match="exact HTTP or HTTPS origins"):
        cors_allowed_origins()
