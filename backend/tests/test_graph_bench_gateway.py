"""The benchmark's two gateway wrappers answer every coroutine call the real gateway has."""

from __future__ import annotations

import inspect

import graph_bench
from graph.core.llm.gateway import Gateway


def _coroutine_names(cls: type) -> set[str]:
    return {name for name, _ in inspect.getmembers(cls, inspect.iscoroutinefunction) if not name.startswith("_")}


def test_both_gateway_wrappers_have_every_call_of_the_real_gateway() -> None:
    real = _coroutine_names(Gateway)
    assert "warm_up" in real
    for wrapper in (graph_bench.RecordingGateway, graph_bench.ReplayGateway):
        missing = real - _coroutine_names(wrapper)
        assert missing == set(), f"{wrapper.__name__} lacks {sorted(missing)}"
