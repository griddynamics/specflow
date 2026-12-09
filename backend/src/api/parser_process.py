"""The parser as a child process of the api: ``specflow worker`` (``worker.run``), started, restarted and stopped here.

The api's lifespan starts it once the runtime is built and stops it first at shutdown (``api.app``). A process, not a
thread: Docling and PyTorch hold the interpreter for long stretches and can crash natively; a child keeps the api's
event loop free, gives its memory back when it is restarted, and the api process imports no Docling (this module
imports nothing of ``worker`` or ``file_parsers``).

- The child gets ``env`` (the runtime passes ``api.runtime.parser_environment``: the worker role's settings and the
  process variables, no integration secret); its stdout and stderr are the api's (no pipe that can fill), so its JSON
  log lines go where the api's go.
- A child that exits for any reason while the api runs is started again after ``RESTART_DELAY``; the delay doubles up
  to ``RESTART_DELAY_MAX`` and goes back to ``RESTART_DELAY`` after a child ran ``STEADY_RUN`` seconds. A child that
  cannot be started (``OSError``) is logged and tried again the same way: the api keeps serving (``/readyz`` does not
  depend on the parser). The job a dead child held is taken again after its lease (``db.parse_jobs``).
- With a ``HealthCheck`` (the runtime passes the worker's liveness port, ``worker.health_server``) the child is polled
  every ``HEALTH_INTERVAL`` seconds, ``HEALTH_TIMEOUT`` each, as the platform's liveness probe once did: after
  ``HEALTH_FAILURES`` failed checks in a row it is killed (SIGKILL) and the restart above takes over. Only a child that
  has answered at least once since it started is killed: one that never answered (the port may be another process's
  on a developer's machine) is logged once (``api.parser.health_unknown``) and left alone.
- ``aclose``: no restart and no health check any more; SIGTERM, then SIGKILL after ``STOP_TIMEOUT``. ``STOP_TIMEOUT``
  is longer than the worker's own grace (``worker.run.GRACEFUL_SHUTDOWN``), so a parse cut off by a stop is given back
  without spending its attempt; the platform's grace period (compose ``stop_grace_period``,
  ``terminationGracePeriodSeconds``) is longer than both.

Logs carry ids and numbers only: ``api.parser.started`` (pid), ``api.parser.exited`` (pid, return code, seconds it
ran), ``api.parser.restarting`` (delay), ``api.parser.start_failed`` (error type), ``api.parser.unresponsive`` and
``api.parser.health_unknown`` (pid, failures), ``api.parser.stopped``.
"""

from __future__ import annotations

import asyncio
import http.client
import signal
import sys
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from http import HTTPStatus
from typing import Final
from urllib.parse import urlsplit

from logger.containment import Contain
from logger.logger import ERROR, INFO, WARNING, get_logger, log_event

logger = get_logger("api.parser_process")

RESTART_DELAY: Final = 2.0  # seconds before the first restart
RESTART_DELAY_MAX: Final = 60.0  # the delay doubles up to this; it resets after STEADY_RUN seconds of running
STEADY_RUN: Final = 60.0
STOP_TIMEOUT: Final = 20.0  # seconds between SIGTERM and SIGKILL at shutdown
HEALTH_INTERVAL: Final = 30.0  # seconds between two checks of the child's health port
HEALTH_TIMEOUT: Final = 5.0  # seconds one check may take
HEALTH_FAILURES: Final = 3  # failed checks in a row that get a child killed (once it has answered)
#: ``specflow worker``: the entry point of the ``specflow`` console script (``cli:main``) on this interpreter, so it
#: runs the same in the image and under ``uv run``.
WORKER_ARGV: Final[tuple[str, ...]] = (
    sys.executable,
    "-c",
    "import sys; from cli import main; sys.exit(main())",
    "worker",
)

#: The clock a child's run time is measured on (tests replace it).
_clock: Callable[[], float] = time.monotonic

#: One health check: ``(url, seconds it may take)`` -> whether the child answered 200.
HealthFetch = Callable[[str, float], Awaitable[bool]]


def _answers(url: str, limit_seconds: float) -> bool:
    parts = urlsplit(url)
    connection = http.client.HTTPConnection(parts.hostname or "", parts.port, timeout=limit_seconds)
    try:
        connection.request("GET", parts.path or "/")
        return connection.getresponse().status == HTTPStatus.OK
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


async def fetch_health(url: str, limit_seconds: float) -> bool:
    """``GET url`` off the event loop (no proxy); ``True`` for a 200 within ``limit_seconds``, else ``False``."""

    return await asyncio.to_thread(_answers, url, limit_seconds)


@dataclass(frozen=True)
class HealthCheck:
    """How the child's health port is watched: ``url`` every ``interval`` seconds, ``timeout`` seconds each; the child
    is killed after ``failures`` failed checks in a row once it has answered; ``fetch`` makes one check (tests)."""

    url: str
    interval: float = HEALTH_INTERVAL
    timeout: float = HEALTH_TIMEOUT
    failures: int = HEALTH_FAILURES
    fetch: HealthFetch = fetch_health


class ParserProcess:
    """One ``specflow worker`` child at a time, restarted while the api runs."""

    def __init__(
        self,
        argv: Sequence[str] = WORKER_ARGV,
        *,
        env: Mapping[str, str] | None = None,
        restart_delay: float = RESTART_DELAY,
        restart_delay_max: float = RESTART_DELAY_MAX,
        stop_timeout: float = STOP_TIMEOUT,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        health: HealthCheck | None = None,
    ) -> None:
        self._argv = tuple(argv)
        self._env = None if env is None else dict(env)
        self._restart_delay = restart_delay
        self._restart_delay_max = restart_delay_max
        self._stop_timeout = stop_timeout
        self._sleep = sleep
        self._health_check = health
        self._process: asyncio.subprocess.Process | None = None
        self._started_at = 0.0
        self._watcher: asyncio.Task[None] | None = None
        self._health: asyncio.Task[None] | None = None
        self._closed = False
        self._spawning = asyncio.Lock()  # aclose never misses a child that is being started

    @property
    def pid(self) -> int | None:
        """The pid of the running child; ``None`` while none runs."""

        process = self._process
        return None if process is None or process.returncode is not None else process.pid

    async def start(self) -> None:
        """Start the child and the task that watches it; returns at once. A second call (or one after ``aclose``)
        does nothing."""

        if self._closed or self._watcher is not None:
            return
        await self._spawn()
        self._watcher = asyncio.create_task(self._watch(), name="api-parser")
        if self._health_check is not None:
            self._health = asyncio.create_task(self._check_health(self._health_check), name="api-parser-health")

    async def aclose(self) -> None:
        """No restart and no health check any more; SIGTERM, wait ``stop_timeout``, SIGKILL. Never raises."""

        self._closed = True
        with Contain() as contained:
            if self._health is not None:
                self._health.cancel()
                with suppress(asyncio.CancelledError):
                    await self._health
            async with self._spawning:
                process = self._process
            if process is not None and process.returncode is None:
                await self._stop(process)
            if self._watcher is not None:
                self._watcher.cancel()
                with suppress(asyncio.CancelledError):
                    await self._watcher
        if contained.error is not None:
            log_event(logger, ERROR, "api.parser.stop_failed", error_type=contained.error_type)
        log_event(logger, INFO, "api.parser.stopped")

    async def _stop(self, process: asyncio.subprocess.Process) -> None:
        with suppress(ProcessLookupError):
            process.send_signal(signal.SIGTERM)
        try:
            await asyncio.wait_for(process.wait(), self._stop_timeout)
        except TimeoutError:
            log_event(logger, WARNING, "api.parser.killed", pid=process.pid, stop_timeout_s=self._stop_timeout)
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
        self._log_exit(process)

    async def _spawn(self) -> None:
        async with self._spawning:
            if self._closed:
                return
            try:
                # stdout and stderr are inherited (None): the child's lines go where the api's go.
                self._process = await asyncio.create_subprocess_exec(
                    *self._argv, stdin=asyncio.subprocess.DEVNULL, env=self._env
                )
            except OSError as error:
                self._process = None
                log_event(logger, ERROR, "api.parser.start_failed", error_type=type(error).__name__)
                return
            self._started_at = _clock()
            log_event(logger, INFO, "api.parser.started", pid=self._process.pid)

    async def _watch(self) -> None:
        """Wait for the child; start it again after the delay until ``aclose``."""

        delay = self._restart_delay
        while True:
            process = self._process
            if process is not None:
                await process.wait()
            if self._closed:
                return  # aclose stops the child and logs its exit
            if process is not None and self._log_exit(process) >= STEADY_RUN:
                delay = self._restart_delay
            log_event(logger, WARNING, "api.parser.restarting", delay_s=delay)
            await self._sleep(delay)
            delay = min(delay * 2, self._restart_delay_max)
            await self._spawn()

    async def _check_health(self, check: HealthCheck) -> None:
        """Poll the child's health port; kill a child that answered once and then failed ``check.failures`` checks
        in a row (the watcher starts the next one)."""

        child: asyncio.subprocess.Process | None = None
        answered, failures = False, 0
        while True:
            await asyncio.sleep(check.interval)
            process = self._process
            if process is None or process.returncode is not None:
                continue
            if process is not child:  # a new child: nothing is known of it yet
                child, answered, failures = process, False, 0
            ok = False
            with Contain():
                ok = await check.fetch(check.url, check.timeout)
            if ok:
                answered, failures = True, 0
                continue
            failures += 1
            if failures != check.failures:
                continue
            if not answered:
                log_event(logger, WARNING, "api.parser.health_unknown", pid=process.pid, failures=failures)
                continue
            log_event(logger, ERROR, "api.parser.unresponsive", pid=process.pid, failures=failures)
            with suppress(ProcessLookupError):
                process.kill()
            answered = False  # killed: not again, whatever the next checks of it say

    def _log_exit(self, process: asyncio.subprocess.Process) -> float:
        """Log the child's exit once; returns the seconds it ran."""

        ran = _clock() - self._started_at
        if self._process is process:
            self._process = None
            log_event(
                logger,
                INFO if self._closed else WARNING,
                "api.parser.exited",
                pid=process.pid,
                return_code=process.returncode,
                ran_s=round(ran, 1),
            )
        return ran
