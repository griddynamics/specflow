"""Tier 1 (+ one tier-2 check): the S7 follow-up fixes.

Database outage as 503, the ``Allow`` header on 405 and the uvicorn server header.
"""

from __future__ import annotations

import socket
from dataclasses import replace

import asyncpg
import httpx
import pytest
from sqlalchemy.exc import (
    DBAPIError,
    IntegrityError,
    OperationalError,
    ProgrammingError,
)

from api import server
from api.app import create_app
from api.runtime import Runtime
from db.session import build_engine, build_session_factory
from health import Readiness
from logger_harness import events, fields
from settings import load_settings
from specflow_api_support import (
    FakeGraphStore,
    bearer,
)
from specflow_live import requires_live

# ---- 1. database outage ----------------------------------------------------


def raising_factory(error: BaseException):
    class Session:
        async def __aenter__(self):
            raise error

        async def __aexit__(self, *exc):
            return None

    return Session


def operational() -> OperationalError:
    return OperationalError("SELECT secret_host", {}, OSError("host=db.internal pw=hunter2"))


def invalidated() -> DBAPIError:
    error = DBAPIError("SELECT 1", {}, Exception("driver text"))
    error.connection_invalidated = True
    return error


async def runtime_with(harness, error):
    harness.runtime.session_factory = raising_factory(error)


@pytest.mark.parametrize(
    "error",
    [
        operational(),
        invalidated(),
        ConnectionRefusedError("refused host=db.internal"),
        OSError("unreachable"),
        TimeoutError("slow"),
    ],
)
async def test_database_connectivity_failures_are_503(harness, error, caplog):
    await runtime_with(harness, error)
    with caplog.at_level("DEBUG"):
        response = await harness.client.get("/api/v1/me", headers=bearer())
    assert response.status_code == 503
    assert response.json() == {
        "error": {
            "code": "database_unavailable",
            "message": "The database is unavailable. Try again later.",
            "details": {},
        }
    }
    for leaked in ("db.internal", "hunter2", "driver text", "secret_host"):
        assert leaked not in response.text and leaked not in caplog.text
    [record] = events(caplog, "api.database.unavailable")
    assert fields(record)["error_type"] == type(error).__name__


@pytest.mark.parametrize(
    "error",
    [
        ProgrammingError("SELECT 1", {}, Exception("bad sql")),
        IntegrityError("INSERT", {}, Exception("dup")),
        DBAPIError("SELECT 1", {}, Exception("plain")),
        ValueError("a genuine bug"),
        KeyError("x"),
    ],
)
async def test_programming_errors_stay_500(harness, error):
    await runtime_with(harness, error)
    response = await harness.client.get("/api/v1/me", headers=bearer())
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal_error"


async def test_asyncpg_connection_errors_are_503(harness):

    await runtime_with(harness, asyncpg.exceptions.ConnectionDoesNotExistError("gone"))
    response = await harness.client.get("/api/v1/me", headers=bearer())
    assert response.status_code == 503


@requires_live("POSTGRES")
async def test_a_real_unreachable_database_is_503(configured_database, valid_env):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]
    unreachable = configured_database.model_copy(update={"host": "127.0.0.1", "port": closed_port})
    engine = build_engine(unreachable)
    settings = replace(load_settings("api", valid_env), database=unreachable)

    async def build(settings):
        return Runtime(
            settings=settings,
            session_factory=build_session_factory(engine),
            store=None,
            graph_store=FakeGraphStore(),
            readiness=Readiness({}, ttl=0),
        )

    app = create_app(settings, runtime_factory=build)
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                response = await client.get("/api/v1/projects", headers=bearer())
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "database_unavailable"
        assert str(closed_port) not in response.text
    finally:
        await engine.dispose()


# ---- 2. Allow header -------------------------------------------------------


async def test_a_405_keeps_the_allow_header(harness):
    response = await harness.client.post("/api/v1/me", headers=bearer())
    assert response.status_code == 405
    assert response.json()["error"]["code"] == "method_not_allowed"
    allowed = {m.strip() for m in response.headers["allow"].split(",")}
    assert allowed == {"GET"}


async def test_a_401_keeps_www_authenticate(harness):
    response = await harness.client.get("/api/v1/me")
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


# ---- 3. server header ------------------------------------------------------


def test_the_uvicorn_config_hides_the_server_header_and_keeps_date(monkeypatch, valid_env):
    seen: dict = {}

    class FakeServer:
        def __init__(self, config) -> None:
            seen["config"] = config

        def run(self) -> None:
            return None

    monkeypatch.setattr(server.uvicorn, "Server", FakeServer)
    server.run(load_settings("api", valid_env))
    assert seen["config"].server_header is False
    assert seen["config"].date_header is True
