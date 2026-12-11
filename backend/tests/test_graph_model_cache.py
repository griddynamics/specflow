"""Offline tests of the model port and the answer cache (``graph.core.llm.port``, ``graph.core.llm.cache``)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, Field

from fake_model import RecordingGateway, ReplayGateway, ScriptedGateway, ScriptedRequest, llm_config
from graph.core import LLMError
from graph.core.llm import CachingModel, Gateway, MemoryAnswerStore, ModelPort, model_input_hash
from logger_harness import events, fields

MESSAGES = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]


class Answer(BaseModel):
    name: str
    count: int


class OtherAnswer(BaseModel):
    name: str


class Aliased(BaseModel):
    spec_id: str = Field(alias="specId")
    count: int


class Excluding(BaseModel):
    name: str
    hidden: str = Field(default="none", exclude=True)


ALIASED = Aliased.model_validate({"specId": "S1", "count": 2})


class Nested(BaseModel):
    items: list[Aliased]
    inner: Answer | None = None


def _key(**overrides: Any) -> str:
    values: dict[str, Any] = {
        "call_class": "small",
        "model": "test-small",
        "prompt": "p",
        "prompt_version": "1",
        "messages": MESSAGES,
        "output_type": Answer,
    }
    return model_input_hash(**{**values, **overrides})


def _cached(gateway: ScriptedGateway, **options: Any) -> tuple[CachingModel, MemoryAnswerStore]:
    store = MemoryAnswerStore()
    return CachingModel(gateway, store, **options), store


async def test_the_gateway_the_fakes_and_the_cache_are_model_ports() -> None:
    scripted = ScriptedGateway()
    gateway = Gateway(llm_config())
    try:
        ports: list[ModelPort] = [
            gateway,
            scripted,
            ReplayGateway({}, roles=(), role_of=lambda _: None, directory=Path()),
            RecordingGateway(scripted, role_of=lambda _: None),
            CachingModel(scripted, MemoryAnswerStore()),
        ]
        assert all(isinstance(port, ModelPort) for port in ports)
    finally:
        await gateway.aclose()


def test_the_key_changes_with_every_deciding_input() -> None:
    base = _key()
    changed = [
        _key(call_class="judge"),
        _key(model="test-main"),
        _key(prompt="q"),
        _key(prompt_version="2"),
        _key(prompt_version=None),
        _key(messages=[*MESSAGES[:1], {"role": "user", "content": "hi!"}]),
        _key(messages=MESSAGES[1:]),
        _key(output_type=OtherAnswer),
    ]
    assert base not in changed
    assert len(set(changed)) == len(changed)


def test_the_key_ignores_dictionary_order() -> None:
    reordered = [{"content": message["content"], "role": message["role"]} for message in MESSAGES]
    assert _key(messages=reordered) == _key()


async def test_a_repeated_call_returns_the_stored_answer_without_a_model_call() -> None:
    gateway = ScriptedGateway().answer("p", None, {"name": "x", "count": 1})
    cached, store = _cached(gateway, prompt_versions={"p": "1"})

    first = await cached.structured("small", None, MESSAGES, Answer, prompt="p")
    second = await cached.structured("small", None, MESSAGES, Answer, prompt="p")

    assert second == first == Answer(name="x", count=1)
    assert len(gateway.calls) == 1
    assert list(store.answers) == [_key()]


async def test_another_input_is_a_miss() -> None:
    gateway = ScriptedGateway().answer("p", None, {"name": "x", "count": 1})
    cached, _ = _cached(gateway)

    await cached.structured("small", None, MESSAGES, Answer, prompt="p")
    await cached.structured("small", "other-model", MESSAGES, Answer, prompt="p")

    assert [call.model for call in gateway.calls] == ["test-small", "other-model"]


async def test_simultaneous_calls_with_the_same_input_make_one_model_call() -> None:
    release = asyncio.Event()

    async def slow(_: ScriptedRequest) -> dict[str, Any]:
        await release.wait()
        return {"name": "x", "count": 1}

    gateway = ScriptedGateway().handle("p", slow)
    cached, _ = _cached(gateway)
    calls = [asyncio.create_task(cached.structured("small", None, MESSAGES, Answer, prompt="p")) for _ in range(3)]
    await asyncio.sleep(0)
    release.set()

    assert await asyncio.gather(*calls) == [Answer(name="x", count=1)] * 3
    assert len(gateway.calls) == 1
    assert gateway.max_in_flight == 1


async def test_usage_counts_only_model_calls_and_hits_apart() -> None:
    gateway = ScriptedGateway().answer("p", None, {"name": "x", "count": 1})
    cached, _ = _cached(gateway)

    await cached.structured("small", None, MESSAGES, Answer, prompt="p")
    after_miss = cached.usage().total()
    await cached.structured("small", None, MESSAGES, Answer, prompt="p")
    await cached.structured("small", None, MESSAGES, Answer, prompt="p")

    assert cached.usage().total() == after_miss == gateway.usage().total()
    assert after_miss.calls == 1
    assert after_miss.input_tokens > 0
    hits = cached.cache_hits().total(call_class="small", prompt="p")
    assert (hits.calls, hits.input_tokens, hits.output_tokens) == (2, 0, 0)


async def test_a_failed_call_is_not_stored() -> None:
    answers: list[Any] = [LLMError("exhausted"), {"name": "x", "count": 1}]
    gateway = ScriptedGateway().handle("p", lambda _: answers.pop(0))
    cached, store = _cached(gateway)

    with pytest.raises(LLMError):
        await cached.structured("small", None, MESSAGES, Answer, prompt="p")
    assert store.answers == {}
    assert await cached.structured("small", None, MESSAGES, Answer, prompt="p") == Answer(name="x", count=1)
    assert len(gateway.calls) == 2
    assert cached.cache_hits().entries == ()


async def test_everything_else_passes_through() -> None:
    gateway = ScriptedGateway()
    cached, store = _cached(gateway)

    assert await cached.embed(["a", "a"]) == [gateway.vector("a")] * 2
    await cached.warm_up("small", None, MESSAGES, Answer, prompt="p")
    assert cached.untrusted("label", "text") == gateway.untrusted("label", "text")
    assert cached.config is gateway.config
    await cached.aclose()

    assert [call.call_class for call in gateway.calls] == ["embedding"]
    assert len(gateway.warm_ups) == 1
    assert gateway.closed
    assert store.answers == {}


@pytest.mark.parametrize(
    ("output_type", "answer"),
    [
        (Aliased, ALIASED),
        (Nested, Nested(items=[ALIASED], inner=Answer(name="x", count=1))),
    ],
)
async def test_a_hit_equals_the_model_answer_field_by_field(output_type: type[BaseModel], answer: BaseModel) -> None:
    gateway = ScriptedGateway().handle("p", lambda _: answer)
    cached, store = _cached(gateway)

    first = await cached.structured("small", None, MESSAGES, output_type, prompt="p")
    hit = await cached.structured("small", None, MESSAGES, output_type, prompt="p")

    assert len(gateway.calls) == 1
    assert len(store.answers) == 1
    assert {name: getattr(hit, name) for name in output_type.model_fields} == {
        name: getattr(first, name) for name in output_type.model_fields
    }


async def test_an_answer_with_an_excluded_field_is_not_cached() -> None:
    gateway = ScriptedGateway().handle("p", lambda _: Excluding(name="x", hidden="kept"))
    cached, store = _cached(gateway)

    first = await cached.structured("small", None, MESSAGES, Excluding, prompt="p")
    second = await cached.structured("small", None, MESSAGES, Excluding, prompt="p")

    assert (first.name, first.hidden) == (second.name, second.hidden) == ("x", "kept")
    assert len(gateway.calls) == 2
    assert store.answers == {}
    assert cached.cache_hits().entries == ()


class FailingStore(MemoryAnswerStore):
    async def put(self, _key: str, _answer: str) -> None:
        raise OSError("store down")


async def test_an_answer_the_store_cannot_keep_is_returned_and_logged(caplog: pytest.LogCaptureFixture) -> None:
    gateway = ScriptedGateway().answer("p", None, {"name": "secret text", "count": 1})
    cached = CachingModel(gateway, FailingStore())

    assert await cached.structured("small", None, MESSAGES, Answer, prompt="p") == Answer(name="secret text", count=1)

    [record] = events(caplog, "graph.llm.cache_put_failed")
    logged = fields(record)
    assert (logged["call_class"], logged["prompt"], logged["error"]) == ("small", "p", "OSError")
    assert "secret text" not in str(logged)
