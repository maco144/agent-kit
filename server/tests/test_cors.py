"""Browsers may call the API only from the origins listed in AGENTKIT_CORS_ORIGINS."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.main import add_cors, app, cors_origins

LISTED = "https://app.example.com"
UNLISTED = "https://elsewhere.example.net"


def _preflight(origin: str) -> dict[str, str]:
    return {"Origin": origin, "Access-Control-Request-Method": "GET", "Access-Control-Request-Headers": "authorization"}


async def _get_and_preflight(target: FastAPI, origin: str):
    async with AsyncClient(transport=ASGITransport(app=target), base_url="http://test") as client:
        simple = await client.get("/", headers={"Origin": origin})
        preflight = await client.options("/", headers=_preflight(origin))
    return simple, preflight


def _app_with(monkeypatch, value: str) -> FastAPI:
    monkeypatch.setenv("AGENTKIT_CORS_ORIGINS", value)
    target = FastAPI()

    @target.get("/")
    async def root() -> dict[str, str]:
        return {"ok": "yes"}

    add_cors(target)
    return target


def test_no_origins_are_allowed_by_default(monkeypatch):
    monkeypatch.delenv("AGENTKIT_CORS_ORIGINS", raising=False)
    assert cors_origins() == []


async def test_the_app_does_not_allow_an_unlisted_origin():
    simple, preflight = await _get_and_preflight(app, UNLISTED)

    assert "access-control-allow-origin" not in simple.headers
    assert preflight.status_code == 400
    assert "access-control-allow-origin" not in preflight.headers


async def test_a_listed_origin_is_allowed_with_credentials(monkeypatch):
    target = _app_with(monkeypatch, f" {LISTED}/ , https://other.example.org")

    simple, preflight = await _get_and_preflight(target, LISTED)

    assert simple.headers["access-control-allow-origin"] == LISTED
    assert simple.headers["access-control-allow-credentials"] == "true"
    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] == LISTED


async def test_an_origin_missing_from_the_list_is_refused(monkeypatch):
    target = _app_with(monkeypatch, LISTED)

    simple, preflight = await _get_and_preflight(target, UNLISTED)

    assert "access-control-allow-origin" not in simple.headers
    assert preflight.status_code == 400


def test_a_wildcard_is_refused(monkeypatch):
    monkeypatch.setenv("AGENTKIT_CORS_ORIGINS", "*")
    with pytest.raises(ValueError, match="AGENTKIT_CORS_ORIGINS"):
        cors_origins()
