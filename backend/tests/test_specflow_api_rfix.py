"""Tier 1: R-code fixes in the API and provider (audit field, close paths)."""

from __future__ import annotations

from types import SimpleNamespace

import db.session as session_module
import temporal.client as temporal_module
from api import runtime as runtime_module
from logger_harness import events, fields
from settings import load_settings
from specflow_api_support import PDF, bearer
from storage.postgres import MAX_WRITERS

PDF_HEADERS = {"Content-Type": "application/pdf"}
MUTATIONS = (
    "api.project.created",
    "api.document.uploaded",
    "api.document.parse_started",
)


async def test_the_mutation_events_log_the_acting_user_and_no_email_or_token(
    harness,
    caplog,
):
    """R-code M3 (SPECS section 19, Repudiation)."""

    headers = bearer("carol.secret@example.com")
    with caplog.at_level("DEBUG"):
        created = await harness.client.post("/api/v1/projects", json={"name": "p"}, headers=headers)
        pid = created.json()["id"]
        started = await harness.client.post(
            f"/api/v1/projects/{pid}/sources/uploads", json={"expected_files": 1}, headers=headers
        )
        sid = started.json()["source"]["id"]
        added = await harness.client.post(
            f"/api/v1/projects/{pid}/sources/{sid}/files?filename=a.pdf",
            content=PDF,
            headers={**headers, **PDF_HEADERS},
        )
        assert added.status_code == 201

    [document] = harness.repo.documents.values()
    did = str(document.id)
    [user] = harness.repo.users.values()
    for event in MUTATIONS:
        [record] = events(caplog, event)
        logged = fields(record)
        assert logged["user_id"] == str(user.id), event
        assert logged["project_id"] == pid, event
    for event in MUTATIONS[1:]:
        assert fields(events(caplog, event)[0])["document_id"] == did
    assert "carol.secret" not in caplog.text
    assert headers["Authorization"].split()[1] not in caplog.text


def stub_runtime_services(monkeypatch) -> list[str]:
    """Engine, graph store and Temporal of ``build_runtime`` as stubs; returns the close order."""

    order: list[str] = []

    class Engine:
        def __init__(self, **pool):
            self.pool = pool

        async def dispose(self):
            order.append("store-engine" if self.pool else "engine")

    class GraphStore:
        async def close(self):
            order.append("graph")

        async def check(self):
            return None

    async def open_connection(settings):
        return SimpleNamespace(
            client=SimpleNamespace(), tracing=SimpleNamespace(shutdown=lambda: order.append("tracing"))
        )

    monkeypatch.setattr(session_module, "build_engine", lambda _settings, **pool: Engine(**pool))
    monkeypatch.setattr(runtime_module, "build_store", lambda _config: GraphStore())
    monkeypatch.setattr(temporal_module, "open_connection", open_connection)
    # The stub engine has no database: the import recovery's clock read fails at once, so skip its 3.5 s of retries.
    monkeypatch.setattr("api.imports.runner.CLOCK_BACKOFF", ())
    return order


async def test_the_services_are_closed_once_when_the_api_runtime_shuts_down(monkeypatch, valid_env):
    """R-code LOW 8: ``build_runtime`` pushes each close on its exit stack, the object store's own engine included."""

    order = stub_runtime_services(monkeypatch)
    runtime = await runtime_module.build_runtime(load_settings("api", valid_env))
    assert order == []
    await runtime.aclose()
    await runtime.aclose()  # a second close changes nothing

    assert sorted(order) == ["engine", "graph", "store-engine", "tracing"]


async def test_the_object_store_has_its_own_engine_sized_for_its_writers(monkeypatch, valid_env):
    """An upload holds a connection for its whole stream: never one of the request-handling pool."""

    stub_runtime_services(monkeypatch)
    runtime = await runtime_module.build_runtime(load_settings("api", valid_env))
    try:
        store_engine = runtime.store._engine
        assert store_engine.pool == {"pool_size": MAX_WRITERS + 2, "max_overflow": 0}
        assert store_engine is not runtime.session_factory.kw["bind"]
    finally:
        await runtime.aclose()


async def test_an_api_without_graph_models_logs_at_start_that_the_graph_build_is_off(monkeypatch, valid_env, caplog):
    """CTORNDGAIN-2247: Build knowledge answers 503 until a graph model is set; the start says so."""

    stub_runtime_services(monkeypatch)
    with caplog.at_level("INFO"):
        runtime = await runtime_module.build_runtime(load_settings("api", valid_env))
    await runtime.aclose()

    [disabled] = events(caplog, "api.graph_build.disabled")
    assert fields(disabled)["missing"] == ["GRAPH_LLM_MODEL", "GRAPH_SMALL_MODEL", "GRAPH_EMBEDDING_MODEL"]
    assert runtime.graph_builds is None
