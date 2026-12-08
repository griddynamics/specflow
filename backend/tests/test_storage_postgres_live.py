"""Tier 2: ``storage.postgres.PostgresObjectStore`` and revision 0016 on a migrated scratch database.

An uploaded file waits in ``pending_originals`` / ``pending_original_chunks`` until it is parsed.
``SPECFLOW_TEST_POSTGRES=1``; see specflow_db_live_support.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass

import pytest
import pytest_asyncio
from alembic import command
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from db.models import PendingOriginal, PendingOriginalChunk
from db.session import build_engine
from settings import DatabaseSettings
from specflow_db_live_support import AgentRole, alembic_config
from specflow_live import requires_live
from storage.base import MiB, ObjectAlreadyExistsError, ObjectNotFoundError, StoredObject
from storage.postgres import PostgresObjectStore

pytestmark = requires_live("POSTGRES")

KEY = "projects/p/documents/1/original.pdf"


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


async def put(store: PostgresObjectStore, key: str, data: bytes) -> StoredObject:
    writer = await store.open_writer(key, content_type="application/pdf")
    await writer.write(data)
    return await writer.close()


async def test_a_large_file_is_held_in_chunks(store, engine, tmp_path):
    data = os.urandom(9 * MiB + 7)
    writer = await store.open_writer(KEY, content_type="application/pdf")
    for start in range(0, len(data), 1_000_000):
        await writer.write(data[start : start + 1_000_000])
    assert (await writer.close()) == StoredObject(KEY, len(data))
    assert await count(engine, "pending_original_chunks") == 3  # 4 + 4 + 1 MiB and 7 bytes
    assert await store.download_to_path(KEY, tmp_path / "out") == len(data)
    assert (tmp_path / "out").read_bytes() == data


async def test_a_second_write_of_a_key_is_refused_at_close_and_keeps_the_first(store, tmp_path):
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


async def test_a_prefix_delete_takes_its_documents_only(store):
    one, ten = "projects/p/documents/1/original.pdf", "projects/p/documents/10/original.pdf"
    await put(store, one, b"1")
    await put(store, ten, b"10")

    assert await store.delete_by_prefix("projects/p/documents/1/") == 1

    assert not await store.exists(one)
    assert await store.exists(ten)


async def test_wildcards_in_a_prefix_are_literal(store):
    key = "projects/a_b/documents/1/original.pdf"
    await put(store, key, b"x")

    assert await store.delete_by_prefix("projects/a%b/documents/1/") == 0
    assert await store.delete_by_prefix("projects/axb/documents/1/") == 0
    assert await store.exists(key)
    assert await store.delete_by_prefix("projects/a_b/documents/1/") == 1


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


async def test_check_passes_on_a_migrated_database(store):
    await store.check()
    await store.close()  # does nothing: the engine stays the caller's
    await store.check()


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
