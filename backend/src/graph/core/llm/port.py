"""The model port: what the stages call on the LLM gateway, so a fake or a wrapper can stand in for it."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Protocol, TypeVar, runtime_checkable

from pydantic import BaseModel

from graph.core.config import CallClass, LLMConfig
from graph.core.llm.usage import UsageSnapshot

T = TypeVar("T", bound=BaseModel)


@runtime_checkable
class ModelPort(Protocol):
    """Structured calls, prompt-cache warm-ups and embeddings of one model endpoint, with their usage.

    ``Gateway`` is the product implementation; ``untrusted`` and ``config`` are here because callers use them on the
    gateway they are given."""

    @property
    def config(self) -> LLMConfig: ...

    def untrusted(self, label: str, text: str) -> str: ...

    def usage(self) -> UsageSnapshot: ...

    async def aclose(self) -> None: ...

    async def structured(
        self,
        call_class: CallClass,
        model: str | None,
        messages: Sequence[Mapping[str, Any]],
        output_type: type[T],
        *,
        prompt: str,
    ) -> T: ...

    async def warm_up(
        self,
        call_class: CallClass,
        model: str | None,
        messages: Sequence[Mapping[str, Any]],
        output_type: type[BaseModel],
        *,
        prompt: str,
    ) -> None: ...

    async def embed(self, texts: Sequence[str]) -> list[list[float]]: ...
