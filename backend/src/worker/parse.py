"""One parse job: the original from storage -> Markdown -> the document ``parsed`` (or ``failed``) -> the bytes go.

``ParseWorker.run_one(job)`` runs a claimed attempt (``db.parse_jobs``) to its end and never raises (a cancellation
excepted):

- The document row is gone: the job is completed, nothing else. A document that is ``parsed`` already and whose bytes
  are gone (a job queued again after its parse) is completed too, without a second parse.
- While the conversion runs, a heartbeat task extends the lease every ``HEARTBEAT_SECONDS`` with the pages done and
  total, and stops extending after ``ATTEMPT_LIMIT``: the lease then runs out and the next claim takes the job as the
  next attempt. A ``False`` from ``extend`` means another attempt holds the job: this one writes nothing.
- The conversion runs in the executor (one thread; the loop claims the next job only when this one ended).
- Success: one transaction completes the job and stores the Markdown (NUL characters removed: Postgres text cannot
  hold them). An expected failure (``FAILURE_CODES``, a missing original) completes the job and fails the document
  with its fixed code; it is not tried again. When ``complete`` finds the lease lost, nothing is written.
- Any other error: an attempt below ``MAX_ATTEMPTS`` releases the job for another attempt after ``RETRY_DELAY``; the
  last one completes it and fails the document with ``internal_error``.
- No file is kept: the bytes are deleted whenever the parse ends for good, and kept only for another attempt. A failed
  delete is logged and left to ``parse_jobs.sweep_originals``.

``ParseWorker.reap()`` fails the documents of the jobs whose last attempt's lease ran out (``internal_error``),
deletes their bytes; ``ParseWorker.sweep()`` deletes the bytes no open parse needs and ``ParseWorker.keep_fresh()``
touches the documents of the queue (``parse_jobs.keep_waiting_fresh``; the loop runs both once a minute).

Logs and rows carry ids, numbers, fixed codes and exception class names only: never a file name, a path, Markdown or
an exception message.
"""

from __future__ import annotations

import asyncio
import tempfile
import time
import uuid
from collections.abc import Sequence
from concurrent.futures import Executor
from contextlib import suppress
from functools import partial
from pathlib import Path
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from db import parse_jobs, repositories
from db.parse_jobs import ATTEMPT_LIMIT, HEARTBEAT_SECONDS, MAX_ATTEMPTS, ParseJob
from db.pending_originals import ObjectNotFoundError, ObjectStore
from file_parsers.convert import PARSE_TEMP_PREFIX, ParsedMarkdown, PdfParseError
from file_parsers.engines.port import UnsupportedFormatError
from file_parsers.limits import DocumentParseFailedError, DocumentTooLargeError
from logger.containment import Contain
from logger.logger import ERROR, INFO, WARNING, get_logger, log_event
from worker import diagnostics  # TEMPORARY (freeze investigation)
from worker.conversion import ParseFunction, Progress, convert, local_name

logger = get_logger("worker.parse")

ACTIVITY: Final = "parse_document"  # the name the diagnostics report the running job under
PARSED: Final = "parsed"
INTERNAL_ERROR: Final = "internal_error"
ORIGINAL_NOT_FOUND: Final = "original_not_found"
#: Conversion exception -> the fixed code stored on the document. An unsupported media type is a
#: ``document_parse_failed`` until every accepted format has a path.
FAILURE_CODES: Final[dict[type[Exception], str]] = {
    PdfParseError: "pdf_parse_failed",
    DocumentTooLargeError: "document_too_large",
    DocumentParseFailedError: "document_parse_failed",
    UnsupportedFormatError: "document_parse_failed",
}
_EXPECTED: Final = tuple(FAILURE_CODES)


class _RejectedError(Exception):
    """An expected failure: the document fails with ``code`` and the job is not tried again."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class _Attempt:
    """What one run of a job knows: the id of its stored file once the document is read, and whether its lease was
    lost."""

    def __init__(self, job: ParseJob) -> None:
        self.job = job
        self.key: uuid.UUID | None = None
        self.lease_lost = False


class ParseWorker:
    """Runs claimed parse jobs on one session factory, object store and conversion executor."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        store: ObjectStore,
        executor: Executor,
        *,
        parse: ParseFunction = convert,
        heartbeat_interval: float = HEARTBEAT_SECONDS,
    ) -> None:
        self._sessions = session_factory
        self._store = store
        self._executor = executor
        self._parse = parse
        self._heartbeat_interval = heartbeat_interval

    async def claim(self) -> ParseJob | None:
        """The next job of the queue as this process's attempt, or ``None``."""

        async with self._sessions() as session, session.begin():
            return await parse_jobs.claim(session)

    async def run_one(self, job: ParseJob) -> None:
        """Run the attempt to its end; never raises except on cancellation."""

        attempt = _Attempt(job)
        # TEMPORARY (freeze investigation): the running job and its stage, for the diagnostics thread.
        diagnostics.set_activity(activity=ACTIVITY, document_id=str(job.document_id), attempt=job.attempt, stage="load")
        if job.attempt > 1:
            log_event(
                logger,
                WARNING,
                "document.parse.previous_attempt",
                document_id=str(job.document_id),
                attempt=job.attempt,
            )
        try:
            with Contain() as contained:
                await self._run(attempt)
            if contained.error is not None:
                await self._unexpected(attempt, contained.error_type)
        finally:
            diagnostics.clear_activity()

    async def refund(self, job: ParseJob) -> bool:
        """Give the job back without counting the attempt (``parse_jobs.refund``); the document stays ``processing``
        and its bytes stay. ``False``: the lease is lost."""

        async with self._sessions() as session, session.begin():
            return await parse_jobs.refund(session, job)

    async def reap(self) -> int:
        """Fail the documents of the jobs no attempt is left for and delete their bytes; returns how many."""

        stored: list[tuple[uuid.UUID, ParseJob]] = []
        async with self._sessions() as session, session.begin():
            reaped = await parse_jobs.reap(session)
            for job in reaped:
                row = await repositories.get_document(session, job.project_id, job.document_id)
                if row is not None:
                    stored.append((row.id, job))
                await repositories.mark_failed(session, job.project_id, job.document_id, INTERNAL_ERROR)
        for job in reaped:
            log_event(
                logger,
                ERROR,
                "document.parse.failed",
                project_id=str(job.project_id),
                document_id=str(job.document_id),
                error_code=INTERNAL_ERROR,
                reason="lease_expired",
                attempt=job.attempt,
            )
        await self._discard(stored)
        return len(reaped)

    async def sweep(self) -> int:
        """Delete the stored bytes no open parse needs (``parse_jobs.sweep_originals``); returns how many files went."""

        async with self._sessions() as session, session.begin():
            swept = await parse_jobs.sweep_originals(session)
        if swept:
            log_event(logger, INFO, "document.original.swept", count=swept)
        return swept

    async def keep_fresh(self) -> int:
        """Touch the queued documents not updated for ``parse_jobs.FRESH_AFTER``; returns how many."""

        async with self._sessions() as session, session.begin():
            return await parse_jobs.keep_waiting_fresh(session)

    # -- one attempt -----------------------------------------------------------------------------------------------
    async def _run(self, attempt: _Attempt) -> None:
        job = attempt.job
        async with self._sessions() as session:
            row = await repositories.get_document(session, job.project_id, job.document_id)
        if row is None:  # removed: its job went with it, or goes now
            await self._end(attempt)
            return
        attempt.key, media_type = row.id, row.media_type
        if row.status == PARSED and not await self._store.exists(row.id):
            await self._end(attempt)  # parsed already and its bytes are gone: nothing to do
            return
        progress = Progress()
        heartbeat = asyncio.create_task(self._heartbeat(attempt, progress))
        try:
            try:
                with tempfile.TemporaryDirectory(prefix=PARSE_TEMP_PREFIX) as tmp:
                    path = Path(tmp) / local_name(media_type)
                    parsed = await self._download_and_parse(attempt, path, media_type, progress)
            finally:
                heartbeat.cancel()
                with suppress(asyncio.CancelledError):
                    await heartbeat
        except _RejectedError as rejected:
            await self._end(attempt, failed=rejected.code)
            return
        markdown = parsed.markdown.replace("\x00", "")  # Postgres text cannot hold NUL
        diagnostics.set_stage("store")
        await self._end(attempt, markdown=markdown, parser=parsed.parser)

    async def _download_and_parse(
        self, attempt: _Attempt, path: Path, media_type: str, progress: Progress
    ) -> ParsedMarkdown:
        job = attempt.job
        diagnostics.set_stage("download")
        try:
            await self._store.download_to_path(job.document_id, path)
        except ObjectNotFoundError:
            raise _RejectedError(ORIGINAL_NOT_FOUND) from None
        size_bytes = await asyncio.to_thread(_size_or_none, path)
        log_event(
            logger,
            INFO,
            "document.parse.started",
            document_id=str(job.document_id),
            attempt=job.attempt,
            media_type=media_type,
            size_bytes=size_bytes,
            rss_mb=diagnostics.rss_mb(),
        )
        diagnostics.set_stage("parse")
        started = time.monotonic()
        document_id = str(job.document_id)

        def on_progress(done: int, total: int) -> None:
            # One line per finished range, from the parse thread; numbers only (the engine logs pdf.range.done).
            took = progress.update(done, total)
            log_event(
                logger,
                INFO,
                "document.parse.progress",
                document_id=document_id,
                pages_done=done,
                pages_total=total,
                duration_ms=round(took * 1000),
            )

        progress.begin()
        try:
            run = partial(self._parse, path, media_type, on_progress)
            return await asyncio.get_running_loop().run_in_executor(self._executor, run)
        except _EXPECTED as error:
            code = next(code for kind, code in FAILURE_CODES.items() if isinstance(error, kind))
            log_event(
                logger,
                WARNING,
                "document.parse.rejected",
                document_id=document_id,
                error_code=code,
                error_type=type(error).__name__,
                media_type=media_type,
                cause_type=type(error.__cause__).__name__ if error.__cause__ else None,
                parse_s=round(time.monotonic() - started, 1),
            )
            raise _RejectedError(code) from None

    async def _heartbeat(self, attempt: _Attempt, progress: Progress) -> None:
        """Extend the lease with the pages done and total until ``ATTEMPT_LIMIT``; a failed extend is retried."""

        deadline = time.monotonic() + ATTEMPT_LIMIT.total_seconds()
        while True:
            await asyncio.sleep(self._heartbeat_interval)
            if time.monotonic() >= deadline:
                log_event(
                    logger,
                    WARNING,
                    "document.parse.attempt_limit",
                    document_id=str(attempt.job.document_id),
                    attempt=attempt.job.attempt,
                )
                return  # the lease runs out; the next claim takes the job as the next attempt
            pages_done, pages_total = progress.snapshot()
            with Contain() as contained:
                async with self._sessions() as session, session.begin():
                    held = await parse_jobs.extend(session, attempt.job, pages_done=pages_done, pages_total=pages_total)
                if not held:  # another attempt holds the job, or it is gone: this one writes nothing
                    attempt.lease_lost = True
                    return
            if contained.error is not None:
                log_event(
                    logger,
                    WARNING,
                    "document.parse.extend_failed",
                    document_id=str(attempt.job.document_id),
                    error_type=contained.error_type,
                )

    # -- endings ---------------------------------------------------------------------------------------------------
    async def _end(
        self,
        attempt: _Attempt,
        *,
        markdown: str | None = None,
        parser: str | None = None,
        failed: str | None = None,
    ) -> None:
        """Complete the job and write the outcome in one transaction, then delete the bytes. With no outcome (the row
        is gone, or parsed already) only the job is completed."""

        job = attempt.job
        if attempt.lease_lost:
            self._log_lease_lost(job)
            return
        found = True
        async with self._sessions() as session, session.begin():
            # complete() goes first: a lost lease deleted no row, so the transaction ends having written nothing.
            held = await parse_jobs.complete(session, job)
            if held and markdown is not None and parser is not None:
                found = await repositories.mark_parsed(session, job.project_id, job.document_id, markdown, parser)
            elif held and failed is not None:
                found = await repositories.mark_failed(session, job.project_id, job.document_id, failed)
        if not held:
            self._log_lease_lost(job)
            return
        await self._discard([(attempt.key, job)] if attempt.key is not None else [])
        self._log_outcome(job, markdown=markdown, failed=failed, found=found)

    async def _unexpected(self, attempt: _Attempt, error_type: str | None) -> None:
        """An error no code names: another attempt while one is left, else the document fails with internal_error."""

        job = attempt.job
        log_event(
            logger,
            ERROR,
            "document.parse.attempt_failed",
            document_id=str(job.document_id),
            attempt=job.attempt,
            error_type=error_type,
        )
        with Contain() as contained:
            if attempt.lease_lost:
                self._log_lease_lost(job)
            elif job.attempt < MAX_ATTEMPTS:
                async with self._sessions() as session, session.begin():
                    released = await parse_jobs.release(session, job)
                if not released:
                    self._log_lease_lost(job)
            else:
                await self._end(attempt, failed=INTERNAL_ERROR)
        if contained.error is not None:
            # The database is out of reach too: the lease runs out and the next claim (or the reap) ends the job.
            log_event(
                logger,
                ERROR,
                "document.parse.end_failed",
                document_id=str(job.document_id),
                attempt=job.attempt,
                error_type=contained.error_type,
            )

    async def _discard(self, stored: Sequence[tuple[uuid.UUID, ParseJob]]) -> None:
        """The parse ended: its bytes go (no file is kept). A failed delete is logged and left to the sweep."""

        for key, job in stored:
            with Contain() as contained:
                await self._store.delete(key)
            if contained.error is not None:
                log_event(
                    logger,
                    WARNING,
                    "document.original.delete_failed",
                    project_id=str(job.project_id),
                    document_id=str(job.document_id),
                    error_type=contained.error_type,
                )

    def _log_lease_lost(self, job: ParseJob) -> None:
        log_event(
            logger,
            WARNING,
            "document.parse.lease_lost",
            document_id=str(job.document_id),
            attempt=job.attempt,
        )

    def _log_outcome(self, job: ParseJob, *, markdown: str | None, failed: str | None, found: bool) -> None:
        fields: dict[str, Any] = {
            "project_id": str(job.project_id),
            "document_id": str(job.document_id),
            "attempt": job.attempt,
        }
        if not found or (markdown is None and failed is None):
            log_event(logger, INFO, "document.parse.ended", reason="document_gone_or_parsed", **fields)
        elif markdown is not None:
            log_event(
                logger,
                INFO,
                "document.parse.completed",
                markdown_chars=len(markdown),
                duration_s=diagnostics.activity_view().get("elapsed_s"),
                rss_mb=diagnostics.rss_mb(),
                **fields,
            )
        else:
            # Expected domain failures are WARNING; only internal_error is ERROR.
            log_event(
                logger,
                ERROR if failed == INTERNAL_ERROR else WARNING,
                "document.parse.failed",
                error_code=failed,
                **fields,
            )


def _size_or_none(path: Path) -> int | None:
    return path.stat().st_size if path.exists() else None
