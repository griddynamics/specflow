"""Tier 2: the parse queue (``db.parse_jobs``, revision 0017) on a migrated scratch database.

No test sleeps: an expired lease is a lease of ``timedelta(seconds=-1)``. ``SPECFLOW_TEST_POSTGRES=1``; see
specflow_db_live_support.
"""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from api.runtime import queue_parse
from db import parse_jobs
from db import repositories as repo
from db.models import Document, ParseJobRow, PendingOriginal
from db.parse_jobs import ParseJob
from db.pending_originals import PostgresObjectStore
from db.session import build_engine, build_session_factory
from db.sources import DocumentFile
from file_parsers.convert import ParsedMarkdown, PdfParseError
from parser.parse import ParseWorker
from settings import DatabaseSettings
from specflow_live import requires_live
from specflow_sources_write_support import wait_until_blocked

pytestmark = requires_live("POSTGRES")

EXPIRED = timedelta(seconds=-1)
OLD = timedelta(minutes=20)


@pytest_asyncio.fixture
async def engine(migrated_database: DatabaseSettings) -> AsyncIterator[AsyncEngine]:
    engine = build_engine(migrated_database)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
def sessions(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return build_session_factory(engine)


@pytest.fixture
def store(engine: AsyncEngine) -> PostgresObjectStore:
    return PostgresObjectStore(engine)


@pytest_asyncio.fixture
async def project_id(sessions) -> uuid.UUID:
    async with sessions() as session, session.begin():
        user = await repo.upsert_user(session, _Principal(f"sub-{uuid.uuid4()}"))
        project = await repo.create_project(session, user.id, "Queue")
    return project.id


class _Principal:
    def __init__(self, subject: str) -> None:
        self.subject, self.email, self.name = subject, f"{subject}@x.org", None


async def add_document(sessions, project_id: uuid.UUID, *, status: str = "processing") -> uuid.UUID:
    did = uuid.uuid4()
    async with sessions() as session, session.begin():
        await repo.insert_document(
            session,
            file=DocumentFile(
                document_id=did,
                content_hash=hashlib.sha256(did.bytes).hexdigest(),
                filename="a.pdf",
                size_bytes=3,
            ),
            project_id=project_id,
            uploaded_by=None,
        )
        await session.execute(update(Document).where(Document.id == did).values(status=status))
    return did


async def queued(sessions, project_id: uuid.UUID, *, documents: int = 1) -> list[uuid.UUID]:
    ids = [await add_document(sessions, project_id) for _ in range(documents)]
    for did in ids:
        async with sessions() as session, session.begin():
            assert await parse_jobs.enqueue(session, project_id, did) is True
    return ids


async def claim(sessions, **options) -> ParseJob | None:
    async with sessions() as session, session.begin():
        return await parse_jobs.claim(session, **options)


async def call(sessions, function, *args, **options):
    async with sessions() as session, session.begin():
        return await function(session, *args, **options)


async def job_rows(sessions) -> list[ParseJobRow]:
    async with sessions() as session:
        return list((await session.scalars(select(ParseJobRow))).all())


async def put(store: PostgresObjectStore, key: uuid.UUID, data: bytes = b"%PDF") -> None:
    writer = await store.open_writer(key, content_type="application/pdf")
    await writer.write(data)
    await writer.close()


async def age(sessions, key: uuid.UUID, by: timedelta) -> None:
    async with sessions() as session, session.begin():
        await session.execute(
            update(PendingOriginal).where(PendingOriginal.document_id == key).values(created_at=func.now() - by)
        )


async def held_keys(sessions) -> set[uuid.UUID]:
    async with sessions() as session:
        return set((await session.scalars(select(PendingOriginal.document_id))).all())


# ------------------------------------------------------------------------------------------------------------- queue
async def test_a_document_is_queued_once(sessions, project_id):
    did = await add_document(sessions, project_id)

    assert await call(sessions, parse_jobs.enqueue, project_id, did) is True
    assert await call(sessions, parse_jobs.enqueue, project_id, did) is False

    rows = await job_rows(sessions)
    assert [(row.document_id, row.project_id, row.attempts, row.leased_until) for row in rows] == [
        (did, project_id, 0, None)
    ]


async def test_two_claims_never_get_the_same_job(sessions, project_id):
    await queued(sessions, project_id, documents=2)
    first_claimed = asyncio.Event()
    release = asyncio.Event()

    async def hold_first() -> ParseJob | None:
        async with sessions() as session, session.begin():
            job = await parse_jobs.claim(session)
            first_claimed.set()
            await release.wait()  # the row lock is held until this transaction ends
            return job

    holder = asyncio.create_task(hold_first())
    await first_claimed.wait()
    second = await claim(sessions)
    release.set()
    first = await holder

    assert first is not None and second is not None
    assert first.document_id != second.document_id


async def test_with_one_job_a_second_claim_inside_an_open_claim_gets_none(sessions, project_id):
    await queued(sessions, project_id)
    first_claimed = asyncio.Event()
    release = asyncio.Event()

    async def hold_first() -> ParseJob | None:
        async with sessions() as session, session.begin():
            job = await parse_jobs.claim(session)
            first_claimed.set()
            await release.wait()
            return job

    holder = asyncio.create_task(hold_first())
    await first_claimed.wait()
    second = await claim(sessions)
    release.set()

    assert (await holder) is not None
    assert second is None


async def test_a_leased_job_is_not_claimed(sessions, project_id):
    (did,) = await queued(sessions, project_id)

    job = await claim(sessions)

    assert job == ParseJob(document_id=did, project_id=project_id, attempt=1)
    assert await claim(sessions) is None


async def test_the_oldest_job_is_claimed_first(sessions, project_id):
    first, second = await queued(sessions, project_id, documents=2)
    async with sessions() as session, session.begin():
        await session.execute(
            update(ParseJobRow).where(ParseJobRow.document_id == second).values(created_at=func.now() - OLD)
        )

    assert [(await claim(sessions)).document_id, (await claim(sessions)).document_id] == [second, first]


async def test_an_expired_lease_is_claimed_again_and_the_second_expiry_is_reaped(sessions, project_id):
    (did,) = await queued(sessions, project_id)

    first = await claim(sessions, lease=EXPIRED)
    second = await claim(sessions, lease=EXPIRED)
    third = await claim(sessions)
    reaped = await call(sessions, parse_jobs.reap)

    assert (first.attempt, second.attempt, third) == (1, 2, None)
    assert reaped == [ParseJob(document_id=did, project_id=project_id, attempt=2)]
    assert await job_rows(sessions) == []
    assert await call(sessions, parse_jobs.reap) == []


async def test_a_running_last_attempt_is_not_reaped(sessions, project_id):
    await queued(sessions, project_id)
    await claim(sessions, lease=EXPIRED)
    await claim(sessions)  # attempt 2 holds a live lease

    assert await call(sessions, parse_jobs.reap) == []
    assert len(await job_rows(sessions)) == 1


async def test_a_stale_attempt_cannot_extend(sessions, project_id):
    await queued(sessions, project_id)
    stale = await claim(sessions, lease=EXPIRED)
    current = await claim(sessions)

    assert await call(sessions, parse_jobs.extend, stale) is False
    assert await call(sessions, parse_jobs.extend, current) is True


async def test_an_extended_lease_keeps_the_job_from_a_claim(sessions, project_id):
    await queued(sessions, project_id)
    job = await claim(sessions, lease=EXPIRED)

    assert await call(sessions, parse_jobs.extend, job) is True
    assert await claim(sessions) is None


async def test_a_stale_attempt_cannot_complete(sessions, project_id):
    await queued(sessions, project_id)
    stale = await claim(sessions, lease=EXPIRED)
    current = await claim(sessions)

    assert await call(sessions, parse_jobs.complete, stale) is False
    assert len(await job_rows(sessions)) == 1
    assert await call(sessions, parse_jobs.complete, current) is True
    assert await job_rows(sessions) == []


async def test_progress_is_stored_and_reset_by_the_next_claim(sessions, project_id):
    await queued(sessions, project_id)
    job = await claim(sessions, lease=EXPIRED)

    assert await call(sessions, parse_jobs.extend, job, lease=EXPIRED, pages_done=10, pages_total=40) is True
    (row,) = await job_rows(sessions)
    assert (row.pages_done, row.pages_total) == (10, 40)

    await claim(sessions)
    (row,) = await job_rows(sessions)
    assert (row.attempts, row.pages_done, row.pages_total) == (2, None, None)


async def test_a_released_job_waits_for_its_delay(sessions, project_id):
    await queued(sessions, project_id)
    job = await claim(sessions)

    assert await call(sessions, parse_jobs.release, job, delay=timedelta(hours=1)) is True
    assert await claim(sessions) is None
    assert await call(sessions, parse_jobs.release, job, delay=EXPIRED) is True
    retried = await claim(sessions)

    assert retried is not None and retried.attempt == job.attempt + 1


async def test_a_refunded_job_is_claimed_again_with_the_same_attempt_number(sessions, project_id):
    (did,) = await queued(sessions, project_id)
    job = await claim(sessions)
    assert await call(sessions, parse_jobs.extend, job, pages_done=3, pages_total=9) is True

    assert await call(sessions, parse_jobs.refund, job) is True

    (row,) = await job_rows(sessions)
    assert (row.attempts, row.leased_until, row.pages_done, row.pages_total) == (0, None, None, None)
    assert await claim(sessions) == ParseJob(document_id=did, project_id=project_id, attempt=1)


async def test_a_refund_of_a_lost_attempt_changes_nothing(sessions, project_id):
    await queued(sessions, project_id)
    stale = await claim(sessions, lease=EXPIRED)
    current = await claim(sessions)
    assert await call(sessions, parse_jobs.extend, current, pages_done=2, pages_total=5) is True
    (before,) = await job_rows(sessions)

    assert await call(sessions, parse_jobs.refund, stale) is False

    (after,) = await job_rows(sessions)
    assert (after.attempts, after.leased_until, after.pages_done, after.pages_total) == (
        2,
        before.leased_until,
        2,
        5,
    )


async def test_a_stale_attempt_cannot_release(sessions, project_id):
    await queued(sessions, project_id)
    stale = await claim(sessions, lease=EXPIRED)
    await claim(sessions)

    assert await call(sessions, parse_jobs.release, stale, delay=EXPIRED) is False


async def test_removing_the_document_removes_the_job(sessions, project_id):
    (did,) = await queued(sessions, project_id)

    async with sessions() as session, session.begin():
        await session.delete(await session.get(Document, did))

    assert await job_rows(sessions) == []


# ------------------------------------------------------------------------------------------------------------- sweep
async def test_the_sweep_deletes_bytes_without_an_open_parse(sessions, store, project_id):
    processing = await add_document(sessions, project_id, status="processing")
    parsed = await add_document(sessions, project_id, status="parsed")
    failed = await add_document(sessions, project_id, status="failed")
    keys = {did: did for did in (processing, parsed, failed)}
    orphan_old, orphan_new = uuid.uuid4(), uuid.uuid4()
    for key in [*keys.values(), orphan_old, orphan_new]:
        await put(store, key)
    for key in [*keys.values(), orphan_old]:
        await age(sessions, key, OLD)

    assert await call(sessions, parse_jobs.sweep_originals) == 3
    assert await held_keys(sessions) == {keys[processing], orphan_new}


async def test_the_sweep_keeps_the_file_of_a_waiting_document_until_it_is_removed(sessions, store, project_id):
    waiting = await add_document(sessions, project_id, status="uploaded")
    await put(store, waiting)
    await age(sessions, waiting, OLD)

    assert await call(sessions, parse_jobs.sweep_originals) == 0
    assert await held_keys(sessions) == {waiting}

    async with sessions() as session, session.begin():
        await session.delete(await session.get(Document, waiting))  # removed before its parse
    assert await call(sessions, parse_jobs.sweep_originals) == 1
    assert await held_keys(sessions) == set()


@pytest.mark.parametrize(
    ("with_job", "updated_ago", "kept"),
    [
        (False, timedelta(minutes=300), False),  # stuck without a job past UPLOAD_STALE_AFTER: it reads failed
        (True, timedelta(minutes=300), True),  # its job will still parse it
        (False, timedelta(0), True),  # just set processing: its enqueue may be on the way
    ],
    ids=["no_job_stale", "job_stale", "no_job_fresh"],
)
async def test_the_sweep_keeps_the_bytes_of_a_waiting_document_only_with_a_job_or_a_recent_update(
    *, sessions, store, project_id, with_job, updated_ago, kept
):
    did = await add_document(sessions, project_id, status="processing")
    key = did
    await put(store, key)
    await age(sessions, key, OLD)
    if with_job:
        async with sessions() as session, session.begin():
            assert await parse_jobs.enqueue(session, project_id, did) is True
    async with sessions() as session, session.begin():
        await session.execute(update(Document).where(Document.id == did).values(updated_at=func.now() - updated_ago))

    assert await call(sessions, parse_jobs.sweep_originals) == (0 if kept else 1)
    assert await held_keys(sessions) == ({key} if kept else set())


async def test_the_sweep_keeps_young_bytes_of_any_document(sessions, store, project_id):
    parsed = await add_document(sessions, project_id, status="parsed")
    await put(store, parsed)

    assert await call(sessions, parse_jobs.sweep_originals) == 0
    assert await call(sessions, parse_jobs.sweep_originals, older_than=timedelta(0)) == 1


# --------------------------------------------------------------------------------------------- queue_parse, end to end
class _Runtime:
    """What ``api.runtime.queue_parse`` reads of the api runtime: one session and transaction per call."""

    def __init__(self, sessions) -> None:
        self._sessions = sessions

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[AsyncSession]:
        async with self._sessions() as session, session.begin():
            yield session


async def test_an_uploaded_document_is_parsed_through_the_queue(sessions, store, project_id):
    """``queue_parse`` through the real ``enqueue``, one claim and ``ParseWorker.run_one`` with a fake conversion: the
    document is parsed with the Markdown, its job is gone and none of its bytes are kept."""

    did = await add_document(sessions, project_id, status="processing")
    content = b"%PDF-1.4 read by the fake conversion"
    await put(store, did, content)

    def parse(path: Path, media_type: str, on_progress) -> ParsedMarkdown:
        assert (path.read_bytes(), media_type) == (content, "application/pdf")
        on_progress(1, 1)
        return ParsedMarkdown(markdown="# Parsed", parser="fake@1")

    runtime = _Runtime(sessions)
    assert await queue_parse(runtime, project_id, did) is True
    assert await queue_parse(runtime, project_id, did) is False  # queued already: started once
    job = await claim(sessions)
    assert job == ParseJob(document_id=did, project_id=project_id, attempt=1)
    with ThreadPoolExecutor(max_workers=1) as executor:
        await ParseWorker(sessions, store, executor, parse=parse).run_one(job)

    async with sessions() as session:
        document = await repo.get_document(session, project_id, did)
    assert (document.status, document.markdown, document.parser, document.error) == (
        "parsed",
        "# Parsed",
        "fake@1",
        None,
    )
    assert await job_rows(sessions) == []
    assert await held_keys(sessions) == set()


async def test_a_reaped_job_fails_its_document_and_drops_its_bytes(sessions, store, project_id):
    (did,) = await queued(sessions, project_id)
    key = did
    await put(store, key)
    await claim(sessions, lease=EXPIRED)
    await claim(sessions, lease=EXPIRED)  # the last attempt's worker died

    with ThreadPoolExecutor(max_workers=1) as executor:
        assert await ParseWorker(sessions, store, executor).reap() == 1

    async with sessions() as session:
        document = await repo.get_document(session, project_id, did)
    assert (document.status, document.error) == ("failed", "internal_error")
    assert await job_rows(sessions) == [] and await held_keys(sessions) == set()


# ------------------------------------------------------------------- the delete of an ended parse and a read-again
async def read_again(sessions, store: PostgresObjectStore, did: uuid.UUID, data: bytes) -> None:
    """What ``db.batches`` does for a read-again, on the rows: lock the document, mark it ``processing``, put the new
    upload (streamed under another id) in place of any file the document still has."""

    upload = uuid.uuid4()
    await put(store, upload, data)
    async with sessions() as session, session.begin():
        await session.execute(select(Document.id).where(Document.id == did).with_for_update())
        await session.execute(update(Document).where(Document.id == did).values(status="processing", error=None))
        await session.execute(delete(PendingOriginal).where(PendingOriginal.document_id == did))
        await session.execute(
            update(PendingOriginal).where(PendingOriginal.document_id == upload).values(document_id=did)
        )


async def test_a_read_again_before_the_delete_of_a_failed_parse_keeps_its_upload(sessions, store, engine, project_id):
    """Review I1: the parse fails; before its delete a read-again of the same document commits. The delete keeps the
    new upload, and the next parse reads the new bytes."""

    (did,) = await queued(sessions, project_id)
    await put(store, did, b"%PDF-old")

    class ReadAgainFirst(PostgresObjectStore):
        """The store whose delete comes after a read-again of the same document committed."""

        async def discard(self, document_id: uuid.UUID) -> bool:
            await read_again(sessions, store, document_id, b"%PDF-new")
            return await super().discard(document_id)

    racing = ReadAgainFirst(engine)

    def fails(_path: Path, *_args: object) -> ParsedMarkdown:
        raise PdfParseError("x")

    with ThreadPoolExecutor(max_workers=1) as executor:
        await ParseWorker(sessions, racing, executor, parse=fails).run_one(await claim(sessions))

    assert await held_keys(sessions) == {did}
    async with sessions() as session, session.begin():
        assert await parse_jobs.enqueue(session, project_id, did) is True
    seen: list[bytes] = []

    def reads(path: Path, *_args: object) -> ParsedMarkdown:
        seen.append(path.read_bytes())
        return ParsedMarkdown(markdown="# Again", parser="fake@1")

    with ThreadPoolExecutor(max_workers=1) as executor:
        await ParseWorker(sessions, store, executor, parse=reads).run_one(await claim(sessions))
    assert seen == [b"%PDF-new"] and await held_keys(sessions) == set()


async def test_the_delete_of_an_ended_parse_waits_for_a_read_again_and_then_keeps_its_file(sessions, store, project_id):
    """The delete takes a share lock of the document row: a read-again that holds the row is waited for, and the
    document it leaves waiting keeps its file."""

    did = await add_document(sessions, project_id, status="failed")
    await put(store, did, b"%PDF-new")
    async with sessions() as session, session.begin():
        await session.execute(select(Document.id).where(Document.id == did).with_for_update())
        deleting = asyncio.ensure_future(store.discard(did))
        await wait_until_blocked(SimpleNamespace(factory=sessions))  # it waits for the read-again's lock
        assert not deleting.done()
        await session.execute(update(Document).where(Document.id == did).values(status="processing"))
    assert await asyncio.wait_for(deleting, timeout=5) is False
    assert await held_keys(sessions) == {did}


@pytest.mark.parametrize(
    ("status", "deleted"),
    [("uploaded", False), ("processing", False), ("failed", True), ("parsed", True), (None, True)],
)
async def test_the_delete_of_an_ended_parse_removes_only_bytes_no_waiting_document_needs(
    sessions, store, project_id, status, deleted
):
    """The guard the key of the read file gave before: an ended parse deletes the file of its document only when that
    document no longer waits for a parse (or is gone)."""

    did = await add_document(sessions, project_id, status=status or "failed")
    if status is None:
        async with sessions() as session, session.begin():
            await session.delete(await session.get(Document, did))
    await put(store, did)

    assert await store.discard(did) is deleted
    assert await held_keys(sessions) == (set() if deleted else {did})


# ---------------------------------------------------------------------- a live parser keeps its queue fresh
async def set_updated(sessions, did: uuid.UUID, ago: timedelta) -> None:
    async with sessions() as session, session.begin():
        await session.execute(update(Document).where(Document.id == did).values(updated_at=func.now() - ago))


async def updated_ago(sessions, did: uuid.UUID) -> timedelta:
    async with sessions() as session:
        return await session.scalar(select(func.now() - Document.updated_at).where(Document.id == did))


async def test_a_queued_document_is_kept_fresh(sessions, project_id):
    (did,) = await queued(sessions, project_id)
    await set_updated(sessions, did, timedelta(minutes=60))

    assert await call(sessions, parse_jobs.keep_waiting_fresh) == 1

    assert await updated_ago(sessions, did) < timedelta(minutes=1)


async def test_a_document_without_a_job_is_not_touched(sessions, project_id):
    did = await add_document(sessions, project_id, status="uploaded")
    await set_updated(sessions, did, timedelta(minutes=60))

    assert await call(sessions, parse_jobs.keep_waiting_fresh) == 0

    assert await updated_ago(sessions, did) >= timedelta(minutes=60)


async def test_a_recently_touched_document_is_left_alone(sessions, project_id):
    (did,) = await queued(sessions, project_id)
    await set_updated(sessions, did, timedelta(minutes=10))

    assert await call(sessions, parse_jobs.keep_waiting_fresh) == 0

    assert await updated_ago(sessions, did) >= timedelta(minutes=10)


async def test_a_parsed_document_is_not_touched(sessions, project_id):
    did = await add_document(sessions, project_id, status="parsed")
    async with sessions() as session, session.begin():
        assert await parse_jobs.enqueue(session, project_id, did) is True  # a job queued again after its parse
    await set_updated(sessions, did, timedelta(minutes=60))

    assert await call(sessions, parse_jobs.keep_waiting_fresh) == 0

    assert await updated_ago(sessions, did) >= timedelta(minutes=60)


# ------------------------------------------------------------ the api queues the waiting documents at start
@pytest.mark.parametrize("status", ["uploaded", "processing"])
async def test_a_waiting_document_with_bytes_and_no_job_is_queued(sessions, store, project_id, status):
    did = await add_document(sessions, project_id, status=status)
    await put(store, did)

    assert await call(sessions, parse_jobs.enqueue_waiting) == 1

    assert [(row.document_id, row.project_id, row.attempts) for row in await job_rows(sessions)] == [
        (did, project_id, 0)
    ]
    assert await call(sessions, parse_jobs.enqueue_waiting) == 0  # queued once


async def test_a_waiting_document_without_bytes_is_not_queued(sessions, project_id):
    await add_document(sessions, project_id, status="processing")

    assert await call(sessions, parse_jobs.enqueue_waiting) == 0

    assert await job_rows(sessions) == []


async def test_a_waiting_document_with_a_job_keeps_it_unchanged(sessions, store, project_id):
    (did,) = await queued(sessions, project_id)
    await put(store, did)
    job = await claim(sessions)
    [before] = [(row.attempts, row.leased_until, row.created_at) for row in await job_rows(sessions)]

    assert await call(sessions, parse_jobs.enqueue_waiting) == 0

    assert [(row.attempts, row.leased_until, row.created_at) for row in await job_rows(sessions)] == [before]
    assert job is not None and job.attempt == 1


async def test_a_parsed_document_with_bytes_is_not_queued(sessions, store, project_id):
    did = await add_document(sessions, project_id, status="parsed")
    await put(store, did)

    assert await call(sessions, parse_jobs.enqueue_waiting) == 0

    assert await job_rows(sessions) == []
