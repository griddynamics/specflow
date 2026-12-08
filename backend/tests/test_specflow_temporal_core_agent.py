"""
Tier 1 tests of the refusing model provider, the plugin and the client wiring order (AC-11.1).
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from temporalio.exceptions import ApplicationError

from agent_runtime import plugin as plugin_module
from agent_runtime.provider import UnconfiguredModelProvider
from agent_runtime.tracing import TracingHandle
from settings import load_settings
from temporal import client as client_module


# -------------------------------------------------------------------- provider
def test_unconfigured_provider_refuses_without_calling_out():
    with pytest.raises(ApplicationError) as error:
        UnconfiguredModelProvider().get_model("any")

    assert error.value.type == "ConfigurationError"
    assert error.value.non_retryable is True


# ---------------------------------------------------------------------- plugin
def test_model_params_match_the_spec():
    params = plugin_module.model_params()

    assert params.start_to_close_timeout == timedelta(seconds=120)
    assert params.schedule_to_close_timeout == timedelta(minutes=5)
    assert params.heartbeat_timeout == timedelta(seconds=30)
    assert params.retry_policy.maximum_attempts == 3
    assert params.retry_policy.non_retryable_error_types == ["ConfigurationError"]
    assert plugin_module.model_params() is not params


@pytest.mark.parametrize("role", ["api", "migrate"])
def test_build_plugin_works_without_llm_gateway_settings(valid_env, role):
    settings = load_settings(role, valid_env)

    assert plugin_module.build_plugin(settings).name() == "OpenAIAgentsPlugin"


@pytest.mark.parametrize("role", ["api", "migrate", "worker"])
def test_build_plugin_gives_every_role_the_refusing_provider(valid_env, monkeypatch, role):
    seen = {}
    monkeypatch.setattr(plugin_module, "OpenAIAgentsPlugin", lambda **kwargs: seen.update(kwargs) or "plugin")

    assert plugin_module.build_plugin(load_settings(role, valid_env)) == "plugin"

    assert isinstance(seen["model_provider"], UnconfiguredModelProvider)
    assert seen["use_otel_instrumentation"] is False
    assert seen["model_params"].start_to_close_timeout == timedelta(seconds=120)


# ---------------------------------------------------- wiring order (AC-11.1)
def _wire(monkeypatch, events: list, settings_env):
    handle = TracingHandle(enabled=False)
    sentinel = object()

    def configure(settings):
        events.append("tracing.configure")
        return handle

    def build_plugin(settings):
        events.append("build_plugin")
        return sentinel

    async def connect(address, **kwargs):
        events.append("Client.connect")
        connect.kwargs = {"address": address, **kwargs}
        return "client"

    monkeypatch.setattr(client_module.tracing, "configure", configure)
    monkeypatch.setattr(client_module, "build_plugin", build_plugin)
    monkeypatch.setattr(client_module.Client, "connect", connect)
    return handle, sentinel, connect


async def test_connect_configures_tracing_then_builds_the_plugin_then_connects(valid_env, monkeypatch):
    events: list[str] = []
    handle, sentinel, connect = _wire(monkeypatch, events, valid_env)

    connection = await client_module.open_connection(load_settings("worker", valid_env))

    assert events == ["tracing.configure", "build_plugin", "Client.connect"]
    assert connect.kwargs["plugins"] == [sentinel]
    assert connect.kwargs["address"] == "localhost:7233"
    assert connect.kwargs["namespace"] == "specflow-local"
    assert connect.kwargs["api_key"] is None
    assert connect.kwargs["tls"] is False
    assert connection.client == "client"
    assert connection.tracing is handle


async def test_connect_returns_the_client(valid_env, monkeypatch):
    _wire(monkeypatch, [], valid_env)

    assert await client_module.connect(load_settings("api", valid_env)) == "client"


async def test_an_api_key_turns_tls_on(valid_env, monkeypatch):
    events: list[str] = []
    _, _, connect = _wire(monkeypatch, events, valid_env)

    await client_module.open_connection(load_settings("worker", {**valid_env, "TEMPORAL_API_KEY": "temporal-key-1a2b"}))

    assert connect.kwargs["api_key"] == "temporal-key-1a2b"
    assert connect.kwargs["tls"] is True


async def test_client_certificates_are_read_from_a_path_or_given_inline(valid_env, monkeypatch, tmp_path):
    cert = tmp_path / "client.pem"
    cert.write_text("CERT-PEM")
    events: list[str] = []
    _, _, connect = _wire(monkeypatch, events, valid_env)

    await client_module.open_connection(
        load_settings(
            "worker",
            {**valid_env, "TEMPORAL_TLS_CERT": str(cert), "TEMPORAL_TLS_KEY": "KEY-PEM"},
        )
    )

    tls = connect.kwargs["tls"]
    assert tls.client_cert == b"CERT-PEM"
    assert tls.client_private_key == b"KEY-PEM"


async def test_connect_needs_temporal_settings(valid_env):
    with pytest.raises(ValueError, match="has no Temporal settings"):
        await client_module.open_connection(load_settings("migrate", valid_env))
