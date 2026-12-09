"""Tier 2 (``SPECFLOW_TEST_POSTGRES=1``): a whole Drive import in the API process, on a scratch database.

The real runner and importer over the fake Drive (``worker`` role) and the in-memory object store; the parse is a
stand-in that marks the document ``parsed``. Covered: a whole folder ends ``done`` with one final state per file and
one document per content; an import stopped in the middle (a restart) is resumed by the next process's recovery and
loses or duplicates nothing; a source a restart finds ``listing`` is failed; the removal's cancel writes nothing.
"""

from __future__ import annotations

import asyncio
import gc
import uuid
from collections import Counter
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from api.drive_import.runner import DriveImportRunner
from db import repositories, sources
from db.models import Connection, ConnectionItem, Document, User
from db.session import build_session_factory
from drive.fake import FakeDriveGateway
from drive.importer import DriveImporter
from specflow_live import requires_live
from storage.memory import InMemoryObjectStore

pytestmark = requires_live("POSTGRES")

FOLDER = "fake-synthetic-30"
PARSED_KINDS = (
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "text/html",
    "text/markdown",
)


class WatchedImporter(DriveImporter):
    """The real importer; ``listed`` is set when the listing is stored, ``three_done`` when three files ended."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.listed, self.three_done, self.done = asyncio.Event(), asyncio.Event(), 0

    async def drive_list(self, data: Any) -> Any:
        result = await super().drive_list(data)
        self.listed.set()
        return result

    async def drive_import_item(self, data: Any, *, attempt: int) -> Any:
        result = await super().drive_import_item(data, attempt=attempt)
        self.done += 1
        if self.done >= 3:
            self.three_done.set()
        return result


@dataclass
class World:
    engine: AsyncEngine
    sessions: async_sessionmaker
    store: InMemoryObjectStore
    project_id: uuid.UUID
    user_id: uuid.UUID
    pool: ThreadPoolExecutor
    parsed: list[uuid.UUID]

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[Any]:
        async with self.sessions() as session, session.begin():
            yield session

    async def parse(self, project_id: uuid.UUID, document_id: uuid.UUID) -> str:
        """The parse stand-in: the document is ``parsed`` at once (the bytes stay, as before a real parse)."""

        async with self.transaction() as session:
            await repositories.mark_parsed(session, project_id, document_id, "# parsed\n", "pytest-parse")
        self.parsed.append(document_id)  # only a parse that ended: one cut by the stop is started again, as it must be
        return "parsed"

    def runner(self, *, delay: float = 0.0) -> tuple[DriveImportRunner, WatchedImporter]:
        drive = FakeDriveGateway(app_env="local", file_delay_s=delay, role="worker")
        importer = WatchedImporter(self.sessions, self.store, drive, self.pool, wait_interval=0.01)
        return DriveImportRunner(importer, self.parse, transaction=self.transaction), importer

    async def connect(self, folder_id: str = FOLDER) -> uuid.UUID:
        async with self.transaction() as session:
            row, _ = await sources.create_connection(
                session,
                project_id=self.project_id,
                kind="gdrive",
                external_id=folder_id,
                link="https://drive.google.com/drive/folders/" + folder_id,
                name="Folder",
                connected_by=self.user_id,
            )
        return row.id

    async def connection(self, connection_id: uuid.UUID) -> Connection:
        async with self.sessions() as session:
            row = await sources.get_connection(session, self.project_id, connection_id)
        assert row is not None
        return row

    async def items(self, connection_id: uuid.UUID) -> list[ConnectionItem]:
        async with self.sessions() as session:
            return list(
                await session.scalars(select(ConnectionItem).where(ConnectionItem.connection_id == connection_id))
            )

    async def documents(self) -> list[Document]:
        async with self.sessions() as session:
            return list(await session.scalars(select(Document).where(Document.project_id == self.project_id)))


@pytest_asyncio.fixture
async def world(migrated_database) -> AsyncIterator[World]:
    engine = create_async_engine(migrated_database.url(), connect_args=migrated_database.connect_args())
    sessions = build_session_factory(engine)
    async with sessions() as session, session.begin():
        user = User(actor_id=f"human:t{uuid.uuid4().hex[:8]}", display_name="T", email="t@example.com")
        session.add(user)
        await session.flush()
        project = await repositories.create_project(session, user.id, "pytest drive")
    pool = ThreadPoolExecutor(4, "drive-import-test")
    try:
        yield World(engine, sessions, InMemoryObjectStore(app_env="local"), project.id, user.id, pool, [])
    finally:
        pool.shutdown(wait=True)
        await engine.dispose()
        # A query cut by a cancel (the stop and cancel tests) leaves asyncpg a connection future that nobody awaits;
        # collect it here, inside this test's teardown, not at a later test or at the interpreter's exit.
        gc.collect()


async def finish(runner: DriveImportRunner) -> None:
    await asyncio.gather(*runner._tasks.values())


def assert_one_import(items: list[ConnectionItem], documents: list[Document], store: InMemoryObjectStore) -> None:
    """Every file has one final state; every document is held once; only files the parser reads are stored."""

    assert items and all(item.state in sources.FINAL_ITEM_STATES for item in items)
    assert len({item.external_id for item in items}) == len(items)  # one row per Drive file
    assert len({d.content_hash for d in documents}) == len(documents)  # one document per content
    linked = Counter(item.document_id for item in items if item.state == "processed")
    assert set(linked) <= {d.id for d in documents}
    assert all(store.content_types[key] in PARSED_KINDS for key in store.objects), sorted(store.content_types.values())
    assert set(store.objects) <= {d.id for d in documents}  # a converted or stored-only file keeps no bytes


async def test_a_whole_folder_is_imported_once(world):
    listed = FakeDriveGateway(app_env="local", role="worker").list_all(FOLDER)
    connection_id = await world.connect()
    runner, _ = world.runner()

    runner.start(world.project_id, connection_id)
    await finish(runner)

    assert (await world.connection(connection_id)).state == "done"
    items, documents = await world.items(connection_id), await world.documents()
    assert len(items) == len(listed.items)
    assert_one_import(items, documents, world.store)
    states = Counter(item.state for item in items)
    assert states["processed"] > 0 and states["skipped"] + states["stored"] > 0
    google = [d for d in documents if d.parser == "drive-convert"]
    assert google and all(d.status == "parsed" and d.markdown for d in google)
    assert sorted(world.parsed) == sorted(d.id for d in documents if d.parser == "pytest-parse")
    assert all(d.status == "parsed" for d in documents)


async def test_an_import_stopped_by_a_restart_is_resumed_and_loses_or_duplicates_nothing(world):
    listed = FakeDriveGateway(app_env="local", role="worker").list_all(FOLDER)
    connection_id = await world.connect()
    first, watched = world.runner(delay=0.05)
    first.start(world.project_id, connection_id)
    await watched.three_done.wait()

    await first.aclose()  # the process stops: claimed files stay ``processing``
    stopped = Counter(item.state for item in await world.items(connection_id))
    assert (await world.connection(connection_id)).state == "importing" and stopped["pending"] > 0

    second, _ = world.runner()
    await second.start_recovery()
    await finish(second)

    assert (await world.connection(connection_id)).state == "done"
    items = await world.items(connection_id)
    assert len(items) == len(listed.items)
    assert_one_import(items, await world.documents(), world.store)
    assert len(world.parsed) == len(set(world.parsed))  # no parse was started twice


async def test_a_restart_fails_a_source_still_listing(world):
    connection_id = await world.connect()
    async with world.transaction() as session:
        await session.execute(
            text("UPDATE connections SET updated_at = now() - interval '1 minute' WHERE id = :c"), {"c": connection_id}
        )

    runner, _ = world.runner()
    await runner.start_recovery()

    row = await world.connection(connection_id)
    assert (row.state, row.failure_reason) == ("failed", "unknown_error")
    assert runner.running() == 0


async def test_a_cancelled_import_ends_without_failing_the_source(world):
    connection_id = await world.connect()
    runner, watched = world.runner(delay=0.05)
    runner.start(world.project_id, connection_id)
    await watched.listed.wait()

    await runner.cancel(connection_id)
    world.pool.shutdown(wait=True)  # a Drive thread that outlived the task has ended too

    assert runner.running() == 0
    assert (await world.connection(connection_id)).state == "importing"  # no fail: the removal deletes the source
    items = await world.items(connection_id)
    assert items and not [item for item in items if item.error_reason == "import_failed"]
    assert any(item.state in ("pending", "processing") for item in items)  # the import did not go on
