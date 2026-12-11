"""``DriveImportRunner``: runs the Google Drive imports of the API process (INT-GDUI-0003/0004).

An import is one asyncio task per source that runs the steps of ``drive.importer.DriveImporter`` in order: list every
level (files become ``pending`` rows, the source ``importing``), then batches of ``BATCH_SIZE`` pending files, at
most ``ITEM_CONCURRENCY`` files at once per import and ``FILES_IN_FLIGHT`` across all imports; a file the parser
reads gets its parse started (``start_parse``) and waited for, at most ``PARSE_CONCURRENCY`` at once; then the source
is ``done``. A file that fails ends as ``error`` and never
fails the import. The listing is tried ``LIST_ATTEMPTS`` times ``LIST_RETRY_SECONDS`` apart, ``LIST_TIMEOUT`` each; a
file ``ITEM_MAX_ATTEMPTS`` times, ``ITEM_RETRY_SECONDS`` then doubled, ``ITEM_ATTEMPT_TIMEOUT`` each; a database step
``DB_ATTEMPTS`` times ``DB_RETRY_SECONDS`` apart. The soft deadline is ``SOFT_DEADLINE`` after the source's
``created_at`` on the database clock, checked before every batch and every file. The hard deadline
(``HARD_DEADLINE``, the same instant for a resumed import) stops the work in flight: the files and parse waits running
then are cancelled and waited for. When either passes, or on any other error that is not a cancellation, the import
fails (``drive_fail_import``: the source ``failed``, its open files ``error``).
A cancellation (the source was removed, or the process stops) ends the task and writes nothing.

A restart ends the tasks, so at startup (``start_recovery``) a source still ``listing`` and not touched since this
process started is failed (``unknown_error``): its exclusion list lived in the task's memory only. A source still
``importing`` has its claimed files put back to ``pending`` and its task starts again at the batch loop: the item rows
say what is done. One API replica is assumed, as for the other runners. Events carry ids and codes only.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import timedelta
from typing import Any, Final, Literal

from api.contained import Contained
from db import imports as imports_db
from db import sources as sources_db
from drive.import_models import (
    BatchItem,
    BatchRequest,
    CompleteInput,
    DriveImportInput,
    FailImportInput,
    FinishItemInput,
    ImportItemInput,
    ImportItemResult,
    WaitDocumentInput,
)
from drive.importer import BATCH_SIZE, ITEM_MAX_ATTEMPTS, DriveImporter
from logger.logger import INFO, WARNING, get_logger, log_event

logger = get_logger("api.drive_import")

__all__ = ["BATCH_SIZE", "ITEM_MAX_ATTEMPTS", "DriveImportRunner", "DriveImportRunnerClosedError"]

#: Files downloading or converting at once per import.
ITEM_CONCURRENCY: Final = 4
#: File steps (read or download, conversion, write) at once across all the imports of this process: the 4 threads of
#: the import's Drive pool (``api.app.DRIVE_IMPORT_THREADS``); it bounds the Google conversions in memory. The object
#: store's writers (``db.pending_originals.MAX_WRITERS``) count these and the Box and Dropbox downloads, and keep 4 more
#: that only uploads get.
FILES_IN_FLIGHT: Final = 4
#: Parses started and waited for at once per import.
PARSE_CONCURRENCY: Final = 2
#: The soft deadline after the source's ``created_at``: no new batch, file or parse starts after it.
SOFT_DEADLINE: Final = timedelta(hours=11)
#: The hard deadline after the source's ``created_at``: the work in flight is stopped (= the 12 h after which
#: ``db.sources`` reads an import as failed, ``DRIVE_IMPORT_EXECUTION_TIMEOUT``).
HARD_DEADLINE: Final = timedelta(hours=12)
LIST_ATTEMPTS: Final = 3
LIST_RETRY_SECONDS: Final = 5.0
LIST_TIMEOUT: Final = 20 * 60
ITEM_RETRY_SECONDS: Final = 2.0  # doubled after each attempt
ITEM_ATTEMPT_TIMEOUT: Final = 30 * 60
DB_ATTEMPTS: Final = 5
DB_RETRY_SECONDS: Final = 2.0
DB_TIMEOUT: Final = 2 * 60
#: Larger than the importer's own wait limit (``drive.importer.WAIT_LIMIT_SECONDS``, 250 min).
WAIT_STEP_TIMEOUT: Final = 255 * 60
DRIVE_KIND: Final = "gdrive"

ParseStarter = Callable[[uuid.UUID, uuid.UUID], Awaitable[object]]


class DriveImportRunnerClosedError(Exception):
    """An import was started after the runner was closed."""


class DeadlineExceededError(Exception):
    """The soft or the hard deadline passed: the whole import fails."""


def _monotonic() -> float:
    return asyncio.get_running_loop().time()


class _Import:
    """The state of one running import: its ids, its deadline and its slots."""

    def __init__(self, project_id: uuid.UUID, connection_id: uuid.UUID, deadline: float) -> None:
        self.project_id, self.connection_id, self.deadline = project_id, connection_id, deadline
        self.items = asyncio.Semaphore(ITEM_CONCURRENCY)
        self.parses = asyncio.Semaphore(PARSE_CONCURRENCY)

    def check_deadline(self) -> None:
        if _monotonic() > self.deadline:
            raise DeadlineExceededError


class DriveImportRunner:
    """Starts, bounds and stops the Drive imports of this process; held on ``Runtime.drive_imports``."""

    def __init__(
        self,
        importer: DriveImporter,
        start_parse: ParseStarter,
        *,
        transaction: Callable[[], AbstractAsyncContextManager[Any]],
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._importer = importer
        self._start_parse = start_parse
        self._transaction = transaction
        self._sleep = sleep
        self._tasks: dict[uuid.UUID, asyncio.Task[None]] = {}
        self._files = asyncio.Semaphore(FILES_IN_FLIGHT)  # shared by every import of this runner
        self._closed = False

    def start(self, project_id: uuid.UUID, connection_id: uuid.UUID, exclude: Sequence[str] = ()) -> None:
        """Run the import of the source in the background; a source that has a task is not started again."""

        self._spawn(project_id, connection_id, list(exclude), resume=False)

    def running(self) -> int:
        """How many imports have a task."""

        return len(self._tasks)

    def is_running(self, connection_id: uuid.UUID) -> bool:
        return connection_id in self._tasks

    async def cancel(self, connection_id: uuid.UUID) -> None:
        """Cancel the import of the source and return when its task has ended; no task is not an error."""

        task = self._tasks.get(connection_id)
        if task is None:
            return
        task.cancel()
        await asyncio.wait([task])
        if self._tasks.get(connection_id) is task:
            del self._tasks[connection_id]

    async def start_recovery(self) -> None:
        """Before anything is served: fail the sources a stopped process left ``listing`` and start again the ones it
        left ``importing``. A failure is logged by class and never stops the start."""

        failed: list[uuid.UUID] = []
        resumed: list[tuple[uuid.UUID, uuid.UUID]] = []
        with Contained() as recovered:
            async with self._transaction() as session:
                started = await imports_db.database_now(session)
                failed = await imports_db.fail_interrupted(session, (DRIVE_KIND,), before=started, states=("listing",))
                resumed = await sources_db.importing_connections(session, DRIVE_KIND)
                for _project_id, connection_id in resumed:
                    await sources_db.reopen_claimed_items(session, connection_id)
        if recovered.failed:
            log_event(logger, WARNING, "api.drive_import.recovery_failed", error_type=recovered.error_type)
            return
        for project_id, connection_id in resumed:
            self._spawn(project_id, connection_id, [], resume=True)
        if failed or resumed:
            log_event(logger, WARNING, "api.drive_import.recovered", failed=len(failed), resumed=len(resumed))

    async def aclose(self) -> None:
        """Cancel the running imports (the next start's recovery resumes them)."""

        self._closed = True
        tasks = [task for task in self._tasks.values() if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    # -- one import ----------------------------------------------------------------
    def _spawn(self, project_id: uuid.UUID, connection_id: uuid.UUID, exclude: list[str], *, resume: bool) -> None:
        if self._closed:
            raise DriveImportRunnerClosedError
        if connection_id in self._tasks:
            return
        task = asyncio.create_task(
            self._run(project_id, connection_id, exclude, resume=resume), name=f"drive-import-{connection_id}"
        )
        self._tasks[connection_id] = task

        def forget(done: asyncio.Task[None]) -> None:
            if self._tasks.get(connection_id) is done:
                del self._tasks[connection_id]

        task.add_done_callback(forget)

    async def _run(self, project_id: uuid.UUID, connection_id: uuid.UUID, exclude: list[str], *, resume: bool) -> None:
        with Contained() as ran:
            await self._import(project_id, connection_id, exclude, resume=resume)
        if not ran.failed:
            return
        log_event(
            logger,
            WARNING,
            "api.drive_import.run_failed",
            project_id=str(project_id),
            connection_id=str(connection_id),
            error_type=ran.error_type,
        )
        with Contained() as settled:  # a failure here leaves the source to the clock (12 h)
            await self._db(
                self._importer.drive_fail_import, FailImportInput(project_id=project_id, connection_id=connection_id)
            )
        if settled.failed:
            log_event(
                logger,
                WARNING,
                "api.drive_import.settle_failed",
                project_id=str(project_id),
                connection_id=str(connection_id),
                error_type=settled.error_type,
            )

    async def _import(
        self, project_id: uuid.UUID, connection_id: uuid.UUID, exclude: list[str], *, resume: bool
    ) -> None:
        deadlines = await self._db(self._deadline, (project_id, connection_id))
        if deadlines is None:
            return  # the source is gone
        soft, hard = deadlines
        limit = asyncio.timeout_at(hard)
        try:
            async with limit:
                await self._work(_Import(project_id, connection_id, soft), exclude, resume=resume)
        except TimeoutError:
            if limit.expired():  # the hard deadline: the files and waits in flight were cancelled and have ended
                raise DeadlineExceededError from None
            raise

    async def _work(self, run: _Import, exclude: list[str], *, resume: bool) -> None:
        project_id, connection_id = run.project_id, run.connection_id
        started = time.time()
        if not resume:
            listed = await self._step(
                self._importer.drive_list,
                DriveImportInput(project_id=project_id, connection_id=connection_id, exclude=exclude),
                attempts=LIST_ATTEMPTS,
                interval=LIST_RETRY_SECONDS,
                limit=LIST_TIMEOUT,
            )
            if listed.outcome != "listed":
                return  # stopped, or the failure is recorded
        request = BatchRequest(project_id=project_id, connection_id=connection_id)
        while True:
            run.check_deadline()
            batch = await self._db(self._importer.drive_next_batch, request)
            if batch.stop:
                return
            if batch.pending == 0:
                break
            results = await asyncio.gather(*(self._file(run, item) for item in batch.items), return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException):
                    raise result
        await self._db(
            self._importer.drive_complete,
            CompleteInput(project_id=project_id, connection_id=connection_id, started_epoch=started),
        )

    async def _deadline(self, key: tuple[uuid.UUID, uuid.UUID]) -> tuple[float, float] | None:
        """The soft and the hard deadline as times of this loop's clock, from the source's ``created_at`` and the
        database clock (a resumed import keeps them); ``None`` when the source is gone."""

        project_id, connection_id = key
        async with self._transaction() as session:
            connection = await sources_db.get_connection(session, project_id, connection_id)
            now = await imports_db.database_now(session)
        if connection is None:
            return None
        base = _monotonic()
        return (
            base + (connection.created_at + SOFT_DEADLINE - now).total_seconds(),
            base + (connection.created_at + HARD_DEADLINE - now).total_seconds(),
        )

    # -- one file --------------------------------------------------------------------
    async def _file(self, run: _Import, item: BatchItem) -> None:
        job = ImportItemInput(
            project_id=run.project_id, connection_id=run.connection_id, item_id=item.item_id, kind=item.kind
        )
        async with run.items, self._files:  # a file that waited past the soft deadline is not started
            run.check_deadline()
            result = await self._import_item(job)
        if result is None:  # every attempt raised or ran too long
            step = "read" if item.kind == "google" else "download"
            await self._finish(job, "error", reason="unknown_error", step=step)
            return
        if result.action == "done":
            return
        document_id = result.document_id
        if document_id is None:  # never sent by the importer with ``parse`` or ``wait``
            await self._finish(job, "error", reason="unknown_error", step="download")
            return
        if result.action == "wait":
            await self._wait_and_finish(job, document_id)
            return
        async with run.parses:
            run.check_deadline()
            with Contained() as parse:
                await self._start_parse(run.project_id, document_id)
            if parse.failed:
                log_event(
                    logger,
                    WARNING,
                    "api.drive_import.parse_start_failed",
                    connection_id=str(run.connection_id),
                    document_id=str(document_id),
                    error_type=parse.error_type,
                )
                # The finish step marks the own document ``failed`` while it is still ``processing``.
                await self._finish(job, "error", document_id=document_id, reason="parse_failed", step="parse")
                return
            await self._wait_and_finish(job, document_id)

    async def _import_item(self, job: ImportItemInput) -> ImportItemResult | None:
        """The file's attempts: ``None`` when every one raised (the last one records a known failure itself)."""

        for attempt in range(1, ITEM_MAX_ATTEMPTS + 1):
            with Contained() as tried:
                async with asyncio.timeout(ITEM_ATTEMPT_TIMEOUT):
                    result: ImportItemResult = await self._importer.drive_import_item(job, attempt=attempt)
                    return result
            log_event(
                logger,
                INFO if attempt < ITEM_MAX_ATTEMPTS else WARNING,
                "api.drive_import.item_attempt_failed",
                connection_id=str(job.connection_id),
                item_id=str(job.item_id),
                attempt=attempt,
                error_type=tried.error_type,
            )
            if attempt < ITEM_MAX_ATTEMPTS:
                await self._sleep(ITEM_RETRY_SECONDS * 2 ** (attempt - 1))
        return None

    async def _wait_and_finish(self, job: ImportItemInput, document_id: uuid.UUID) -> None:
        """The file is pending until its document is final (its own parse, or a twin's)."""

        with Contained() as wait:
            waited = await self._step(
                self._importer.drive_wait_document,
                WaitDocumentInput(project_id=job.project_id, document_id=document_id),
                attempts=DB_ATTEMPTS,
                interval=DB_RETRY_SECONDS,
                limit=WAIT_STEP_TIMEOUT,
            )
        if wait.failed:
            await self._finish(job, "error", reason="parse_failed", step="parse")
        elif waited.status == "parsed":
            await self._finish(job, "processed", document_id=document_id)
        else:
            await self._finish(job, "error", document_id=document_id, reason="parse_failed", step="parse")

    async def _finish(
        self,
        job: ImportItemInput,
        state: Literal["processed", "error"],
        *,
        document_id: uuid.UUID | None = None,
        reason: str | None = None,
        step: str | None = None,
    ) -> None:
        await self._db(
            self._importer.drive_finish_item,
            FinishItemInput(
                project_id=job.project_id,
                connection_id=job.connection_id,
                item_id=job.item_id,
                state=state,
                document_id=document_id,
                reason=reason,
                step=step,
            ),
        )

    # -- attempts --------------------------------------------------------------------
    async def _db[I, R](self, call: Callable[[I], Awaitable[R]], data: I) -> R:
        return await self._step(call, data, attempts=DB_ATTEMPTS, interval=DB_RETRY_SECONDS, limit=DB_TIMEOUT)

    async def _step[I, R](
        self, call: Callable[[I], Awaitable[R]], data: I, *, attempts: int, interval: float, limit: float
    ) -> R:
        """``call(data)``, tried ``attempts`` times ``interval`` apart, each within ``limit`` seconds; the last error is
        raised (its class is logged, never its text)."""

        for attempt in range(1, attempts + 1):
            with Contained() as tried:
                async with asyncio.timeout(limit):
                    return await call(data)
            if attempt == attempts and tried.error is not None:
                raise tried.error
            await self._sleep(interval)
        raise AssertionError("unreachable")
