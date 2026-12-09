"""Tier 1: the parser's loop (``worker.run``): claim until stopped, SIGTERM waits for the running job, liveness.

The parse worker is a fake (``worker.run.build_worker`` is replaced); a real SIGTERM is delivered to the loop.
"""

from __future__ import annotations

import asyncio
import http.client
import os
import signal
import socket
import tempfile
import types
from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest

import logger.logger as central
from db.parse_jobs import ParseJob
from file_parsers.convert import PARSE_TEMP_PREFIX
from settings import load_settings
from worker import health_server
from worker import run as worker_run

UNTIL_SECONDS = 5.0
LOCAL = "127.0.0.1"
_UNHANDLED = (signal.SIG_DFL, signal.SIG_IGN, None)
REAL_HEALTH_START = health_server.start


class _Events(list[str]):
    """A list of event names that wakes ``_until`` on every append."""

    def __init__(self) -> None:
        super().__init__()
        self.changed = asyncio.Event()

    def append(self, item: str) -> None:
        super().append(item)
        self.changed.set()


async def _until(events: _Events, predicate) -> None:
    async with asyncio.timeout(UNTIL_SECONDS):
        while not predicate():
            events.changed.clear()
            await events.changed.wait()


def _job(number: int) -> ParseJob:
    return ParseJob(document_id=UUID(int=number), project_id=UUID(int=0), attempt=1)


class FakeWorker:
    """Hands out ``jobs`` one per claim; ``run_one`` waits for ``finish`` when ``hold`` is set."""

    def __init__(self, events: _Events, jobs: list[ParseJob]) -> None:
        self.events = events
        self.jobs = list(jobs)
        self.hold = False
        self.finish = asyncio.Event()
        self.claim_fails = 0
        self.closed = False
        self.sweep_fails = 0
        self.sweeps: list[float] = []  # the fake clock at each sweep
        self.fresh: list[float] = []  # the fake clock at each keep_fresh
        self.fresh_fails = 0
        self.clock = 0.0
        self.tick = 0.0  # seconds the fake clock moves on per claim
        self.during_reap: Any = None  # called inside reap()
        self.during_sweep: Any = None  # called inside sweep()
        self.refunded: list[ParseJob] = []

    async def sweep(self) -> int:
        self.sweeps.append(self.clock)
        self.events.append("sweep")
        if self.during_sweep is not None:
            self.during_sweep()
        if self.sweep_fails:
            self.sweep_fails -= 1
            raise ConnectionError("secret-looking-detail-4410")
        return 0

    async def keep_fresh(self) -> int:
        self.fresh.append(self.clock)
        self.events.append("fresh")
        if self.fresh_fails:
            self.fresh_fails -= 1
            raise ConnectionError("secret-looking-detail-6620")
        return 0

    async def reap(self) -> int:
        self.events.append("reap")
        if self.during_reap is not None:
            self.during_reap()
        return 0

    async def claim(self) -> ParseJob | None:
        self.clock += self.tick
        if self.claim_fails:
            self.claim_fails -= 1
            raise ConnectionError("secret-looking-detail-7710")
        job = self.jobs.pop(0) if self.jobs else None
        self.events.append(f"claim:{f'd{job.document_id.int}' if job else None}")
        return job

    async def run_one(self, job: ParseJob) -> None:
        self.events.append(f"start:d{job.document_id.int}")
        try:
            if self.hold:
                await self.finish.wait()
        except asyncio.CancelledError:
            self.events.append(f"cancelled:d{job.document_id.int}")
            raise
        self.events.append(f"end:d{job.document_id.int}")  # the real run_one completes or releases the job here

    async def refund(self, job: ParseJob) -> bool:
        self.events.append(f"refund:d{job.document_id.int}")
        self.refunded.append(job)
        return True


@pytest.fixture
def loop_env(valid_env, monkeypatch, tmp_path):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))  # the start removes parse directories: never the host's
    events = _Events()
    fake = FakeWorker(events, [])

    async def close() -> None:
        fake.closed = True
        events.append("close")

    monkeypatch.setattr(worker_run, "build_worker", lambda _settings: (fake, close))
    monkeypatch.setattr(worker_run, "POLL_SECONDS", 0.001)
    monkeypatch.setattr(worker_run, "_clock", lambda: fake.clock)
    stops: list[asyncio.Event] = []
    real_install = worker_run._install_signal_handlers

    def install(stop: asyncio.Event) -> None:
        stops.append(stop)  # the loop's stop event: a test may set it inside a step, as a signal would
        real_install(stop)

    monkeypatch.setattr(worker_run, "_install_signal_handlers", install)
    # No real health server: it binds the fixed port 8001 (shared by parallel test workers).
    monkeypatch.setattr(worker_run.health_server, "start", lambda *_args, **_kwargs: None)
    return types.SimpleNamespace(events=events, worker=fake, stops=stops, settings=load_settings("worker", valid_env))


def _sigterm() -> None:
    assert signal.getsignal(signal.SIGTERM) not in _UNHANDLED, "the loop did not install its SIGTERM handler"
    os.kill(os.getpid(), signal.SIGTERM)


async def test_the_loop_claims_until_stopped(loop_env):
    loop_env.worker.jobs = [_job(1), _job(2)]
    task = asyncio.create_task(worker_run.run(loop_env.settings))

    await _until(loop_env.events, lambda: loop_env.events.count("claim:None") >= 2)
    _sigterm()
    code = await asyncio.wait_for(task, UNTIL_SECONDS)

    events = loop_env.events
    assert code == 0
    assert [e for e in events if e.startswith(("start:", "end:"))] == ["start:d1", "end:d1", "start:d2", "end:d2"]
    assert events.index("reap") < events.index("claim:d1")  # every round reaps before it claims
    assert events[-1] == "close"


async def test_a_stop_signal_waits_for_the_running_job(loop_env, monkeypatch):
    real_drain = worker_run._drain

    async def drain(parser, job, running):
        loop_env.events.append("drain")
        await real_drain(parser, job, running)

    monkeypatch.setattr(worker_run, "_drain", drain)
    loop_env.worker.jobs, loop_env.worker.hold = [_job(1)], True
    task = asyncio.create_task(worker_run.run(loop_env.settings))
    await _until(loop_env.events, lambda: "start:d1" in loop_env.events)

    _sigterm()
    await _until(loop_env.events, lambda: "drain" in loop_env.events)
    assert not task.done()  # still waiting for the job
    loop_env.worker.finish.set()
    code = await asyncio.wait_for(task, UNTIL_SECONDS)

    assert code == 0
    assert loop_env.events[-2:] == ["end:d1", "close"]


async def test_nothing_is_claimed_after_the_stop_signal(loop_env):
    loop_env.worker.jobs, loop_env.worker.hold = [_job(1), _job(2)], True
    task = asyncio.create_task(worker_run.run(loop_env.settings))
    await _until(loop_env.events, lambda: "start:d1" in loop_env.events)

    _sigterm()
    loop_env.worker.finish.set()
    await asyncio.wait_for(task, UNTIL_SECONDS)

    assert "claim:d2" not in loop_env.events and "start:d2" not in loop_env.events


@pytest.mark.parametrize("step", ["reap", "sweep"])
async def test_a_stop_signal_during_the_reap_or_the_sweep_claims_nothing(loop_env, step):
    """The signal lands while the round's reap or sweep runs: the claim after it never happens."""

    loop_env.worker.jobs = [_job(1)]

    def signal_arrives() -> None:  # the loop's stop event exists only once run() started
        loop_env.stops[0].set()

    setattr(loop_env.worker, f"during_{step}", signal_arrives)

    code = await asyncio.wait_for(worker_run.run(loop_env.settings), UNTIL_SECONDS)

    assert code == 0
    assert not [e for e in loop_env.events if e.startswith(("claim:", "start:"))]
    assert loop_env.worker.jobs == [_job(1)]  # no attempt was spent


async def test_a_stop_gives_the_running_job_back_without_spending_the_attempt(loop_env, monkeypatch):
    monkeypatch.setattr(worker_run, "GRACEFUL_SHUTDOWN", timedelta(seconds=0.05))
    loop_env.worker.jobs, loop_env.worker.hold = [_job(1)], True  # a job that never ends
    task = asyncio.create_task(worker_run.run(loop_env.settings))
    await _until(loop_env.events, lambda: "start:d1" in loop_env.events)

    _sigterm()
    code = await asyncio.wait_for(task, UNTIL_SECONDS)

    events = loop_env.events
    assert code == 0
    assert loop_env.worker.refunded == [_job(1)]
    assert events.index("cancelled:d1") < events.index("refund:d1") < events.index("close")
    assert "end:d1" not in events  # neither completed nor released: run_one never reached its end


async def test_a_job_that_ends_within_the_grace_is_completed(loop_env, monkeypatch):
    real_drain = worker_run._drain

    async def drain(parser, job, running):
        loop_env.events.append("drain")
        await real_drain(parser, job, running)

    monkeypatch.setattr(worker_run, "_drain", drain)
    loop_env.worker.jobs, loop_env.worker.hold = [_job(1)], True
    task = asyncio.create_task(worker_run.run(loop_env.settings))
    await _until(loop_env.events, lambda: "start:d1" in loop_env.events)

    _sigterm()
    await _until(loop_env.events, lambda: "drain" in loop_env.events)  # inside the grace
    loop_env.worker.finish.set()
    code = await asyncio.wait_for(task, UNTIL_SECONDS)

    assert code == 0
    assert "end:d1" in loop_env.events
    assert loop_env.worker.refunded == [] and "cancelled:d1" not in loop_env.events


class _Exits(list[int]):
    """The fake ``os._exit``: records the code (the process goes on) and wakes ``_until``."""

    def __init__(self, events: _Events) -> None:
        super().__init__()
        self.events = events

    def __call__(self, code: int) -> None:
        self.append(code)
        self.events.append("exit")


@pytest.fixture
def overrun(loop_env, monkeypatch) -> _Exits:
    """A held job, a watchdog that looks every round of the loop, a fake exit and a clock that counts its reads."""

    exits = _Exits(loop_env.events)
    monkeypatch.setattr(worker_run, "_exit", exits)
    monkeypatch.setattr(worker_run, "WATCHDOG_SECONDS", 0.001)

    def clock() -> float:
        loop_env.events.append("clock")
        return loop_env.worker.clock

    monkeypatch.setattr(worker_run, "_clock", clock)
    loop_env.worker.jobs, loop_env.worker.hold = [_job(1)], True
    return exits


async def _held_until(loop_env, ran: float, predicate) -> None:
    """Run the loop until the job runs, move the clock on by ``ran`` seconds, wait for ``predicate``, then stop."""

    task = asyncio.create_task(worker_run.run(loop_env.settings))
    try:
        await _until(loop_env.events, lambda: "start:d1" in loop_env.events)
        loop_env.worker.clock += ran
        await _until(loop_env.events, predicate)
    finally:
        loop_env.worker.finish.set()
        _sigterm()
        await asyncio.wait_for(task, UNTIL_SECONDS)


async def test_an_attempt_over_the_limit_ends_the_process(loop_env, overrun, caplog):
    caplog.set_level("ERROR", logger="worker.run")
    limit = (worker_run.ATTEMPT_LIMIT + worker_run.ATTEMPT_OVERRUN).total_seconds()

    await _held_until(loop_env, limit + 5, lambda: "exit" in loop_env.events)

    assert overrun == [worker_run.EXIT_FAILED] and worker_run.EXIT_FAILED != 0
    [record] = [r for r in caplog.records if r.getMessage() == "worker.attempt.overrun"]
    assert (record.document_id, record.attempt, record.seconds) == (str(UUID(int=1)), 1, round(limit + 5))


async def test_an_attempt_within_the_limit_is_left_alone(loop_env, overrun):
    limit = (worker_run.ATTEMPT_LIMIT + worker_run.ATTEMPT_OVERRUN).total_seconds()

    # The watchdog looks again and again (each look reads the clock) and finds the attempt 1 s inside its limit.
    await _held_until(loop_env, limit - 1, lambda: loop_env.events.count("clock") >= 50)

    assert overrun == []
    assert "end:d1" in loop_env.events


def test_the_overrun_is_a_minute_past_the_attempt_limit():
    assert timedelta(seconds=60) == worker_run.ATTEMPT_OVERRUN
    assert worker_run._exit is os._exit


async def test_the_parse_directories_a_killed_parser_left_are_removed_before_the_first_claim(
    loop_env, tmp_path, monkeypatch
):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    left = tmp_path / f"{PARSE_TEMP_PREFIX}abc"
    left.mkdir()
    (left / "upload.pdf").write_bytes(b"%PDF")
    kept = tmp_path / "unrelated"
    kept.mkdir()
    seen: list[bool] = []
    loop_env.worker.during_reap = lambda: seen.append(left.exists())  # each round reaps right before it claims
    task = asyncio.create_task(worker_run.run(loop_env.settings))

    await _until(loop_env.events, lambda: "claim:None" in loop_env.events)
    _sigterm()
    assert await asyncio.wait_for(task, UNTIL_SECONDS) == 0

    assert seen[0] is False
    assert kept.exists()


async def test_a_failed_removal_of_parse_directories_does_not_stop_the_start(loop_env, tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "missing"))
    task = asyncio.create_task(worker_run.run(loop_env.settings))

    await _until(loop_env.events, lambda: "claim:None" in loop_env.events)
    _sigterm()

    assert await asyncio.wait_for(task, UNTIL_SECONDS) == 0


def test_graceful_shutdown_is_15_seconds_the_poll_2_and_the_sweep_60():
    assert timedelta(seconds=15) == worker_run.GRACEFUL_SHUTDOWN
    assert worker_run.POLL_SECONDS == 2.0
    assert worker_run.SWEEP_INTERVAL_SECONDS == 60.0


async def test_the_sweep_runs_once_per_interval_not_per_poll(loop_env):
    """Each poll moves the fake clock on by 2 s: 300 polls are 600 s, so ten sweeps (0, 60, ..., 540 s)."""

    loop_env.worker.tick = 2.0
    task = asyncio.create_task(worker_run.run(loop_env.settings))

    await _until(loop_env.events, lambda: loop_env.events.count("claim:None") >= 300)
    _sigterm()
    await asyncio.wait_for(task, UNTIL_SECONDS)

    polls = loop_env.events.count("reap")
    sweeps = loop_env.worker.sweeps
    assert polls >= 300 and loop_env.events.index("sweep") < loop_env.events.index("reap")  # the first round sweeps
    assert sweeps[:10] == [60.0 * n for n in range(10)]
    assert len(sweeps) == int((polls - 1) * 2.0 // 60.0) + 1  # once per 60 s of the clock, never per poll


async def test_a_failing_sweep_does_not_stop_the_loop(loop_env, caplog):
    loop_env.worker.tick, loop_env.worker.sweep_fails = 30.0, 1
    loop_env.worker.jobs = [_job(1)]
    caplog.set_level("WARNING", logger="worker.run")
    task = asyncio.create_task(worker_run.run(loop_env.settings))

    await _until(loop_env.events, lambda: len(loop_env.worker.sweeps) >= 2 and "end:d1" in loop_env.events)
    _sigterm()
    assert await asyncio.wait_for(task, UNTIL_SECONDS) == 0

    [failed] = [r for r in caplog.records if r.getMessage() == "worker.sweep.failed"]
    assert failed.error_type == "ConnectionError"
    assert "secret-looking-detail-4410" not in caplog.text
    assert loop_env.worker.sweeps[1] >= 60.0  # tried again at the next interval


async def test_the_queue_is_kept_fresh_once_per_interval_and_a_failure_does_not_stop_the_loop(loop_env, caplog):
    """Each poll moves the fake clock on by 2 s; the first call fails and is tried again at the next interval."""

    loop_env.worker.tick, loop_env.worker.fresh_fails = 2.0, 1
    caplog.set_level("WARNING", logger="worker.run")
    task = asyncio.create_task(worker_run.run(loop_env.settings))

    await _until(loop_env.events, lambda: loop_env.events.count("claim:None") >= 300)
    _sigterm()
    assert await asyncio.wait_for(task, UNTIL_SECONDS) == 0

    fresh = loop_env.worker.fresh
    assert fresh[:10] == [60.0 * n for n in range(10)]
    assert fresh == loop_env.worker.sweeps  # at the sweep's cadence, never per poll
    [failed] = [r for r in caplog.records if r.getMessage() == "worker.keep_fresh.failed"]
    assert failed.error_type == "ConnectionError"
    assert "secret-looking-detail-6620" not in caplog.text


async def test_a_failed_poll_is_logged_with_the_type_only_and_the_loop_goes_on(loop_env, caplog):
    loop_env.worker.claim_fails, loop_env.worker.jobs = 2, [_job(1)]
    caplog.set_level("WARNING", logger="worker.run")
    task = asyncio.create_task(worker_run.run(loop_env.settings))

    await _until(loop_env.events, lambda: "end:d1" in loop_env.events)
    _sigterm()
    assert await asyncio.wait_for(task, UNTIL_SECONDS) == 0

    failed = [r for r in caplog.records if r.getMessage() == "worker.poll.failed"]
    assert len(failed) == 2 and failed[0].error_type == "ConnectionError"
    assert "secret-looking-detail-7710" not in caplog.text


async def test_a_startup_failure_is_logged_with_the_type_only(loop_env, monkeypatch, caplog):
    def refuse(settings: Any):
        raise RuntimeError("secret-looking-detail-5530")

    monkeypatch.setattr(worker_run, "build_worker", refuse)
    caplog.set_level("ERROR", logger="worker.run")

    code = await asyncio.wait_for(worker_run.run(loop_env.settings), UNTIL_SECONDS)

    assert code == 1
    record = next(r for r in caplog.records if r.getMessage() == "worker.run.failed")
    assert record.error_type == "RuntimeError"
    assert "secret-looking-detail-5530" not in caplog.text


async def test_the_loop_never_closes_the_logger_the_entrypoint_does(loop_env, monkeypatch):
    closed: list[str] = []
    monkeypatch.setattr(central, "close", lambda: closed.append("close"))
    task = asyncio.create_task(worker_run.run(loop_env.settings))
    await _until(loop_env.events, lambda: "claim:None" in loop_env.events)

    _sigterm()
    await asyncio.wait_for(task, UNTIL_SECONDS)

    assert closed == []


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind((LOCAL, 0))
        return int(probe.getsockname()[1])


def _get(port: int) -> int:
    connection = http.client.HTTPConnection(LOCAL, port, timeout=2)
    try:
        connection.request("GET", "/healthz")
        return connection.getresponse().status
    finally:
        connection.close()


async def test_the_health_port_answers_while_a_job_runs(loop_env, valid_env, monkeypatch):
    monkeypatch.setattr(worker_run.health_server, "start", REAL_HEALTH_START)
    port = _free_port()
    settings = load_settings("worker", {**valid_env, "WORKER_HEALTH_PORT": str(port)})
    loop_env.worker.jobs, loop_env.worker.hold = [_job(1)], True
    task = asyncio.create_task(worker_run.run(settings))
    try:
        await _until(loop_env.events, lambda: "start:d1" in loop_env.events)
        assert await asyncio.to_thread(_get, port) == 200
    finally:
        loop_env.worker.finish.set()
        _sigterm()
        await asyncio.wait_for(task, UNTIL_SECONDS)

    with pytest.raises(ConnectionRefusedError):
        _get(port)


# ------------------------------------------------------------------------------------------------ build_worker.close
class _Store:
    def __init__(self, engine: Any) -> None:
        self.engine, self.closed = engine, 0

    async def close(self) -> None:
        self.closed += 1


class _Engine:
    def __init__(self, *, dispose_fails: bool = False) -> None:
        self.dispose_fails, self.disposed = dispose_fails, 0

    async def dispose(self) -> None:
        self.disposed += 1
        if self.dispose_fails:
            raise ConnectionError("dispose failed")


def _build(monkeypatch, valid_env, engine: _Engine) -> tuple[Any, _Store]:
    stores: list[_Store] = []

    def store_of(bound: Any) -> _Store:
        stores.append(_Store(bound))
        return stores[-1]

    monkeypatch.setattr(worker_run, "build_engine", lambda _database: engine)
    monkeypatch.setattr(worker_run, "PostgresObjectStore", store_of)
    monkeypatch.setattr(worker_run, "build_session_factory", lambda _engine: None)
    _parser, close = worker_run.build_worker(load_settings("worker", valid_env))
    return close, stores[0]


async def test_close_closes_the_store_and_the_engine_once_and_is_idempotent(monkeypatch, valid_env):
    engine = _Engine()
    close, store = _build(monkeypatch, valid_env, engine)

    await close()
    await close()

    assert (store.closed, engine.disposed) == (1, 1)
    assert store.engine is engine


async def test_close_releases_the_store_even_when_the_engine_dispose_fails(monkeypatch, valid_env):
    engine = _Engine(dispose_fails=True)
    close, store = _build(monkeypatch, valid_env, engine)

    with pytest.raises(ConnectionError):
        await close()
    await close()  # nothing is closed twice

    assert (store.closed, engine.disposed) == (1, 1)
