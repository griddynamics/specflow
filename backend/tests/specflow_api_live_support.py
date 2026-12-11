"""Shared tier-2 fixture: the API on a real, migrated scratch database (no tests in here).

Pending originals are the real tables (``PostgresObjectStore``); the parse queue is the real table (``LiveParses``
records what it queued). ``live`` is registered for the whole suite through ``conftest.pytest_plugins``.
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from typing import Any

import httpx
import pytest_asyncio

from api.app import create_app
from api.runtime import Runtime
from db import parse_jobs
from db.pending_originals import PostgresObjectStore
from db.session import build_engine, build_session_factory
from health import Readiness
from settings import load_settings
from specflow_api_support import FakeDriveImports, FakeGraphStore, FakeParses, Harness

#: The real enqueue, kept before ``FakeParses.install`` replaces ``db.parse_jobs.enqueue`` with the fake's.
_ENQUEUE = parse_jobs.enqueue


class LiveParses(FakeParses):
    """``db.parse_jobs.enqueue`` on the scratch database, recording each document it queued."""

    async def enqueue(self, session: Any, project_id: uuid.UUID, document_id: uuid.UUID) -> bool:
        if self.fail is not None:
            raise self.fail
        self.attempts += 1
        queued = await _ENQUEUE(session, project_id, document_id)
        if queued:
            self.calls.append(document_id)
        return queued


async def open_harness(migrated_database, valid_env):
    engine = build_engine(migrated_database)
    factory = build_session_factory(engine)
    settings = replace(load_settings("api", valid_env), database=migrated_database)
    store, graph_store = PostgresObjectStore(engine), FakeGraphStore()

    async def ok() -> None:
        return None

    async def build(settings):
        return Runtime(
            settings=settings,
            session_factory=factory,
            store=store,
            graph_store=graph_store,
            readiness=Readiness({"database": ok}, ttl=0),
            drive_imports=FakeDriveImports(),
        )

    app = create_app(settings, runtime_factory=build)
    return engine, factory, store, app


@pytest_asyncio.fixture
async def live(migrated_database, valid_env, monkeypatch):
    parses = LiveParses()
    parses.install(monkeypatch)
    engine, factory, store, app = await open_harness(migrated_database, valid_env)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield Harness(
                app,
                client,
                factory,
                store,
                parses,
                FakeGraphStore(),
                app.state.runtime,
                {},
            )
    await engine.dispose()
