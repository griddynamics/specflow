"""Answers of structured model calls kept under the hash of their input (``model_input_hash``).

``CachingModel`` wraps a ``ModelPort``: a structured call whose input was answered before returns the stored answer
and makes no model call. Embeddings, warm-ups and everything else pass through uncached (the build already reuses
vectors by the hash of their text, ``graph.build.vectors``).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Any, Protocol, TypeVar

from pydantic import BaseModel

from graph.core.config import CallClass, LLMConfig
from graph.core.errors import GraphError
from graph.core.identity import sha256_hex
from graph.core.llm.port import ModelPort
from graph.core.llm.usage import UsageRecorder, UsageSnapshot
from logger.logger import WARNING, get_logger, log_event

T = TypeVar("T", bound=BaseModel)

logger = get_logger("graph.core.llm.cache")


def model_input_hash(
    *,
    call_class: CallClass,
    model: str,
    prompt: str,
    prompt_version: str | None,
    messages: Sequence[Mapping[str, Any]],
    output_type: type[BaseModel],
) -> str:
    """SHA-256 (hex) of everything that decides a structured answer: call class, model name, prompt name and
    version, the messages as given to the model port and the answer's JSON schema (canonical JSON, so the order of
    dictionary keys does not count)."""

    return sha256_hex(
        {
            "call_class": call_class,
            "model": model,
            "prompt": prompt,
            "prompt_version": prompt_version,
            "messages": [dict(message) for message in messages],
            "schema": output_type.model_json_schema(),
        }
    )


class AnswerStore(Protocol):
    """Stored answers (JSON text) by ``model_input_hash``; a failed ``put`` raises ``GraphError`` or ``OSError``."""

    async def get(self, key: str) -> str | None: ...

    async def put(self, key: str, answer: str) -> None: ...


class MemoryAnswerStore:
    """``AnswerStore`` in process memory."""

    def __init__(self) -> None:
        self.answers: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.answers.get(key)

    async def put(self, key: str, answer: str) -> None:
        self.answers[key] = answer


class CachingModel:
    """A ``ModelPort`` that answers a repeated structured call from ``store`` instead of the wrapped model.

    Only answers are stored, never a failure, and only an answer that its stored text gives back equal (one with a
    non-default ``exclude`` field is not); an answer the store fails to keep is returned uncached. Calls with the same
    input wait for each other, so they make one model call. ``usage`` is the wrapped model's (a stored answer costs no
    tokens); ``cache_hits`` counts the stored answers returned, as ``calls`` per call class and prompt name.
    ``prompt_versions`` maps a prompt name to its version.
    """

    def __init__(
        self, model: ModelPort, store: AnswerStore, *, prompt_versions: Mapping[str, str] | None = None
    ) -> None:
        self._model = model
        self._store = store
        self._prompt_versions = dict(prompt_versions or {})
        self._hits = UsageRecorder()
        self._locks: dict[str, asyncio.Lock] = {}
        self._waiting: dict[str, int] = {}

    @property
    def config(self) -> LLMConfig:
        return self._model.config

    def untrusted(self, label: str, text: str) -> str:
        return self._model.untrusted(label, text)

    def usage(self) -> UsageSnapshot:
        return self._model.usage()

    def cache_hits(self) -> UsageSnapshot:
        return self._hits.snapshot()

    async def aclose(self) -> None:
        await self._model.aclose()

    async def structured(
        self,
        call_class: CallClass,
        model: str | None,
        messages: Sequence[Mapping[str, Any]],
        output_type: type[T],
        *,
        prompt: str,
    ) -> T:
        key = model_input_hash(
            call_class=call_class,
            model=model or self._model.config.model_for(call_class),
            prompt=prompt,
            prompt_version=self._prompt_versions.get(prompt),
            messages=messages,
            output_type=output_type,
        )
        async with self._one_at_a_time(key):
            stored = await self._store.get(key)
            if stored is not None:
                self._hits.call(call_class, prompt, duration_s=0.0, failed=False)
                return output_type.model_validate_json(stored)
            result = await self._model.structured(call_class, model, messages, output_type, prompt=prompt)
            answer = result.model_dump_json(by_alias=True, round_trip=True)
            if output_type.model_validate_json(answer) != result:
                return result
            try:
                await self._store.put(key, answer)
            except (GraphError, OSError) as error:
                log_event(
                    logger,
                    WARNING,
                    "graph.llm.cache_put_failed",
                    call_class=call_class,
                    prompt=prompt,
                    error=type(error).__name__,
                )
            return result

    async def warm_up(
        self,
        call_class: CallClass,
        model: str | None,
        messages: Sequence[Mapping[str, Any]],
        output_type: type[BaseModel],
        *,
        prompt: str,
    ) -> None:
        await self._model.warm_up(call_class, model, messages, output_type, prompt=prompt)

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return await self._model.embed(texts)

    @asynccontextmanager
    async def _one_at_a_time(self, key: str) -> AsyncIterator[None]:
        lock = self._locks.setdefault(key, asyncio.Lock())
        self._waiting[key] = self._waiting.get(key, 0) + 1
        try:
            async with lock:
                yield
        finally:
            self._waiting[key] -= 1
            if not self._waiting[key]:
                del self._waiting[key], self._locks[key]
