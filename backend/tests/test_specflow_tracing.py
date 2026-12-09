"""Tier 1 tests of ``agent_runtime.tracing`` (AC-11.1): the api's tracing of its in-process agent runs.

The OpenTelemetry global provider can be set once per process, so the enabled
branch runs against recorders. ``build_runtime`` configures it (``test_specflow_api_rfix``).
"""

from __future__ import annotations

import ast
import base64
import os
from pathlib import Path

import pytest
from opentelemetry import trace as otel_trace
from opentelemetry.exporter.otlp.proto.http import trace_exporter
from opentelemetry.sdk.trace import export

from agent_runtime import tracing
from settings import load_settings
from specflow_service_support import BACKEND_SRC, service_python_files

PUBLIC, SECRET = "pk-lf-test-1111", "sk-lf-test-2222"


@pytest.fixture
def lf_env(valid_env):
    return {
        **valid_env,
        "LANGFUSE_BASE_URL": "http://localhost:3000/",
        "LANGFUSE_PUBLIC_KEY": PUBLIC,
        "LANGFUSE_SECRET_KEY": SECRET,
    }


@pytest.fixture
def recorder(monkeypatch):
    """Record SDK and OpenTelemetry calls in order; restore the disable flag env."""

    monkeypatch.setenv(tracing.DISABLE_ENV, "")
    monkeypatch.delenv(tracing.DISABLE_ENV)
    events: list[tuple] = []
    monkeypatch.setattr(tracing, "set_trace_processors", lambda p: events.append(("processors", p)))
    monkeypatch.setattr(tracing, "set_tracing_disabled", lambda d: events.append(("disabled", d)))
    return events


def _install_otel_fakes(monkeypatch, events):
    class Provider:
        def add_span_processor(self, processor):
            events.append(("add_span_processor", processor))

        def force_flush(self):
            events.append(("force_flush",))

        def shutdown(self):
            events.append(("shutdown",))

    provider = Provider()

    def tracer_provider(**kwargs):
        events.append(("tracer_provider", kwargs))
        return provider

    class Exporter:
        def __init__(self, **kwargs):
            events.append(("exporter", kwargs))

    monkeypatch.setattr(tracing, "TracerProvider", tracer_provider)
    monkeypatch.setattr(trace_exporter, "OTLPSpanExporter", Exporter)
    monkeypatch.setattr(export, "BatchSpanProcessor", lambda exporter: ("batch", exporter))
    monkeypatch.setattr(otel_trace, "set_tracer_provider", lambda p: events.append(("set_tracer_provider", p)))
    return provider


# ------------------------------------------------------------------ disabled
def test_disabled_sets_the_env_flag_before_clearing_the_processors(valid_env, recorder):
    handle = tracing.configure(load_settings("api", valid_env))

    assert handle.enabled is False
    assert os.environ[tracing.DISABLE_ENV] == "1"
    assert recorder == [("processors", []), ("disabled", True)]


@pytest.mark.parametrize("keys", [{}, {"LANGFUSE_PUBLIC_KEY": PUBLIC}])
def test_one_key_alone_keeps_tracing_off(valid_env, recorder, keys):
    handle = tracing.configure(load_settings("api", {**valid_env, **keys}))

    assert handle.enabled is False


def test_disabled_shutdown_is_a_noop(valid_env, recorder):
    handle = tracing.configure(load_settings("api", valid_env))

    handle.shutdown()
    handle.shutdown()


# ------------------------------------------------------------------- enabled
def test_enabled_installs_a_provider_with_the_langfuse_exporter(lf_env, recorder, monkeypatch):
    provider = _install_otel_fakes(monkeypatch, recorder)

    handle = tracing.configure(load_settings("api", lf_env))

    assert handle.enabled is True
    names = [e[0] for e in recorder]
    assert names == [
        "exporter",
        "disabled",
        "processors",
        "tracer_provider",
        "add_span_processor",
        "set_tracer_provider",
    ]
    exporter = dict(recorder)["exporter"]
    assert exporter["endpoint"] == "http://localhost:3000/api/public/otel/v1/traces"
    expected = base64.b64encode(f"{PUBLIC}:{SECRET}".encode()).decode()
    assert exporter["headers"] == {
        "Authorization": f"Basic {expected}",
        "x-langfuse-ingestion-version": "4",
    }
    assert dict(recorder)["processors"] == []
    assert dict(recorder)["disabled"] is False
    resource = dict(recorder)["tracer_provider"]["resource"]
    assert resource.attributes["service.name"] == "specflow-api"
    assert dict(recorder)["set_tracer_provider"] is provider
    assert tracing.DISABLE_ENV not in os.environ


def test_the_worker_role_builds_no_langfuse_binding_and_traces_nothing(lf_env, recorder):
    settings = load_settings("worker", lf_env)

    assert settings.langfuse is None
    assert tracing.configure(settings).enabled is False


def test_shutdown_flushes_then_shuts_down_once(lf_env, recorder, monkeypatch):
    _install_otel_fakes(monkeypatch, recorder)
    handle = tracing.configure(load_settings("api", lf_env))
    recorder.clear()

    handle.shutdown()
    handle.shutdown()

    assert recorder == [("force_flush",), ("shutdown",)]


def test_a_failing_exporter_shutdown_never_raises(lf_env, recorder, monkeypatch):
    provider = _install_otel_fakes(monkeypatch, recorder)
    monkeypatch.setattr(provider, "force_flush", lambda: (_ for _ in ()).throw(OSError("down")), raising=False)
    handle = tracing.configure(load_settings("api", lf_env))

    handle.shutdown()


# Static scan of the sources (AC-11.1)
def _references(path: Path, name: str) -> list[int]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return [
        node.lineno
        for node in ast.walk(tree)
        if (isinstance(node, ast.Name) and node.id == name)
        or (isinstance(node, ast.Attribute) and node.attr == name)
        or (
            isinstance(node, (ast.Import, ast.ImportFrom))
            and any(alias.name.split(".")[-1] == name for alias in node.names)
        )
    ]


def test_langfuse_get_client_is_never_referenced_in_specflow():
    """It would attach a second span processor and install a plain provider."""

    hits = {
        str(path.relative_to(BACKEND_SRC)): lines
        for path in service_python_files()
        if (lines := _references(path, "get_client"))
    }

    assert hits == {}


def test_no_module_of_the_backend_imports_temporalio():
    assert [p for p in Path("src").rglob("*.py") if "temporalio" in p.read_text()] == []


def test_the_static_scanner_finds_a_reference(tmp_path):
    sample = tmp_path / "x.py"
    sample.write_text("from langfuse import get_client\nclient = langfuse.get_client()\n")

    assert _references(sample, "get_client") == [1, 2]
    sample.write_text('"""get_client is mentioned only in text."""\n')
    assert _references(sample, "get_client") == []
