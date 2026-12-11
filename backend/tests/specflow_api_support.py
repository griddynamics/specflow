"""Shared offline fixtures for the specflow API tests (no tests in here).

An in-memory repository stands in for ``db.repositories`` (the real
queries are covered by the tier-2 tests), the object store is the in-memory
store, the parse queue (``FakeParses``) and the graph store are small fakes, and tokens are real RS256 JWTs signed
for the run's loopback IdP and checked by the real ``OidcJwtVerifier``.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest_asyncio

from api.app import create_app
from api.runtime import Runtime
from db import parse_jobs
from health import Readiness
from object_store_fake import InMemoryObjectStore
from settings import RoleSettings, load_settings
from specflow_auth_support import session_idp
from specflow_batches_support import FakeBatches
from test_specflow_api_fakes import FakeRepo

PDF = b"%PDF-1.4\n" + b"synthetic body\n" * 20


def token(email: str = "alice@example.com", sub: str | None = None, **claims: Any) -> str:
    idp = session_idp()
    now = int(time.time())
    payload = {
        "iss": idp.issuer,
        "aud": "specflow-api",
        "azp": "specflow-web",
        "typ": "Bearer",
        "sub": sub or f"user:{email}",
        "email": email,
        "email_verified": True,
        "name": email.split("@", maxsplit=1)[0].title(),
        "iat": now,
        "exp": now + 300,
    }
    payload.update(claims)
    return idp.sign({k: v for k, v in payload.items() if v is not None})


def bearer(email: str = "alice@example.com", **claims: Any) -> dict[str, str]:
    return {"Authorization": f"Bearer {token(email, **claims)}"}


@dataclass
class FakeParses:
    """The parse queue of the API tests (``db.parse_jobs.enqueue`` as ``api.runtime.queue_parse`` calls it): ``calls``
    holds the queued documents in order, one per job; ``attempts`` counts every enqueue; ``fail`` makes the next ones
    raise.

    Like the table, a document whose job exists already is not queued again (``enqueue`` answers ``False``).
    """

    calls: list[uuid.UUID] = field(default_factory=list)
    attempts: int = 0
    fail: Exception | None = None

    async def enqueue(self, _session: Any, project_id: uuid.UUID, document_id: uuid.UUID) -> bool:
        del project_id
        if self.fail is not None:
            raise self.fail
        self.attempts += 1
        if document_id in self.calls:
            return False
        self.calls.append(document_id)
        return True

    def install(self, monkeypatch: Any) -> None:
        """``api.runtime.queue_parse`` calls ``self.enqueue`` as it is at the call: a test may replace it on the
        instance."""

        async def enqueue(session: Any, project_id: uuid.UUID, document_id: uuid.UUID) -> bool:
            return bool(await self.enqueue(session, project_id, document_id))

        monkeypatch.setattr(parse_jobs, "enqueue", enqueue)


class FakeDriveImports:
    """``Runtime.drive_imports`` of the API tests: records the starts and the cancels; ``running`` holds the sources
    whose import still runs (a start adds one), ``start_error`` is raised by every start, ``cancel_error`` by every
    cancel."""

    def __init__(self) -> None:
        self.started: list[tuple[uuid.UUID, uuid.UUID, list[str]]] = []
        self.cancelled: list[uuid.UUID] = []
        self.running: set[uuid.UUID] = set()
        self.start_error: Exception | None = None
        self.cancel_error: Exception | None = None

    def start(self, project_id: uuid.UUID, connection_id: uuid.UUID, exclude: Any = ()) -> None:
        if self.start_error is not None:
            raise self.start_error
        self.started.append((project_id, connection_id, list(exclude)))
        self.running.add(connection_id)

    def is_running(self, connection_id: uuid.UUID) -> bool:
        return connection_id in self.running

    async def cancel(self, connection_id: uuid.UUID) -> None:
        if self.cancel_error is not None:
            raise self.cancel_error
        self.cancelled.append(connection_id)
        self.running.discard(connection_id)

    async def aclose(self) -> None:
        self.running.clear()


class FakeGraphStore:
    """The graph store the runtime holds; no request handler may use it (only ``/readyz``)."""

    def __init__(self) -> None:
        self.queries = 0

    def executor(self) -> Any:
        self.queries += 1
        raise ConnectionError("graph down")

    async def check(self) -> None:
        self.queries += 1
        raise ConnectionError("graph down")


@dataclass
class Harness:
    app: Any
    client: httpx.AsyncClient
    repo: FakeRepo
    store: InMemoryObjectStore
    parses: FakeParses
    graph_store: FakeGraphStore
    runtime: Runtime
    probes: dict[str, Any]
    batches: FakeBatches | None = None  # the live tier has no in-memory model


def api_settings(valid_env: dict[str, str]) -> RoleSettings:
    return load_settings("api", valid_env)


@pytest_asyncio.fixture
async def harness(monkeypatch, valid_env):
    fake = FakeRepo()
    fake.install(monkeypatch)
    batches = FakeBatches(fake)
    batches.install(monkeypatch)
    store, parses, graph_store = (
        InMemoryObjectStore(),
        FakeParses(),
        FakeGraphStore(),
    )
    parses.install(monkeypatch)
    batches.store = store
    settings = api_settings(valid_env)
    probes: dict[str, Any] = {}

    async def ok() -> None:
        return None

    for name in ("database", "graph"):
        probes[name] = ok

    async def factory(settings: RoleSettings) -> Runtime:
        return Runtime(
            settings=settings,
            session_factory=fake,
            store=store,
            graph_store=graph_store,
            readiness=Readiness(probes, ttl=0),
            drive_imports=FakeDriveImports(),
        )

    app = create_app(settings, runtime_factory=factory)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield Harness(
                app,
                client,
                fake,
                store,
                parses,
                graph_store,
                app.state.runtime,
                probes,
                batches,
            )
