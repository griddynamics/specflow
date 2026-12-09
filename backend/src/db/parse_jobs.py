"""The parse queue in PostgreSQL (``parse_jobs``, migration ``0017_parse_jobs``).

One row per document whose parse is open. The api queues it (``enqueue``); the parser process (``specflow worker``)
takes the oldest job nobody holds (``claim``: one statement, ``FOR UPDATE SKIP LOCKED``, so two parsers never get the
same job), holds it with a lease it extends while it parses (``extend``), and deletes the row when the parse ends
(``complete``) or puts it back for another attempt after ``RETRY_DELAY`` (``release``). A parser that is stopped
while it parses gives the job back without counting the attempt (``refund``). A parser that dies stops
extending: its lease runs out and the next claim takes the job again as the next attempt. A job whose last attempt's
lease ran out is taken off the queue by ``reap`` (the parser then fails its document).

``extend``, ``complete``, ``release`` and ``refund`` name the attempt: a parser whose lease was lost (another attempt
claimed the job, or it was reaped) changes nothing and gets ``False``. Every time comparison uses the database clock
(``now()``). The caller owns the session and its transaction.

``sweep_originals`` is the net under "no file is kept": it deletes the bytes no open parse needs.

``keep_waiting_fresh`` (the parser, once per sweep interval) touches the documents of the queue, so a document reads
stale (``db.sources.UPLOAD_STALE_AFTER``) only when it has no job or no parser has been alive that long, never because
it waited behind other files. ``enqueue_waiting`` (the api, at start) queues the waiting documents whose bytes are
stored but whose job was never written (the api stopped between the document and its ``enqueue``).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Final

from sqlalchemy import ColumnElement, delete, exists, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from db.models import Document, ParseJobRow, PendingOriginal
from db.sources import UPLOAD_STALE_AFTER

LEASE: Final = timedelta(seconds=60)  # a parser that did not extend for this long is gone
HEARTBEAT_SECONDS: Final = 20.0
MAX_ATTEMPTS: Final = 2  # a timed-out attempt restarts at page 1: two keep one retry for a crashed parser
ATTEMPT_LIMIT: Final = timedelta(minutes=120)  # the lease is not extended past this; one 500-page parse is ~29 min
RETRY_DELAY: Final = timedelta(seconds=5)
ORPHAN_AFTER: Final = timedelta(minutes=15)  # bytes younger than this may still be about to get their document row
FRESH_AFTER: Final = timedelta(minutes=30)  # a queued document not updated for this long is touched by the parser
WAITING: Final = ("uploaded", "processing")  # the document statuses whose bytes a parse still needs


@dataclass(frozen=True)
class ParseJob:
    """One claimed attempt of a document's parse."""

    document_id: uuid.UUID
    project_id: uuid.UUID
    attempt: int


def _this_attempt(job: ParseJob) -> ColumnElement[bool]:
    return (ParseJobRow.document_id == job.document_id) & (ParseJobRow.attempts == job.attempt)


async def enqueue(session: AsyncSession, project_id: uuid.UUID, document_id: uuid.UUID) -> bool:
    """Queue the document's parse; ``False`` when its job exists already (queued or running)."""

    statement = (
        pg_insert(ParseJobRow)
        .values(document_id=document_id, project_id=project_id)
        .on_conflict_do_nothing(index_elements=[ParseJobRow.document_id])
        .returning(ParseJobRow.document_id)
    )
    return (await session.scalar(statement)) is not None


async def enqueue_waiting(session: AsyncSession) -> int:
    """Queue every document in ``uploaded`` or ``processing`` that has no job and whose bytes are stored (one
    statement, ``ON CONFLICT DO NOTHING``); returns how many were queued."""

    has_job = exists().where(ParseJobRow.document_id == Document.id)
    stored = exists().where(PendingOriginal.key == Document.original_key)
    waiting = select(Document.id, Document.project_id).where(Document.status.in_(WAITING), ~has_job, stored)
    statement = (
        pg_insert(ParseJobRow)
        .from_select([ParseJobRow.document_id, ParseJobRow.project_id], waiting)
        .on_conflict_do_nothing(index_elements=[ParseJobRow.document_id])
        .returning(ParseJobRow.document_id)
    )
    return len((await session.scalars(statement)).all())


async def keep_waiting_fresh(session: AsyncSession, *, older_than: timedelta = FRESH_AFTER) -> int:
    """Set ``updated_at`` to now on every document in ``uploaded`` or ``processing`` that has a job and was not updated
    within ``older_than``; returns how many."""

    has_job = exists().where(ParseJobRow.document_id == Document.id)
    statement = (
        update(Document)
        .where(Document.status.in_(WAITING), Document.updated_at < func.now() - older_than, has_job)
        .values(updated_at=func.now())
        .returning(Document.id)
        .execution_options(synchronize_session=False)
    )
    return len((await session.scalars(statement)).all())


async def claim(
    session: AsyncSession, *, lease: timedelta = LEASE, max_attempts: int = MAX_ATTEMPTS
) -> ParseJob | None:
    """Take the oldest job that nobody holds and has attempts left, as its next attempt; ``None`` when there is none.

    One statement: the row is locked with ``SKIP LOCKED``, so a concurrent claim takes another job or none.
    """

    oldest = (
        select(ParseJobRow.document_id)
        .where(
            or_(ParseJobRow.leased_until.is_(None), ParseJobRow.leased_until < func.now()),
            ParseJobRow.attempts < max_attempts,
        )
        .order_by(ParseJobRow.created_at)
        .limit(1)
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )
    statement = (
        update(ParseJobRow)
        .where(ParseJobRow.document_id == oldest)
        .values(
            attempts=ParseJobRow.attempts + 1,
            leased_until=func.now() + lease,
            pages_done=None,
            pages_total=None,
        )
        .returning(ParseJobRow.document_id, ParseJobRow.project_id, ParseJobRow.attempts)
    )
    row = (await session.execute(statement)).one_or_none()
    return None if row is None else ParseJob(document_id=row[0], project_id=row[1], attempt=row[2])


async def extend(
    session: AsyncSession,
    job: ParseJob,
    *,
    lease: timedelta = LEASE,
    pages_done: int | None = None,
    pages_total: int | None = None,
) -> bool:
    """Renew the lease of this attempt from now, with the pages done and total when known; ``False``: the lease is
    lost (another attempt holds the job, or it is gone)."""

    values: dict[str, object] = {"leased_until": func.now() + lease}
    if pages_done is not None:
        values["pages_done"] = pages_done
    if pages_total is not None:
        values["pages_total"] = pages_total
    statement = update(ParseJobRow).where(_this_attempt(job)).values(**values).returning(ParseJobRow.document_id)
    return (await session.scalar(statement)) is not None


async def complete(session: AsyncSession, job: ParseJob) -> bool:
    """Delete the job of this attempt (the parse ended); ``False``: the lease is lost and nothing was deleted."""

    statement = delete(ParseJobRow).where(_this_attempt(job)).returning(ParseJobRow.document_id)
    return (await session.scalar(statement)) is not None


async def release(session: AsyncSession, job: ParseJob, *, delay: timedelta = RETRY_DELAY) -> bool:
    """Put the job back for its next attempt, claimable after ``delay``; ``False``: the lease is lost."""

    statement = (
        update(ParseJobRow)
        .where(_this_attempt(job))
        .values(leased_until=func.now() + delay)
        .returning(ParseJobRow.document_id)
    )
    return (await session.scalar(statement)) is not None


async def refund(session: AsyncSession, job: ParseJob) -> bool:
    """Give the job back as if this attempt was never claimed (the parser was stopped, the parse did not fail): the
    attempt is not counted, the job is claimable at once and its progress is cleared; ``False``: the lease is lost."""

    statement = (
        update(ParseJobRow)
        .where(_this_attempt(job))
        .values(attempts=ParseJobRow.attempts - 1, leased_until=None, pages_done=None, pages_total=None)
        .returning(ParseJobRow.document_id)
    )
    return (await session.scalar(statement)) is not None


async def reap(session: AsyncSession, *, max_attempts: int = MAX_ATTEMPTS) -> list[ParseJob]:
    """Delete and return the jobs whose last attempt's lease ran out: no attempt is left and nobody holds them."""

    statement = (
        delete(ParseJobRow)
        .where(ParseJobRow.attempts >= max_attempts, ParseJobRow.leased_until < func.now())
        .returning(ParseJobRow.document_id, ParseJobRow.project_id, ParseJobRow.attempts)
    )
    rows = (await session.execute(statement)).all()
    return [ParseJob(document_id=row[0], project_id=row[1], attempt=row[2]) for row in rows]


async def sweep_originals(session: AsyncSession, *, older_than: timedelta = ORPHAN_AFTER) -> int:
    """Delete the stored bytes no open parse needs; returns how many files went.

    A file goes when it is older than ``older_than`` and its key is not the ``original_key`` of a document in
    ``uploaded`` or ``processing`` that either has a parse job or was updated within ``UPLOAD_STALE_AFTER``. That
    removes what a crash between a write and its document row, a failed delete, a restart or a removal left, and the
    bytes of a document stuck without a job (the api stopped between its status and its enqueue), which the product
    already reads as failed after ``UPLOAD_STALE_AFTER`` and lets be uploaded again. It goes by the documents' keys, not
    by a key prefix, so a document read again from another upload (whose key names another document id) keeps its
    bytes while it waits.
    """

    has_job = exists().where(ParseJobRow.document_id == Document.id)
    recent = Document.updated_at >= func.now() - UPLOAD_STALE_AFTER
    needed = exists().where(
        Document.original_key == PendingOriginal.key, Document.status.in_(WAITING), or_(has_job, recent)
    )
    statement = (
        delete(PendingOriginal)
        .where(PendingOriginal.created_at < func.now() - older_than, ~needed)
        .returning(PendingOriginal.key)
    )
    return len((await session.scalars(statement)).all())
