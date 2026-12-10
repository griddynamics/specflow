"""Tier 1: the parser child process of the api (``api.parser_process``).

The child is a tiny Python command, never the real parser. Every test closes its ``ParserProcess`` in a ``finally``,
so no child outlives a test; the restart delay is a fake sleep unless a test says otherwise. No test waits for a
duration: ``until`` re-checks its condition whenever the parser logs or the fake sleep is called.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from api import parser_process
from api.parser_process import HealthCheck, ParserProcess
from api.runtime import parser_environment
from settings import worker_variables
from worker import health_server

SLEEPER = (sys.executable, "-c", "import time; time.sleep(60)")
EXITS_3 = (sys.executable, "-c", "raise SystemExit(3)")
UNTIL_SECONDS = 10.0
LOGGER = "api.parser_process"


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class Wake:
    """Set whenever something a test waits for may have changed."""

    def __init__(self) -> None:
        self.changed = asyncio.Event()

    def __call__(self) -> None:
        self.changed.set()


@pytest.fixture
def wake(monkeypatch) -> Wake:
    """Every ``log_event`` of the module (still recorded by caplog) wakes ``until``."""

    wake = Wake()
    real = parser_process.log_event

    def log_and_wake(*args, **fields) -> None:
        real(*args, **fields)
        wake()

    monkeypatch.setattr(parser_process, "log_event", log_and_wake)
    return wake


class FakeSleep:
    """Records each delay; returns at once for the first ``returns`` calls, then blocks until cancelled."""

    def __init__(self, wake: Wake, returns: int = 1_000) -> None:
        self.delays: list[float] = []
        self.returns = returns
        self.wake = wake

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)
        self.wake()
        if len(self.delays) > self.returns:
            await asyncio.Event().wait()  # blocks: no further restart
        await asyncio.sleep(0)


async def until(wake: Wake, predicate) -> None:
    async with asyncio.timeout(UNTIL_SECONDS):
        while not predicate():
            wake.changed.clear()
            await wake.changed.wait()


@asynccontextmanager
async def running(parser: ParserProcess) -> AsyncIterator[ParserProcess]:
    try:
        await parser.start()
        yield parser
    finally:
        await parser.aclose()


def events(caplog, name: str) -> list:
    return [r for r in caplog.records if r.name == LOGGER and r.getMessage() == name]


async def test_the_parser_is_started_and_reports_its_pid(caplog):
    caplog.set_level("INFO", logger=LOGGER)
    parser = ParserProcess(argv=SLEEPER)
    async with running(parser):
        pid = parser.pid
        assert pid is not None and alive(pid)
        [started] = events(caplog, "api.parser.started")
        assert started.pid == pid


async def test_a_second_start_starts_no_second_parser():
    parser = ParserProcess(argv=SLEEPER)
    async with running(parser):
        first = parser.pid
        await parser.start()
        assert parser.pid == first


async def test_a_dead_parser_is_started_again(caplog, wake):
    caplog.set_level("INFO", logger=LOGGER)
    sleep = FakeSleep(wake, returns=1)
    parser = ParserProcess(argv=EXITS_3, sleep=sleep)
    async with running(parser):
        await until(wake, lambda: len(events(caplog, "api.parser.exited")) >= 2)

    started = [r.pid for r in events(caplog, "api.parser.started")]
    assert len(started) == 2 and started[0] != started[1]
    exited = events(caplog, "api.parser.exited")
    assert [r.return_code for r in exited[:2]] == [3, 3]
    assert exited[0].pid == started[0] and exited[0].ran_s >= 0
    assert [r.delay_s for r in events(caplog, "api.parser.restarting")][:1] == [2.0]


async def test_the_restart_delay_doubles_and_is_capped(wake):
    sleep = FakeSleep(wake, returns=6)
    parser = ParserProcess(argv=EXITS_3, sleep=sleep)
    async with running(parser):
        await until(wake, lambda: len(sleep.delays) >= 7)

    assert sleep.delays == [2, 4, 8, 16, 32, 60, 60]


async def test_the_delay_resets_after_a_long_run(monkeypatch, wake):
    """The clock is read when a child starts and when it exits; while ``step`` is 100 a run lasts 100 s."""

    clock = {"now": 0.0, "step": 0.0}

    def tick() -> float:
        clock["now"] += clock["step"]
        return clock["now"]

    monkeypatch.setattr(parser_process, "_clock", tick)
    delays: list[float] = []

    async def sleep(delay: float) -> None:
        delays.append(delay)
        wake()
        clock["step"] = 100.0 if len(delays) == 2 else 0.0  # the third child runs 100 s
        if len(delays) > 3:
            await asyncio.Event().wait()
        await asyncio.sleep(0)

    parser = ParserProcess(argv=EXITS_3, sleep=sleep)
    async with running(parser):
        await until(wake, lambda: len(delays) >= 4)

    assert delays == [2, 4, 2, 4]


async def test_close_terminates_the_child_and_starts_no_other(caplog):
    caplog.set_level("INFO", logger=LOGGER)
    parser = ParserProcess(argv=SLEEPER)
    await parser.start()
    pid = parser.pid
    assert pid is not None

    await parser.aclose()  # returns once the child is reaped and the watcher has ended: nothing can start any more

    assert not alive(pid)
    assert parser.pid is None
    names = [r.getMessage() for r in caplog.records if r.name == LOGGER]
    assert names.count("api.parser.started") == 1
    assert names[-1] == "api.parser.stopped"
    [exited] = events(caplog, "api.parser.exited")
    assert exited.return_code == -signal.SIGTERM


async def test_a_child_that_ignores_sigterm_is_killed_after_the_timeout(caplog):
    caplog.set_level("INFO", logger=LOGGER)
    ready = asyncio.Event()

    async def connected(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        ready.set()
        writer.close()

    server = await asyncio.start_server(connected, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    stubborn = (
        sys.executable,
        "-c",
        (
            "import signal, socket, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "socket.create_connection(('127.0.0.1', int(sys.argv[1]))).close(); time.sleep(60)"
        ),
        str(port),
    )
    parser = ParserProcess(argv=stubborn, stop_timeout=0.2)
    await parser.start()
    pid = parser.pid
    assert pid is not None
    try:
        async with asyncio.timeout(UNTIL_SECONDS):
            await ready.wait()  # SIGTERM is ignored from now on
    finally:
        await asyncio.wait_for(parser.aclose(), UNTIL_SECONDS)
        server.close()

    assert not alive(pid)
    [exited] = events(caplog, "api.parser.exited")
    assert exited.return_code == -signal.SIGKILL


async def test_close_before_start_and_twice_does_not_raise():
    parser = ParserProcess(argv=SLEEPER)
    await parser.aclose()
    await parser.aclose()
    await parser.start()  # closed for good: nothing is started

    assert parser.pid is None


async def test_a_child_that_cannot_be_started_is_logged_and_tried_again(caplog, wake):
    caplog.set_level("INFO", logger=LOGGER)
    sleep = FakeSleep(wake, returns=1)
    parser = ParserProcess(argv=("/nonexistent/specflow-parser",), sleep=sleep)
    async with running(parser):  # start() does not raise: the api keeps serving
        await until(wake, lambda: len(sleep.delays) >= 2)
        assert parser.pid is None

    failed = events(caplog, "api.parser.start_failed")
    assert len(failed) >= 2 and failed[0].error_type == "FileNotFoundError"


async def test_the_child_gets_only_what_it_is_given(tmp_path: Path, caplog, wake, monkeypatch):
    monkeypatch.setenv("X_PARENT_ONLY", "parent")
    out = tmp_path / "environment.json"
    writer = (
        sys.executable,
        "-c",
        "import json, os, pathlib, sys; pathlib.Path(sys.argv[1]).write_text(json.dumps(dict(os.environ)))",
        str(out),
    )
    caplog.set_level("INFO", logger=LOGGER)
    given = {"X_TEST": "1", "PATH": os.environ.get("PATH", "")}
    parser = ParserProcess(argv=writer, env=given, sleep=FakeSleep(wake, returns=0))
    async with running(parser):
        await until(wake, lambda: events(caplog, "api.parser.exited"))  # it exits once it wrote the file

    [exited] = events(caplog, "api.parser.exited")
    assert exited.return_code == 0
    seen = json.loads(out.read_text())
    assert seen["X_TEST"] == "1"
    assert "X_PARENT_ONLY" not in seen  # nothing of the api's own environment


def test_the_timings_are_the_documented_ones():
    timings = (parser_process.RESTART_DELAY, parser_process.RESTART_DELAY_MAX, parser_process.STOP_TIMEOUT)
    assert timings == (2.0, 60.0, 20.0)
    assert parser_process.STEADY_RUN == 60.0


def test_the_default_command_is_specflow_worker(valid_env):
    """The default argv runs the ``specflow`` console script's entry point with the ``worker`` role."""

    assert ParserProcess()._argv == parser_process.WORKER_ARGV
    env = {"PATH": os.environ.get("PATH", ""), **valid_env, "LOGS_LEVEL": "ERROR"}
    done = subprocess.run([*parser_process.WORKER_ARGV, "--check-config"], env=env, timeout=60, check=False)
    assert done.returncode == 0
    refused = subprocess.run(
        [*parser_process.WORKER_ARGV, "--check-config"], env={**env, "DATABASE_PASSWORD": ""}, timeout=60, check=False
    )
    assert refused.returncode == 2


# ------------------------------------------------------------------------------------------- the parser's environment
INTEGRATION_SECRETS = {
    "GITHUB_TOKEN_KEY": "github-key-1",
    "GITHUB_APP_CLIENT_SECRET": "github-secret-1",
    "SLACK_BOT_TOKEN": "xoxb-secret-1",
    "SLACK_APP_TOKEN": "xapp-secret-1",
    "LINEAR_TOKEN_KEY": "linear-key-1",
    "BOX_OAUTH_CLIENT_ID": "box-client-1",
    "BOX_OAUTH_CLIENT_SECRET": "box-secret-1",
    "ATLASSIAN_TOKEN_KEY": "atlassian-key-1",
    "LANGFUSE_SECRET_KEY": "langfuse-secret-1",
}


def api_environment(valid_env: dict[str, str]) -> dict[str, str]:
    """A complete api environment: the valid settings, every integration secret and the process variables."""

    return {**os.environ, **valid_env, **INTEGRATION_SECRETS, "LOGS_LEVEL": "ERROR"}


def test_the_parser_environment_holds_no_integration_secret(valid_env):
    environment = parser_environment(api_environment(valid_env))

    assert not set(INTEGRATION_SECRETS) & set(environment)
    # The api's own secrets the parser does not read stay out too.
    assert not {"LLM_GATEWAY_API_KEY", "GRAPH_STORE_PASSWORD", "OIDC_ISSUER"} & set(environment)


def test_the_parser_environment_keeps_what_the_worker_role_reads():
    names = worker_variables()
    assert {"APP_ENV", "WORKER_HEALTH_PORT", "DATABASE_PASSWORD", "PGSSLMODE"} <= set(names)
    assert "DATABASE_AGENT_USER" not in names  # only the migrations read it
    source = {name: f"value-{n}" for n, name in enumerate(names)}
    runtime = {"PATH": "/usr/bin", "LC_ALL": "C.UTF-8", "HF_HUB_OFFLINE": "1", "OMP_NUM_THREADS": "4"}

    environment = parser_environment({**source, **runtime, "UNRELATED": "y"})

    assert environment == {**source, **runtime}
    assert "WORKER_HEALTH_PORT" not in parser_environment({"PATH": "/usr/bin"})  # an unset name is absent


def test_the_worker_configuration_is_valid_under_the_parser_environment(valid_env):
    environment = parser_environment(api_environment(valid_env))

    done = subprocess.run([*parser_process.WORKER_ARGV, "--check-config"], env=environment, timeout=60, check=False)

    assert done.returncode == 0


# ------------------------------------------------------------------------------------------------ the health watch
HEALTH_URL = "http://127.0.0.1:1/healthz"


class FakeFetch:
    """Answers from ``answers`` in turn (the last one repeats); records each call and wakes ``until``."""

    def __init__(self, wake: Wake, answers: list[bool]) -> None:
        self.wake = wake
        self.answers = answers
        self.calls: list[tuple[str, float]] = []

    async def __call__(self, url: str, limit_seconds: float) -> bool:
        self.calls.append((url, limit_seconds))
        answer = self.answers[min(len(self.calls), len(self.answers)) - 1]
        self.wake()
        return answer


def watched(fetch: FakeFetch, wake: Wake) -> ParserProcess:
    health = HealthCheck(HEALTH_URL, interval=0.001, timeout=0.5, fetch=fetch)
    return ParserProcess(argv=SLEEPER, sleep=FakeSleep(wake, returns=1), health=health)


async def idle(rounds: int = 20) -> None:
    """Let every ready task run a few times (no duration: ``sleep(0)`` only yields)."""

    for _ in range(rounds):
        await asyncio.sleep(0)


async def test_an_unresponsive_parser_is_killed_and_started_again(caplog, wake):
    caplog.set_level("INFO", logger=LOGGER)
    fetch = FakeFetch(wake, [True, False])  # answered once, then never again
    parser = watched(fetch, wake)
    async with running(parser):
        first = parser.pid
        await until(wake, lambda: len(events(caplog, "api.parser.started")) >= 2)
        second = parser.pid

    assert first is not None and second is not None and first != second
    assert not alive(first)
    [unresponsive] = events(caplog, "api.parser.unresponsive")
    assert (unresponsive.pid, unresponsive.failures) == (first, 3)
    assert events(caplog, "api.parser.exited")[0].return_code == -signal.SIGKILL
    assert fetch.calls[0] == (HEALTH_URL, 0.5)


async def test_a_parser_that_never_answered_is_left_alone(caplog, wake):
    caplog.set_level("INFO", logger=LOGGER)
    fetch = FakeFetch(wake, [False])  # the port is someone else's, or nothing listens
    parser = watched(fetch, wake)
    async with running(parser):
        pid = parser.pid
        await until(wake, lambda: len(fetch.calls) >= 12)
        assert pid is not None and alive(pid) and parser.pid == pid

    [unknown] = events(caplog, "api.parser.health_unknown")  # one line per child, then silence
    assert (unknown.pid, unknown.failures) == (pid, 3)
    assert not events(caplog, "api.parser.unresponsive")
    assert len(events(caplog, "api.parser.started")) == 1


async def test_one_failed_check_between_good_ones_does_nothing(caplog, wake):
    caplog.set_level("INFO", logger=LOGGER)
    fetch = FakeFetch(wake, [True, False, True, False, False, True] * 4 + [True])
    parser = watched(fetch, wake)
    async with running(parser):
        pid = parser.pid
        await until(wake, lambda: len(fetch.calls) >= 25)
        assert pid is not None and alive(pid) and parser.pid == pid

    assert not events(caplog, "api.parser.unresponsive")
    assert not events(caplog, "api.parser.health_unknown")


async def test_close_stops_the_health_watch_too(wake):
    fetch = FakeFetch(wake, [True])
    parser = watched(fetch, wake)
    await parser.start()
    await until(wake, lambda: len(fetch.calls) >= 2)

    await parser.aclose()

    assert not [task for task in asyncio.all_tasks() if task.get_name().startswith("api-parser")]
    calls = len(fetch.calls)
    await idle()
    assert len(fetch.calls) == calls  # no poll after the close


async def test_without_a_health_check_nothing_is_polled():
    parser = ParserProcess(argv=SLEEPER)
    async with running(parser):
        await idle()
        assert not [task for task in asyncio.all_tasks() if task.get_name() == "api-parser-health"]


async def test_the_default_fetch_reads_the_worker_health_port():
    health = health_server.start(0, host="127.0.0.1")
    assert health is not None
    try:
        url = f"http://127.0.0.1:{health.port}{health_server.PATH}"
        assert await parser_process.fetch_health(url, 2.0) is True
        assert await parser_process.fetch_health(f"http://127.0.0.1:{health.port}/missing", 2.0) is False
    finally:
        health.close()
    assert await parser_process.fetch_health(url, 2.0) is False  # nothing listens any more


def test_the_health_watch_defaults_are_the_old_liveness_probe():
    check = HealthCheck(HEALTH_URL)
    assert (check.interval, check.timeout, check.failures, check.fetch) == (30.0, 5.0, 3, parser_process.fetch_health)
    assert ParserProcess()._health_check is None
