"""Tier 1: ``run_preflight`` checks every dependency with fakes and names the one that fails."""

from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace

import pytest

import health
from health import run_preflight
from settings import load_settings

ISSUER = "https://idp.example.test/realms/specflow"
LEAK = "secret-response-text-5d1f"


@pytest.fixture
def settings(valid_env):
    env = {
        **valid_env,
        "GRAPH_STORE": "postgres",  # on the DATABASE_* connection
        "GRAPH_STORE_URI": "",
        "GRAPH_STORE_USER": "",
        "GRAPH_STORE_PASSWORD": "",
        "OIDC_ISSUER": ISSUER,
        "AUTH_JWKS_URL": "",
        "GRAPH_LLM_MODEL": "main-model",
        "GRAPH_SMALL_MODEL": "small-model",
        "GRAPH_EMBEDDING_MODEL": "embedding-model",
        "GRAPH_EMBEDDING_DIM": "4",
    }
    return load_settings("api", env)


@pytest.fixture
def probes(monkeypatch):
    """The database and graph probes pass; the store has ``unmet_requirement``, answering ``state.unmet``."""

    async def ok() -> None:
        return None

    state = SimpleNamespace(unmet=None)

    async def unmet_requirement():
        return state.unmet

    store = SimpleNamespace(close=_noop, check=ok, unmet_requirement=unmet_requirement)

    monkeypatch.setattr("db.session.build_engine", lambda _s: SimpleNamespace(dispose=_noop))
    monkeypatch.setattr(health, "database_probe", lambda _e: ok)
    monkeypatch.setattr(health, "build_store", lambda _c: store)
    return state


async def _noop() -> None:
    return None


class FakeHttp:
    def __init__(self, *, issuer: str = ISSUER, keys: list | None = None) -> None:
        self.issuer, self.keys = issuer, [{"kid": "k1"}] if keys is None else keys
        self.urls: list[str] = []

    async def __call__(self, url: str):
        self.urls.append(url)
        if url.endswith("/.well-known/openid-configuration"):
            return {"issuer": self.issuer, "jwks_uri": f"{ISSUER}/certs"}
        return {"keys": self.keys}


class FakeModels:
    """An OpenAI-shaped client: chat completions, responses and embeddings with the answers a test sets."""

    def __init__(self, *, content: str | None = '{"ok": true}', tool_calls=None, vector=(0.1, 0.2, 0.3, 0.4)) -> None:
        self.content, self.tool_calls, self.vector = content, tool_calls, vector
        self.calls: list[dict] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._chat))
        self.responses = SimpleNamespace(create=self._respond)
        self.embeddings = SimpleNamespace(create=self._embed)

    async def _chat(self, **kwargs):
        self.calls.append(kwargs)
        if "tools" in kwargs:  # as the real endpoint: a model with reasoning takes no function tools here
            raise ValueError("function tools are not supported in chat completions")
        message = SimpleNamespace(content=self.content, tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    async def _respond(self, **kwargs):
        self.calls.append(kwargs)
        calls = [SimpleNamespace(type="function_call")] if self.tool_calls is None else self.tool_calls
        return SimpleNamespace(output=[SimpleNamespace(type="reasoning"), *calls])

    async def _embed(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(data=[SimpleNamespace(embedding=list(self.vector))])

    async def close(self) -> None:
        return None


def fakes(**overrides):
    return {"http": FakeHttp(), "model_client": FakeModels(), **overrides}


async def test_everything_reachable_passes(settings, probes):
    http, models = FakeHttp(), FakeModels()

    report = await run_preflight(settings, http=http, model_client=models)

    assert int(report) == 0
    assert list(report) == ["database", "graph", "identity", "model", "model_tools", "embedding"]
    assert all(result.detail == "ok" for result in report.values())
    assert http.urls == [f"{ISSUER}/.well-known/openid-configuration", f"{ISSUER}/certs"]


async def test_the_model_requests_ask_for_the_strict_schema_a_required_tool_and_the_embedding_size(settings, probes):
    models = FakeModels()

    await run_preflight(settings, **fakes(model_client=models))

    chats = [call for call in models.calls if "messages" in call]
    schema_calls = [call for call in chats if "response_format" in call]
    assert [call["model"] for call in schema_calls] == ["main-model", "small-model"]
    for call in schema_calls:
        format_ = call["response_format"]
        assert format_["type"] == "json_schema" and format_["json_schema"]["strict"] is True
        assert format_["json_schema"]["schema"]["properties"] == {"ok": {"type": "boolean"}}
        assert not {"max_tokens", "max_completion_tokens"} & set(call)  # the gateway sends no output limit
    # the tool call goes the way the gap investigator sends it: the Responses API, a required tool, not stored
    assert not [call for call in chats if "tools" in call]
    (tool_call,) = [call for call in models.calls if "tools" in call]
    assert tool_call["model"] == "main-model" and tool_call["tool_choice"] == "required"
    assert tool_call["store"] is False
    assert tool_call["input"] == [{"role": "user", "content": "Answer with ok set to true."}]
    assert [(tool["type"], tool["name"]) for tool in tool_call["tools"]] == [("function", "report")]
    (embed,) = [call for call in models.calls if "input" in call and "tools" not in call]
    assert embed["model"] == "embedding-model"


async def test_an_issuer_that_names_another_issuer_fails(settings, probes):
    report = await run_preflight(settings, **fakes(http=FakeHttp(issuer="https://other.example.test")))

    assert report["identity"].detail == "issuer_mismatch"
    assert int(report) == 1


async def test_an_issuer_without_keys_fails(settings, probes):
    report = await run_preflight(settings, **fakes(http=FakeHttp(keys=[])))

    assert report["identity"].detail == "no_keys"
    assert int(report) == 1


async def test_with_a_jwks_url_the_keys_are_read_there_and_no_discovery_is_fetched(valid_env, probes):
    env = {**valid_env, "OIDC_ISSUER": "https://public.example.test/realms/x", "AUTH_JWKS_URL": "http://idp:8080/certs"}
    urls: list[str] = []

    async def http(url):
        urls.append(url)
        if "public.example.test" in url:
            raise ConnectionError("the issuer is not reachable from here")
        return {"keys": [{"kid": "k1"}]}

    report = await run_preflight(load_settings("api", env), **fakes(http=http))

    assert urls == ["http://idp:8080/certs"]
    assert (report["identity"].ok, report["identity"].detail) == (True, "ok")


async def test_with_a_jwks_url_without_keys_the_check_fails(valid_env, probes):
    env = {**valid_env, "OIDC_ISSUER": ISSUER, "AUTH_JWKS_URL": "http://idp:8080/certs"}

    async def http(_url):
        return {"keys": []}

    report = await run_preflight(load_settings("api", env), **fakes(http=http))

    assert report["identity"].detail == "no_keys"
    assert int(report) == 1


async def test_with_an_unreadable_jwks_url_the_check_is_unavailable(valid_env, probes):
    env = {**valid_env, "OIDC_ISSUER": ISSUER, "AUTH_JWKS_URL": "http://idp:8080/certs"}

    async def http(_url):
        raise ConnectionError(LEAK)

    report = await run_preflight(load_settings("api", env), **fakes(http=http))

    assert report["identity"].detail == "unavailable"


async def test_an_unreachable_identity_provider_fails(settings, probes):
    async def down(_url):
        raise ConnectionError(LEAK)

    report = await run_preflight(settings, **fakes(http=down))

    assert (report["identity"].ok, report["identity"].detail) == (False, "unavailable")
    assert report["database"].ok


@pytest.mark.parametrize("content", ["not json", '{"ok": "yes"}', '{"ok": true, "extra": 1}', "[true]", None])
async def test_a_model_that_ignores_the_schema_fails(settings, probes, content):
    report = await run_preflight(settings, **fakes(model_client=FakeModels(content=content)))

    assert report["model"].detail == "no_schema_output"
    assert int(report) == 1


async def test_a_model_that_returns_no_tool_call_fails(settings, probes):
    report = await run_preflight(settings, **fakes(model_client=FakeModels(tool_calls=[])))

    assert report["model_tools"].detail == "no_tool_call"
    assert report["model"].ok
    assert int(report) == 1


async def test_a_model_endpoint_that_errors_fails_all_three_model_checks_as_unavailable(settings, probes):
    models = FakeModels()

    async def refuse(**_kwargs):
        raise ConnectionError(LEAK)

    models.chat.completions.create = refuse
    models.responses.create = refuse
    models.embeddings.create = refuse

    report = await run_preflight(settings, **fakes(model_client=models))

    assert [report[name].detail for name in ("model", "model_tools", "embedding")] == ["unavailable"] * 3


async def test_an_embedding_of_another_size_fails(settings, probes):
    report = await run_preflight(settings, **fakes(model_client=FakeModels(vector=(0.1, 0.2))))

    assert report["embedding"].detail == "dimension_mismatch"
    assert int(report) == 1


@pytest.mark.parametrize("code", ["server_too_old", "vector_missing", "vector_too_old"])
async def test_a_store_that_reports_an_unmet_requirement_fails_the_graph_check(settings, probes, code):
    probes.unmet = code

    report = await run_preflight(settings, **fakes())

    assert (report["graph"].ok, report["graph"].detail) == (False, code)
    assert int(report) == 1


async def test_a_store_without_requirements_has_nothing_more_to_check(settings, probes, monkeypatch):
    async def ok() -> None:
        return None

    monkeypatch.setattr(health, "build_store", lambda _c: SimpleNamespace(close=_noop, check=ok))  # none

    report = await run_preflight(settings, **fakes())

    assert report["graph"].ok


async def test_a_slow_main_model_still_lets_the_small_model_be_tried(settings, probes):
    models = FakeModels()
    asked: list[str] = []

    async def chat(**kwargs):
        asked.append(kwargs["model"])
        if kwargs["model"] == "main-model":
            await asyncio.Event().wait()
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok": true}'))])

    models.chat.completions.create = chat

    report = await asyncio.wait_for(run_preflight(settings, limit_seconds=0.2, **fakes(model_client=models)), 5)

    assert asked[:2] == ["main-model", "small-model"]
    assert report["model"].detail == "timeout"


async def test_an_unreachable_graph_store_is_reported_unavailable(settings, probes, monkeypatch):
    async def down() -> None:
        raise ConnectionError(LEAK)

    monkeypatch.setattr(health, "build_store", lambda _c: SimpleNamespace(close=_noop, check=down))

    report = await run_preflight(settings, **fakes())

    assert (report["graph"].ok, report["graph"].detail) == (False, "unavailable")


async def test_an_unreachable_database_is_named(settings, probes, monkeypatch):
    async def down() -> None:
        raise ConnectionError(LEAK)

    monkeypatch.setattr(health, "database_probe", lambda _e: down)

    report = await run_preflight(settings, **fakes())

    assert [name for name, result in report.items() if not result.ok] == ["database"]
    assert report["database"].detail == "unavailable"


async def test_a_check_that_hangs_times_out_within_the_limit_and_the_others_still_run(settings, probes, monkeypatch):
    async def hang() -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(health, "database_probe", lambda _e: hang)

    report = await asyncio.wait_for(run_preflight(settings, limit_seconds=0.05, **fakes()), 5)

    assert report["database"].detail == "timeout"
    assert report["identity"].ok and report["embedding"].ok


async def test_without_the_graph_models_the_model_checks_are_skipped(valid_env, probes, caplog):
    caplog.set_level(logging.INFO)
    no_models = load_settings("api", {**valid_env, "OIDC_ISSUER": ISSUER})
    assert no_models.graph_build is None

    report = await run_preflight(no_models, **fakes())

    assert set(report) == {"database", "graph", "identity"}
    assert int(report) == 0
    assert sum("preflight.model.skipped" in record.getMessage() for record in caplog.records) == 1


async def test_a_pass_and_a_failure_are_logged_once_with_the_failed_names(settings, probes, monkeypatch):
    events: list[dict] = []
    monkeypatch.setattr(health, "log_event", lambda _l, _level, event, **f: events.append({"event": event, **f}))

    await run_preflight(settings, **fakes())
    await run_preflight(settings, **fakes(model_client=FakeModels(vector=(0.1,))))

    final = [event for event in events if event["event"].startswith("preflight.") and "skipped" not in event["event"]]
    assert final == [{"event": "preflight.passed"}, {"event": "preflight.failed", "failed": ["embedding"]}]
    completed = [event for event in events if event["event"] == "health.check.completed"]
    assert [event["check"] for event in completed[:6]] == [
        "database",
        "graph",
        "identity",
        "model",
        "model_tools",
        "embedding",
    ]


async def test_no_response_text_reaches_a_log(settings, probes, caplog, monkeypatch):
    caplog.set_level(logging.DEBUG)
    events: list[dict] = []
    original = health.log_event

    def record(logger, level, event, *args, **fields):
        events.append({"event": event, **fields})
        original(logger, level, event, *args, **fields)

    monkeypatch.setattr(health, "log_event", record)

    async def down(_url):
        raise ConnectionError(f"https://user:{LEAK}@idp.example.test failed: {LEAK}")

    async def refuse(**_kwargs):
        raise RuntimeError(LEAK)

    models = FakeModels()
    models.chat.completions.create = refuse
    models.responses.create = refuse
    models.embeddings.create = refuse

    report = await run_preflight(settings, **fakes(http=down, model_client=models))

    assert int(report) == 1
    assert LEAK not in json.dumps(events) and LEAK not in caplog.text
    assert LEAK not in repr(report)
