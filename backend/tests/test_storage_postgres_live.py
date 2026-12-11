"""Tier 2: ``db.pending_originals.PostgresObjectStore`` and revisions 0016 and 0019 on a migrated scratch database.

An uploaded file waits in ``pending_originals`` / ``pending_original_chunks`` until it is parsed, keyed by its
document's id.
``SPECFLOW_TEST_POSTGRES=1``; see specflow_db_live_support.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import timedelta

import pytest
import pytest_asyncio
from alembic import command
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from db import parse_jobs
from db.models import PendingOriginal, PendingOriginalChunk
from db.pending_originals import (
    CHUNK_SIZE,
    MiB,
    ObjectAlreadyExistsError,
    ObjectNotFoundError,
    ObjectStoreError,
    PostgresObjectStore,
    StoredObject,
)
from db.session import build_engine
from settings import DatabaseSettings
from specflow_db_live_support import AgentRole, alembic_config
from specflow_live import requires_live

pytestmark = requires_live("POSTGRES")

KEY = uuid.UUID(int=1)


@pytest_asyncio.fixture
async def engine(migrated_database: DatabaseSettings) -> AsyncIterator[AsyncEngine]:
    engine = build_engine(migrated_database)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
def store(engine: AsyncEngine) -> PostgresObjectStore:
    return PostgresObjectStore(engine)


async def count(engine: AsyncEngine, table: str) -> int:
    model = {"pending_originals": PendingOriginal, "pending_original_chunks": PendingOriginalChunk}[table]
    async with engine.connect() as connection:
        return int(await connection.scalar(select(func.count()).select_from(model)) or 0)


async def put(store: PostgresObjectStore, key: uuid.UUID, data: bytes) -> StoredObject:
    writer = await store.open_writer(key, content_type="application/pdf")
    await writer.write(data)
    return await writer.close()


#: How long the test's writer holds its transaction open before it closes (a long upload, scaled down).
STREAM_SECONDS = 0.6


async def test_a_long_write_is_stamped_at_its_close_and_not_swept_right_after_it(store, engine):
    """The writer's transaction began ``STREAM_SECONDS`` before the close: the header's time is the close, so a sweep
    that counts anything older than half that as left over keeps the file."""

    writer = await store.open_writer(KEY, content_type="application/pdf")
    await writer.write(b"%PDF-1.4 a slow stream")
    began = await writer._connection.scalar(select(func.now()))  # the transaction's start
    await writer._connection.execute(select(func.pg_sleep(STREAM_SECONDS)))
    await writer.close()

    async with engine.connect() as connection:
        stamped = await connection.scalar(select(PendingOriginal.created_at).where(PendingOriginal.document_id == KEY))
    assert (stamped - began).total_seconds() >= STREAM_SECONDS
    async with engine.connect() as connection, connection.begin():
        session = AsyncSession(bind=connection)
        swept = await parse_jobs.sweep_originals(session, older_than=timedelta(seconds=STREAM_SECONDS / 2))
    assert swept == 0
    assert await count(engine, "pending_originals") == 1


async def test_a_large_file_is_held_in_chunks(store, engine, tmp_path):
    data = os.urandom(9 * MiB + 7)
    writer = await store.open_writer(KEY, content_type="application/pdf")
    for start in range(0, len(data), 1_000_000):
        await writer.write(data[start : start + 1_000_000])
    assert (await writer.close()) == StoredObject(KEY, len(data))
    assert await count(engine, "pending_original_chunks") == 3  # 4 + 4 + 1 MiB and 7 bytes
    assert await store.download_to_path(KEY, tmp_path / "out") == len(data)
    assert (tmp_path / "out").read_bytes() == data


async def test_a_second_write_of_a_document_is_refused_at_close_and_keeps_the_first(store, tmp_path):
    await put(store, KEY, b"first")
    writer = await store.open_writer(KEY, content_type="application/pdf")
    await writer.write(b"second")

    with pytest.raises(ObjectAlreadyExistsError):
        await writer.close()

    assert await store.download_to_path(KEY, tmp_path / "out") == len(b"first")
    assert (tmp_path / "out").read_bytes() == b"first"


async def test_an_aborted_write_leaves_nothing(store, engine):
    writer = await store.open_writer(KEY, content_type="application/pdf")
    await writer.write(os.urandom(5 * MiB))  # one full chunk is inserted before the abort

    await writer.abort()

    assert not await store.exists(KEY)
    assert await count(engine, "pending_originals") == 0
    assert await count(engine, "pending_original_chunks") == 0


async def test_a_second_write_larger_than_a_chunk_is_refused_at_write_and_frees_its_slot(engine, tmp_path):
    store = PostgresObjectStore(engine, max_writers=1)
    first = os.urandom(CHUNK_SIZE + 3)
    await put(store, KEY, first)
    writer = await store.open_writer(KEY, content_type="application/pdf")

    with pytest.raises(ObjectAlreadyExistsError):
        await writer.write(os.urandom(CHUNK_SIZE + 1))  # the first chunk row clashes with the stored one

    with pytest.raises(ObjectStoreError):  # the aborted writer refuses further use
        await writer.write(b"x")
    with pytest.raises(ObjectStoreError):
        await writer.close()
    await writer.abort()  # idempotent: no second slot release
    assert await store.download_to_path(KEY, tmp_path / "out") == len(first)
    assert (tmp_path / "out").read_bytes() == first
    # the only slot is free again, once: one writer opens, a second waits
    again = await asyncio.wait_for(store.open_writer(key_of(9), content_type="application/pdf"), timeout=5)
    beyond = asyncio.ensure_future(store.open_writer(key_of(10), content_type="application/pdf"))
    await asyncio.sleep(SHORT_WAIT)
    assert not beyond.done()
    await again.abort()
    await (await asyncio.wait_for(beyond, timeout=5)).abort()


async def test_a_missing_file_is_not_found(store, tmp_path):
    with pytest.raises(ObjectNotFoundError):
        await store.download_to_path(KEY, tmp_path / "out")

    assert not (tmp_path / "out").exists()
    assert not await store.exists(KEY)
    await store.delete(KEY)


async def test_a_deleted_file_takes_its_chunks(store, engine):
    await put(store, KEY, b"x")

    await store.delete(KEY)

    assert not await store.exists(KEY)
    assert await count(engine, "pending_original_chunks") == 0


async def test_delete_many_takes_the_listed_files_with_their_chunks_and_ignores_ids_without_one(store, engine):
    for n in (1, 2, 3):
        await put(store, key_of(n), b"x")

    await store.delete_many([key_of(1), key_of(3), key_of(9)])

    assert [await store.exists(key_of(n)) for n in (1, 2, 3)] == [False, True, False]
    assert await count(engine, "pending_original_chunks") == 1


async def test_check_passes_on_a_migrated_database(store):
    await store.check()


# The writer limit ------------------------------------------------------------------------------------------------

SHORT_WAIT = 0.2


@pytest.fixture
def two_writers(engine: AsyncEngine) -> PostgresObjectStore:
    return PostgresObjectStore(engine, max_writers=2)


def key_of(n: int) -> uuid.UUID:
    return uuid.UUID(int=n)


async def test_a_writer_beyond_the_limit_waits_until_one_closes(two_writers):
    first = await two_writers.open_writer(key_of(1), content_type="application/pdf")
    second = await two_writers.open_writer(key_of(2), content_type="application/pdf")
    third = asyncio.ensure_future(two_writers.open_writer(key_of(3), content_type="application/pdf"))
    try:
        await asyncio.sleep(SHORT_WAIT)
        assert not third.done()  # it waits, it does not fail

        await first.write(b"1")
        await first.close()
        writer = await asyncio.wait_for(third, timeout=5)
        await writer.write(b"3")
        assert await writer.close() == StoredObject(key_of(3), 1)
    finally:
        await second.abort()


async def test_an_abort_frees_the_slot(two_writers):
    first = await two_writers.open_writer(key_of(1), content_type="application/pdf")
    second = await two_writers.open_writer(key_of(2), content_type="application/pdf")
    third = asyncio.ensure_future(two_writers.open_writer(key_of(3), content_type="application/pdf"))
    try:
        await asyncio.sleep(SHORT_WAIT)
        assert not third.done()

        await first.abort()
        await first.abort()  # a second abort gives nothing back twice

        await (await asyncio.wait_for(third, timeout=5)).abort()
        # the double abort freed one slot only: with ``second`` open, one writer opens and a further one waits
        fourth = await asyncio.wait_for(two_writers.open_writer(key_of(4), content_type="application/pdf"), timeout=5)
        beyond = asyncio.ensure_future(two_writers.open_writer(key_of(5), content_type="application/pdf"))
        await asyncio.sleep(SHORT_WAIT)
        assert not beyond.done()
        await fourth.abort()
        await (await asyncio.wait_for(beyond, timeout=5)).abort()
    finally:
        await second.abort()


async def test_a_refused_close_frees_the_slot(two_writers):
    await put(two_writers, key_of(1), b"first")
    refused = await two_writers.open_writer(key_of(1), content_type="application/pdf")
    await refused.write(b"again")
    held = await two_writers.open_writer(key_of(2), content_type="application/pdf")
    with pytest.raises(ObjectAlreadyExistsError):
        await refused.close()

    # the refused writer's slot is free: one more writer opens while ``held`` is still open, and no further one
    other = await asyncio.wait_for(two_writers.open_writer(key_of(3), content_type="application/pdf"), timeout=5)
    beyond = asyncio.ensure_future(two_writers.open_writer(key_of(4), content_type="application/pdf"))
    await asyncio.sleep(SHORT_WAIT)
    assert not beyond.done()
    await held.abort()
    await other.abort()
    await (await asyncio.wait_for(beyond, timeout=5)).abort()


# Revision 0016 ------------------------------------------------------------------------------------------------------

BEFORE = "0015_drawio_source"
HEAD = "0016_pending_originals"
DOCUMENTS = "SELECT id, status, error FROM documents"


def run_app(db: DatabaseSettings, statement: str, **params: object) -> list:
    async def execute() -> list:
        engine = create_async_engine(db.url(), connect_args=db.connect_args())
        try:
            async with engine.begin() as connection:
                result = await connection.execute(text(statement), params)
                return [tuple(row) for row in result] if result.returns_rows else []
        finally:
            await engine.dispose()

    return asyncio.run(execute())


@dataclass(frozen=True)
class Upgraded:
    db: DatabaseSettings
    ids: dict[str, uuid.UUID]  # status before the upgrade -> document id


@pytest.fixture
def migrated_from_0015(scratch_database: DatabaseSettings, agent_role: AgentRole) -> Upgraded:
    """A database at 0015 with one upload document per status, then upgraded to 0016."""

    cfg = alembic_config(scratch_database, agent_role.name)
    command.upgrade(cfg, BEFORE)
    user, project = uuid.uuid4(), uuid.uuid4()
    run_app(
        scratch_database,
        "INSERT INTO users (id, actor_id, display_name, email) VALUES (:id, :a, 'n', 'n@example.com')",
        id=user,
        a=str(user),
    )
    run_app(scratch_database, "INSERT INTO projects (id, name, created_by) VALUES (:id, 'P', :u)", id=project, u=user)
    ids: dict[str, uuid.UUID] = {}
    for index, (status, error) in enumerate(
        (("uploaded", None), ("processing", None), ("parsed", None), ("failed", "pdf_parse_failed"))
    ):
        ids[status] = uuid.uuid4()
        run_app(
            scratch_database,
            "INSERT INTO documents (id, project_id, content_hash, original_filename, media_type, size_bytes, origin, "
            "original_key, status, error) VALUES (:d, :p, :h, 'f.pdf', 'application/pdf', 1, 'upload', 'k', :s, :e)",
            d=ids[status],
            p=project,
            h=f"{index}" * 64,
            s=status,
            e=error,
        )
    command.upgrade(cfg, HEAD)
    return Upgraded(scratch_database, ids)


def test_the_revision_fails_the_documents_whose_bytes_are_elsewhere(migrated_from_0015):
    db, ids = migrated_from_0015.db, migrated_from_0015.ids

    rows = {document_id: (status, error) for document_id, status, error in run_app(db, DOCUMENTS)}

    assert rows == {
        ids["uploaded"]: ("failed", "original_not_found"),
        ids["processing"]: ("failed", "original_not_found"),
        ids["parsed"]: ("parsed", None),
        ids["failed"]: ("failed", "pdf_parse_failed"),
    }
    assert run_app(db, "SELECT count(*) FROM pending_originals") == [(0,)]


def test_the_downgrade_drops_the_tables_and_leaves_the_documents_failed(migrated_from_0015, agent_role):
    db, ids = migrated_from_0015.db, migrated_from_0015.ids

    command.downgrade(alembic_config(db, agent_role.name), BEFORE)

    assert run_app(db, "SELECT tablename FROM pg_tables WHERE tablename LIKE 'pending_original%'") == []
    rows = {document_id: (status, error) for document_id, status, error in run_app(db, DOCUMENTS)}
    assert rows[ids["uploaded"]] == ("failed", "original_not_found")


# Revision 0019 ------------------------------------------------------------------------------------------------------

BEFORE_0019 = "0018_drop_unused_columns"
HEAD_0019 = "0019_pending_by_document"
FILES = (
    "SELECT p.document_id, p.content_type, p.size, string_agg(encode(c.data, 'escape'), '' ORDER BY c.seq) "
    "FROM pending_originals p JOIN pending_original_chunks c USING (document_id) GROUP BY 1, 2, 3"
)


def test_0019_keys_the_waiting_files_by_document_and_its_downgrade_brings_the_keys_back(
    scratch_database: DatabaseSettings, agent_role: AgentRole
):
    """Rows present: a waiting upload, a document read again from an upload streamed under another id, a parsed
    document with no file, a converted answer and a file no document names."""

    db, cfg = scratch_database, alembic_config(scratch_database, agent_role.name)
    command.upgrade(cfg, BEFORE_0019)
    user, project = uuid.uuid4(), uuid.uuid4()
    run_app(
        db,
        "INSERT INTO users (id, actor_id, display_name, email) VALUES (:id, :a, 'n', 'n@example.com')",
        id=user,
        a=str(user),
    )
    run_app(db, "INSERT INTO projects (id, name, created_by) VALUES (:id, 'P', :u)", id=project, u=user)
    waiting, again, parsed, answer, other, orphan = (uuid.uuid4() for _ in range(6))

    def key(document_id: uuid.UUID, suffix: str = ".pdf") -> str:
        return f"projects/{project}/documents/{document_id}/original{suffix}"

    for index, (document_id, status, media, original_key) in enumerate(
        (
            (waiting, "processing", "application/pdf", key(waiting)),
            (again, "processing", "text/markdown", key(other, ".md")),  # read again from the upload of ``other``
            (parsed, "parsed", "application/pdf", key(parsed)),
            (answer, "parsed", "application/json", key(answer, ".json")),
        )
    ):
        run_app(
            db,
            "INSERT INTO documents (id, project_id, content_hash, original_filename, media_type, size_bytes, origin, "
            "original_key, status) VALUES (:d, :p, :h, 'f', :m, 1, 'upload', :k, :s)",
            d=document_id,
            p=project,
            h=f"{index}" * 64,
            m=media,
            k=original_key,
            s=status,
        )
    for file_key, media, chunks in (
        (key(waiting), "application/pdf", (b"%PDF-", b"one")),
        (key(other, ".md"), "text/markdown", (b"# again",)),
        (key(orphan), "application/pdf", (b"lost",)),
    ):
        run_app(
            db,
            "INSERT INTO pending_originals (key, content_type, size) VALUES (:k, :m, :n)",
            k=file_key,
            m=media,
            n=sum(map(len, chunks)),
        )
        for seq, data in enumerate(chunks):
            run_app(
                db,
                "INSERT INTO pending_original_chunks (key, seq, data) VALUES (:k, :s, :d)",
                k=file_key,
                s=seq,
                d=data,
            )

    command.upgrade(cfg, HEAD_0019)

    assert sorted(run_app(db, FILES)) == sorted(
        [(waiting, "application/pdf", 8, "%PDF-one"), (again, "text/markdown", 7, "# again")]
    )  # the orphan is gone
    assert run_app(db, "SELECT count(*) FROM pending_original_chunks") == [(3,)]
    assert run_app(
        db,
        "SELECT count(*) FROM information_schema.columns WHERE table_name = 'documents' "
        "AND column_name = 'original_key'",
    ) == [(0,)]
    moved = uuid.uuid4()  # a new id of the header moves its chunks (ON UPDATE CASCADE)
    run_app(db, "UPDATE pending_originals SET document_id = :n WHERE document_id = :o", n=moved, o=waiting)
    assert run_app(db, "SELECT DISTINCT document_id FROM pending_original_chunks WHERE seq = 1") == [(moved,)]
    run_app(db, "UPDATE pending_originals SET document_id = :n WHERE document_id = :o", n=waiting, o=moved)
    with pytest.raises(Exception, match="foreign key"):  # chunks still need their header at the commit
        run_app(db, "INSERT INTO pending_original_chunks (document_id, seq, data) VALUES (:d, 0, 'x')", d=uuid.uuid4())

    run_app(db, "INSERT INTO pending_originals (document_id, content_type, size) VALUES (:d, 'text/csv', 0)", d=orphan)
    command.downgrade(cfg, BEFORE_0019)

    keys = dict(run_app(db, "SELECT id, original_key FROM documents"))
    assert keys == {waiting: key(waiting), again: key(again, ".md"), parsed: key(parsed), answer: key(answer, ".json")}
    assert sorted(
        run_app(
            db,
            "SELECT p.key, string_agg(encode(c.data, 'escape'), '' ORDER BY c.seq) FROM pending_originals p "
            "JOIN pending_original_chunks c USING (key) GROUP BY 1",
        )
    ) == sorted([(key(waiting), "%PDF-one"), (key(again, ".md"), "# again")])  # the file with no document is gone
    assert run_app(db, "SELECT count(*) FROM pending_originals") == [(2,)]

    command.upgrade(cfg, HEAD_0019)
    assert sorted(document_id for document_id, *_ in run_app(db, FILES)) == sorted([waiting, again])
