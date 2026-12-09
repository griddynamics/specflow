"""The parser's loop: ``run(settings)`` is the work-module contract of ``specflow worker``.

Until a stop signal (SIGTERM or SIGINT) it reaps the jobs no attempt is left for (``ParseWorker.reap``), claims the
next job and runs it, or sleeps ``POLL_SECONDS`` when the queue is empty. At most once every ``SWEEP_INTERVAL_SECONDS``
(the first time at the first round) it sweeps the bytes no open parse needs (``ParseWorker.sweep``): nothing needs
them gone faster than ``parse_jobs.ORPHAN_AFTER``; then it keeps the documents of the queue fresh
(``ParseWorker.keep_fresh``), so a file that waits behind others never reads stale. Each is its own call: a failure is
logged and tried again at the next interval.
One job at a time: the next is claimed only when the running one ended. A failed poll (the database is out of reach)
is logged with its type and tried again at the next round.

A watchdog looks at the running job every ``WATCHDOG_SECONDS``: when it has run longer than ``ATTEMPT_LIMIT +
ATTEMPT_OVERRUN`` (the heartbeat stopped extending its lease at ``ATTEMPT_LIMIT``) it logs ``worker.attempt.overrun``
and ends the process with ``EXIT_FAILED`` through ``os._exit``: a conversion stuck in native code cannot be cancelled,
and with one serial parser it would stop every parse. The api starts the process again (``api.parser_process``); the
next claim takes the job as its next attempt, or the reap fails the document ``internal_error``.

On a stop signal nothing more is claimed; the running job gets up to ``GRACEFUL_SHUTDOWN`` to end. A job still running
then is cancelled and given back without counting its attempt (``ParseWorker.refund``): a stop of the api (which starts
this process, ``api.parser_process``) never spends one of the ``MAX_ATTEMPTS``. A failed refund leaves the job to its
lease. A process that is killed (SIGKILL, out of memory) still spends its attempt through the lease. The conversion
thread cannot be interrupted, so the interpreter lives until it ends; the api kills the process after its
``STOP_TIMEOUT``.

At start, before its first claim, it removes the parse directories a killed parser left (``storage.leftovers``).

The liveness port (``health_server``) is up from the start until the loop has ended. The process entrypoint
(``cli.main``) calls ``logger.close()`` exactly once, after ``run`` returned; this module never closes the logger.
"""

from __future__ import annotations

import asyncio
import os
import signal
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from datetime import timedelta
from typing import Final

from db.parse_jobs import ATTEMPT_LIMIT, ParseJob
from db.session import build_engine, build_session_factory
from file_parsers.convert import PARSE_TEMP_PREFIX
from logger.containment import Contain
from logger.logger import ERROR, INFO, WARNING, flush, get_logger, log_event
from settings import RoleSettings
from storage.leftovers import remove_leftovers
from storage.postgres import PostgresObjectStore
from worker import diagnostics, health_server
from worker.parse import ParseWorker

logger = get_logger("worker.run")

POLL_SECONDS: Final = 2.0
SWEEP_INTERVAL_SECONDS: Final = 60.0
GRACEFUL_SHUTDOWN: Final = timedelta(seconds=15)
ATTEMPT_OVERRUN: Final = timedelta(seconds=60)  # past ATTEMPT_LIMIT the lease has run out: the process ends
WATCHDOG_SECONDS: Final = 10.0
FLUSH_SECONDS: Final = 2.0  # the overrun line is written before the process ends
PARSE_THREAD_PREFIX: Final = "parse-cpu"
SINGLE_THREAD: Final = 1  # one conversion at a time per process
EXIT_OK: Final = 0
EXIT_FAILED: Final = 1

Close = Callable[[], Awaitable[None]]
#: The clock the sweep interval and a job's run time are measured on (tests replace it).
_clock: Callable[[], float] = time.monotonic
#: How an overrun ends the process (tests replace it): ``os._exit``, as a thread stuck in native code never ends.
_exit: Callable[[int], object] = os._exit


def build_worker(settings: RoleSettings) -> tuple[ParseWorker, Close]:
    """The parse worker on a lazy engine (no connection yet), the object store on it and one conversion thread, and
    the call that releases them."""

    engine = build_engine(settings.database)
    store = PostgresObjectStore(engine)
    executor = ThreadPoolExecutor(max_workers=SINGLE_THREAD, thread_name_prefix=PARSE_THREAD_PREFIX)

    closed = False

    async def close() -> None:
        """Release the thread, the store and the engine once; the store goes even when the engine's dispose fails."""

        nonlocal closed
        if closed:
            return
        closed = True
        executor.shutdown(wait=False)
        try:
            await store.close()
        finally:
            await engine.dispose()

    return ParseWorker(build_session_factory(engine), store, executor), close


def _install_signal_handlers(stop: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        with suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(signum, stop.set)


async def _sleep_or_stop(stop: asyncio.Event, seconds: float) -> None:
    with suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), seconds)


async def _wait_for_job(running: asyncio.Task[None], stop: asyncio.Event) -> bool:
    """Wait until the job ends (``True``) or a stop signal arrives (``False``)."""

    stopper = asyncio.create_task(stop.wait())
    try:
        await asyncio.wait([running, stopper], return_when=asyncio.FIRST_COMPLETED)
    finally:
        stopper.cancel()
    return running.done()


async def _drain(parser: ParseWorker, job: ParseJob, running: asyncio.Task[None]) -> None:
    """After a stop signal: the running job gets ``GRACEFUL_SHUTDOWN``, then it is cancelled and given back without
    counting its attempt."""

    done, _ = await asyncio.wait([running], timeout=GRACEFUL_SHUTDOWN.total_seconds())
    if done:
        await running
        return
    running.cancel()
    with suppress(asyncio.CancelledError):
        await running
    refunded = False
    with Contain() as contained:
        refunded = await parser.refund(job)
    log_event(
        logger,
        WARNING,
        "worker.shutdown.job_refunded" if refunded else "worker.shutdown.job_left",
        document_id=str(job.document_id),
        attempt=job.attempt,
        grace_s=GRACEFUL_SHUTDOWN.total_seconds(),
        error_type=contained.error_type,
    )


async def _watch_attempt(job: ParseJob, started: float) -> None:
    """End the process once the job has run past ``ATTEMPT_LIMIT + ATTEMPT_OVERRUN``."""

    limit = (ATTEMPT_LIMIT + ATTEMPT_OVERRUN).total_seconds()
    while True:
        ran = _clock() - started
        if ran >= limit:
            break
        await asyncio.sleep(WATCHDOG_SECONDS)
    log_event(
        logger,
        ERROR,
        "worker.attempt.overrun",
        document_id=str(job.document_id),
        attempt=job.attempt,
        seconds=round(ran),
    )
    await asyncio.to_thread(flush, FLUSH_SECONDS)
    _exit(EXIT_FAILED)


async def work(parser: ParseWorker, stop: asyncio.Event) -> None:
    """Reap, claim and run jobs until ``stop`` is set."""

    next_sweep = _clock()  # the first round sweeps
    while not stop.is_set():
        if _clock() >= next_sweep:
            next_sweep = _clock() + SWEEP_INTERVAL_SECONDS
            with Contain() as swept:
                await parser.sweep()
            if swept.error is not None:
                log_event(logger, WARNING, "worker.sweep.failed", error_type=swept.error_type)
            with Contain() as touched:
                await parser.keep_fresh()
            if touched.error is not None:
                log_event(logger, WARNING, "worker.keep_fresh.failed", error_type=touched.error_type)
        job = None
        with Contain() as polled:
            await parser.reap()
            if not stop.is_set():  # a signal during the sweep or the reap: claim nothing more
                job = await parser.claim()
        if stop.is_set() and job is None:
            return  # a job claimed as the signal came is run and drained below, not left to its lease
        if polled.error is not None:
            log_event(logger, WARNING, "worker.poll.failed", error_type=polled.error_type)
        if job is None:
            await _sleep_or_stop(stop, POLL_SECONDS)
            continue
        running = asyncio.create_task(parser.run_one(job))
        watchdog = asyncio.create_task(_watch_attempt(job, _clock()))
        try:
            if await _wait_for_job(running, stop):
                await running
                continue
            await _drain(parser, job, running)
            return
        finally:
            watchdog.cancel()
            with suppress(asyncio.CancelledError):
                await watchdog


async def run(settings: RoleSettings) -> int:
    """Work off the parse queue until SIGTERM; returns the process exit code."""

    stop = asyncio.Event()
    _install_signal_handlers(stop)  # first: a signal during the start still runs the cleanup
    # Liveness for the platform probe; up until the loop has ended.
    health = health_server.start(settings.app.worker_health_port)
    # TEMPORARY (parser freeze investigation): after the signal handlers,
    # so the faulthandler SIGTERM dump chains to them.
    diag = diagnostics.start()
    close: Close | None = None
    code = EXIT_OK
    try:
        with Contain() as contained:
            parser, close = build_worker(settings)
            await remove_leftovers(PARSE_TEMP_PREFIX)  # what a killed parser left; none of this one's runs yet
            log_event(logger, INFO, "worker.started", poll_s=POLL_SECONDS)
            await work(parser, stop)
        if contained.error is not None:
            # The type only, never the message; logged before the entrypoint closes the logger.
            code = EXIT_FAILED
            log_event(logger, ERROR, "worker.run.failed", error_type=contained.error_type)
    finally:
        if close is not None:
            with Contain() as closing:
                await close()
            if closing.error is not None:
                log_event(logger, WARNING, "worker.close.failed", error_type=closing.error_type)
        log_event(logger, INFO, "worker.stopped")
        if health is not None:
            health.close()
        if diag is not None:
            diag.stop()
    return code
