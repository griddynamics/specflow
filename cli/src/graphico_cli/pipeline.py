"""`graphico build` and `graphico plan`: start, then follow the run to its end."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any, Final

from graphico_cli.api import Api

RUNNING: Final = "running"
POLL_SECONDS: Final = 3.0


def pause(seconds: float) -> None:
    threading.Event().wait(seconds)


def describe_build(status: dict[str, Any]) -> str:
    state = str(status.get("status", "idle"))
    if state == RUNNING:
        return "building graph"
    changes = status.get("spec_changes") or {}
    detail = ", ".join(f"{count} {kind}" for kind, count in sorted(changes.items())) if changes else ""
    code = f" ({status['error_code']})" if status.get("error_code") else ""
    return f"graph {state}{code}" + (f": {detail}" if detail else "")


def describe_plan(status: dict[str, Any]) -> str:
    state = str(status.get("status", "idle"))
    if state == RUNNING:
        step = status.get("step") or "starting"
        return f"planning: {step} ({status.get('steps_done', 0)}/{status.get('steps_total', 0)})"
    code = f" ({status['error_code']})" if status.get("error_code") else ""
    return f"plan {state}{code}" + (", plan ready" if status.get("has_plan") else "")


def follow(
    poll: Callable[[], dict[str, Any]],
    describe: Callable[[dict[str, Any]], str],
    emit: Callable[[str], None],
    *,
    wait_seconds: Callable[[float], None] = pause,
    interval: float = POLL_SECONDS,
    tick: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Poll until the run is no longer ``running``; ``emit`` each change of the description; ``tick`` after
    every poll (the build prints the api's activity lines there)."""

    last = ""
    while True:
        status = poll()
        line = describe(status)
        if line != last:
            emit(line)
            last = line
        if tick is not None:
            tick()
        if status.get("status") != RUNNING:
            return status
        wait_seconds(interval)


def build(
    api: Api,
    project_id: str,
    emit: Callable[[str], None],
    *,
    wait: bool,
    tick: Callable[[], None] | None = None,
) -> dict[str, Any]:
    status = api.start_build(project_id)
    emit(describe_build(status))
    return follow(lambda: api.build_status(project_id), describe_build, emit, tick=tick) if wait else status


def plan(api: Api, project_id: str, emit: Callable[[str], None], *, wait: bool) -> dict[str, Any]:
    status = api.start_plan(project_id)
    emit(describe_plan(status))
    return follow(lambda: api.plan_status(project_id), describe_plan, emit) if wait else status
