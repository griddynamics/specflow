"""Tier 1: R-code fixes in the API and provider (audit field, close paths)."""

from __future__ import annotations

from types import SimpleNamespace

import db.session as session_module
from api import runtime as runtime_module
from api.drive_import.runner import FILES_IN_FLIGHT
from api.imports import box as box_import
from api.imports import dropbox as dropbox_import
from api.imports.runner import MAX_CONCURRENT_IMPORTS
from api.parser_process import ParserProcess
from db.pending_originals import MAX_WRITERS
from logger_harness import events, fields
from settings import load_settings
from specflow_api_support import PDF, bearer

UPLOAD_WRITERS = 4  # the writers no import can take

PDF_HEADERS = {"Content-Type": "application/pdf"}
MUTATIONS = (
    "api.project.created",
    "api.document.uploaded",
    "api.document.parse_queued",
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


def stub_runtime_services(monkeypatch, *, tracing: bool = True) -> list[str]:
    """Engine, graph store and tracing of ``build_runtime`` as stubs; returns the close order."""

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

    def configure(settings):
        order.append("tracing.configure")
        return SimpleNamespace(shutdown=lambda: order.append("tracing"))

    monkeypatch.setattr(session_module, "build_engine", lambda _settings, **pool: Engine(**pool))
    monkeypatch.setattr(runtime_module, "build_store", lambda _config: GraphStore())
    if tracing:
        monkeypatch.setattr(runtime_module.tracing, "configure", configure)
    # The stub engine has no database: the import recovery's clock read fails at once, so skip its 3.5 s of retries.
    monkeypatch.setattr("api.imports.runner.CLOCK_BACKOFF", ())
    return order


async def test_the_runtime_has_the_parser_built_but_not_started(monkeypatch, valid_env):
    """The lifespan starts it (``test_specflow_api_app``); building the runtime starts no process."""

    stub_runtime_services(monkeypatch)
    runtime = await runtime_module.build_runtime(load_settings("api", valid_env))
    try:
        assert isinstance(runtime.parser, ParserProcess)
        assert runtime.parser.pid is None
    finally:
        await runtime.aclose()


async def test_the_services_are_closed_once_when_the_api_runtime_shuts_down(monkeypatch, valid_env):
    """R-code LOW 8: ``build_runtime`` pushes each close on its exit stack, the object store's own engine included."""

    order = stub_runtime_services(monkeypatch)
    runtime = await runtime_module.build_runtime(load_settings("api", valid_env))
    assert order == ["tracing.configure"]
    order.clear()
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


async def test_tracing_is_configured_when_the_api_runtime_is_built(monkeypatch, valid_env):
    """The api's in-process graph build, gap and plan runs are traced when LANGFUSE_* is set; shut down on close."""

    order = stub_runtime_services(monkeypatch)
    lf_env = {
        **valid_env,
        "LANGFUSE_BASE_URL": "http://localhost:3000/",
        "LANGFUSE_PUBLIC_KEY": "pk-lf-test-1111",
        "LANGFUSE_SECRET_KEY": "sk-lf-test-2222",
    }

    runtime = await runtime_module.build_runtime(load_settings("api", lf_env))
    assert order == ["tracing.configure"]
    await runtime.aclose()

    assert order.count("tracing") == 1 and order.count("tracing.configure") == 1


async def test_without_langfuse_the_runtime_traces_nothing_and_closes_cleanly(monkeypatch, valid_env, caplog):
    """No LANGFUSE_* variable: the real configure turns the agents SDK tracing off and installs no exporter."""

    stub_runtime_services(monkeypatch, tracing=False)
    monkeypatch.setenv(runtime_module.tracing.DISABLE_ENV, "")  # restored after the test
    exporters: list[object] = []
    monkeypatch.setattr(runtime_module.tracing.otlp_trace_exporter, "OTLPSpanExporter", exporters.append)

    with caplog.at_level("INFO"):
        runtime = await runtime_module.build_runtime(load_settings("api", valid_env))
        await runtime.aclose()

    [configured] = events(caplog, "tracing.configured")
    assert fields(configured)["enabled"] is False
    assert exporters == []


async def test_the_parser_is_built_with_the_parser_environment_only(monkeypatch, valid_env):
    """The child (Docling on uploaded files) never holds the api's integration secrets."""

    stub_runtime_services(monkeypatch)
    monkeypatch.setenv("GITHUB_TOKEN_KEY", "github-key-2")
    monkeypatch.setenv("DATABASE_AGENT_USER", "agent-of-the-environment")
    runtime = await runtime_module.build_runtime(load_settings("api", valid_env))
    try:
        environment = runtime.parser._env
        assert environment is not None
        assert "GITHUB_TOKEN_KEY" not in environment
        assert "DATABASE_AGENT_USER" not in environment  # only the migrations read it
    finally:
        await runtime.aclose()


async def test_the_parser_is_watched_on_its_health_port(monkeypatch, valid_env):
    stub_runtime_services(monkeypatch)
    runtime = await runtime_module.build_runtime(load_settings("api", {**valid_env, "PARSER_HEALTH_PORT": "18123"}))
    try:
        assert runtime.parser._health_check.url == "http://127.0.0.1:18123/healthz"
    finally:
        await runtime.aclose()


class _Session:
    """A session and transaction that do nothing: ``enqueue_waiting`` is a fake in these tests."""

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *_exc) -> bool:
        return False

    def begin(self) -> _Session:
        return self


async def test_the_start_queues_the_waiting_documents_before_the_parser_runs(monkeypatch, valid_env, caplog):
    """A document whose bytes are stored but whose job was never written (the api stopped in between) is queued."""

    stub_runtime_services(monkeypatch)
    monkeypatch.setattr(session_module, "build_session_factory", lambda _engine: _Session)
    calls: list[str] = []

    async def enqueue_waiting(session) -> int:
        calls.append("enqueue_waiting")
        return 2

    monkeypatch.setattr(runtime_module.parse_jobs, "enqueue_waiting", enqueue_waiting)
    with caplog.at_level("INFO"):
        runtime = await runtime_module.build_runtime(load_settings("api", valid_env))
    try:
        assert calls == ["enqueue_waiting"]
        assert runtime.parser.pid is None  # the lifespan starts the parser later
        [queued] = events(caplog, "api.parse.waiting_queued")
        assert fields(queued)["count"] == 2
    finally:
        await runtime.aclose()


async def test_a_failed_start_queue_is_logged_and_does_not_stop_the_start(monkeypatch, valid_env, caplog):
    stub_runtime_services(monkeypatch)
    monkeypatch.setattr(session_module, "build_session_factory", lambda _engine: _Session)

    async def enqueue_waiting(session) -> int:
        raise ConnectionError("secret-looking-detail-8830")

    monkeypatch.setattr(runtime_module.parse_jobs, "enqueue_waiting", enqueue_waiting)
    with caplog.at_level("INFO"):
        runtime = await runtime_module.build_runtime(load_settings("api", valid_env))
    await runtime.aclose()

    [failed] = events(caplog, "api.parse.waiting_queue_failed")
    assert fields(failed)["error_type"] == "ConnectionError"
    assert "secret-looking-detail-8830" not in caplog.text


def test_the_imports_leave_four_upload_writers_free():
    """Every file the importers can stream at once holds one writer of the store (Box and Dropbox: their download slots
    per import times the imports at once; Drive: its files in flight); uploads keep 4. Change one of these numbers and
    this test fails, instead of uploads waiting behind imports."""

    importers = MAX_CONCURRENT_IMPORTS * max(box_import.DOWNLOAD_SLOTS, dropbox_import.DOWNLOAD_SLOTS) + FILES_IN_FLIGHT
    assert importers + UPLOAD_WRITERS == MAX_WRITERS
    assert UPLOAD_WRITERS == 4
    assert MAX_WRITERS == 16
