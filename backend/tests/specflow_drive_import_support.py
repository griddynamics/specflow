"""Tier-2 fixtures of the tests that run the ``parse`` queue's workflows on the real Temporal (no tests here).

A scratch Postgres database, the in-memory object store and the local Temporal namespace with a UNIQUE task queue
(the owner's ``parse`` queue is never used). The source cleanup and the API batches live tests use it. (The Drive
import runs in the API now; its end-to-end tests are in ``test_api_drive_import_runner_live.py``.)
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from temporalio.client import Client
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.worker import Worker

from db import repositories, sources
from db.models import Connection, ConnectionItem, Document, User
from db.session import build_session_factory
from settings import DatabaseSettings
from specflow_live import (
    LOCAL_NAMESPACE,
    TemporalLive,
    connect_local_temporal,
    live_enabled,
)
from storage.memory import InMemoryObjectStore
from temporal.documents import registration


@dataclass
class DriveStack:
    client: Client
    engine: AsyncEngine
    sessions: async_sessionmaker
    store: Any
    temporal: TemporalLive
    database: DatabaseSettings
    user_id: uuid.UUID
    project_id: uuid.UUID

    @property
    def queue(self) -> str:
        return self.temporal.task_queue

    async def connect(self, folder_id: str, *, name: str = "Folder") -> uuid.UUID:
        """A saved source in ``listing`` (what the save handler leaves)."""

        async with self.sessions() as session, session.begin():
            row, _ = await sources.create_connection(
                session,
                project_id=self.project_id,
                kind="gdrive",
                external_id=folder_id,
                link="https://drive.google.com/drive/folders/" + folder_id,
                name=name,
                connected_by=self.user_id,
            )
        return row.id

    @asynccontextmanager
    async def worker(self, *, store: Any = None, queue: str | None = None):
        """An in-process worker on the test's queue with the REAL registration."""

        built = registration.build_registration(self.engine, store or self.store)
        worker = Worker(
            self.client,
            task_queue=queue or self.queue,
            workflows=list(built.workflows),
            activities=list(built.activities),
        )
        try:
            async with worker:
                yield built
        finally:
            await built.close()

    @asynccontextmanager
    async def session_factory_tx(self):
        async with self.sessions() as session, session.begin():
            yield session

    # -- reads -----------------------------------------------------------------
    async def connection(self, connection_id: uuid.UUID) -> Connection:
        async with self.sessions() as session:
            row = await sources.get_connection(session, self.project_id, connection_id)
        assert row is not None
        return row

    async def items(self, connection_id: uuid.UUID) -> list[ConnectionItem]:
        async with self.sessions() as session:
            return list(
                await session.scalars(
                    select(ConnectionItem)
                    .where(ConnectionItem.connection_id == connection_id)
                    .order_by(ConnectionItem.external_id)
                )
            )

    async def documents(self) -> list[Document]:
        async with self.sessions() as session:
            return list(await session.scalars(select(Document).where(Document.project_id == self.project_id)))

    async def progress(self):
        async with self.sessions() as session:
            return await sources.sources_progress(session, self.project_id)

    async def finished_count(self, connection_id: uuid.UUID) -> int:
        async with self.sessions() as session:
            return await session.scalar(
                select(func.count())
                .select_from(ConnectionItem)
                .where(
                    ConnectionItem.connection_id == connection_id,
                    ConnectionItem.state.not_in(("pending", "processing")),
                )
            )


@pytest_asyncio.fixture
async def drive_stack(migrated_database, temporal_live) -> AsyncIterator[DriveStack]:
    await connect_local_temporal()  # the same namespace guard as every live test
    assert live_enabled("TEMPORAL")
    client = await Client.connect(
        os.environ.get("TEMPORAL_ADDRESS", "localhost:7233").strip(),
        namespace=LOCAL_NAMESPACE,
        data_converter=pydantic_data_converter,
    )
    engine = create_async_engine(migrated_database.url(), connect_args=migrated_database.connect_args())
    sessions = build_session_factory(engine)
    async with sessions() as session, session.begin():
        user = User(
            actor_id=f"human:t{uuid.uuid4().hex[:8]}",
            display_name="T",
            email="t@example.com",
        )
        session.add(user)
        await session.flush()
        project = await repositories.create_project(session, user.id, "pytest drive")
    yield DriveStack(
        client,
        engine,
        sessions,
        InMemoryObjectStore(app_env="local"),
        temporal_live,
        migrated_database,
        user.id,
        project.id,
    )
    await engine.dispose()
