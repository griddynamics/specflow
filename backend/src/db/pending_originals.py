"""The files that wait for their parse: ``pending_originals`` (migrations 0016 and 0019).

An uploaded file waits in PostgreSQL, keyed by the id of its document, until it is parsed; then its rows are deleted.
``ObjectStore`` is what the upload, the importers, the source removal and the parser use; ``PostgresObjectStore`` is
the store (the offline tests use an in-memory fake of the same contract, ``tests/object_store_fake.py``).

A file is a header row (``pending_originals``: its document's id, content type, size) and its bytes in chunk rows
(``pending_original_chunks``, ``CHUNK_SIZE`` each, the last one shorter, in ``seq`` order). One writer holds one
connection and one transaction from ``open_writer`` to ``close()``/``abort()``: the chunks are inserted as the buffer
fills, the header last, and the commit makes the file visible whole. A second file of the same document is refused
with ``ObjectAlreadyExistsError`` (the primary keys); a dropped connection rolls back by itself, so no half file stays.
The engine belongs to the caller.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Final, Protocol, runtime_checkable

from sqlalchemy import delete, func, insert, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncTransaction

from db.models import Document, PendingOriginal, PendingOriginalChunk
from db.parse_jobs import WAITING

MiB: Final = 1024 * 1024
#: Chunk size of the pending_original_chunks rows. 8 MiB grew RSS by ~120 MiB per 200 MiB on macOS
#: (SP-B); 4 MiB stays flat.
CHUNK_SIZE: Final = 4 * MiB


class ObjectStoreError(Exception):
    """Base class for the failures of the store."""


class ObjectAlreadyExistsError(ObjectStoreError):
    """A create-only write hit a document that has a file already."""


class ObjectNotFoundError(ObjectStoreError):
    """The document has no file."""


@dataclass(frozen=True, slots=True)
class StoredObject:
    document_id: uuid.UUID
    size: int


@runtime_checkable
class ObjectWriter(Protocol):
    async def write(self, chunk: bytes) -> None: ...

    async def close(self) -> StoredObject: ...

    async def abort(self) -> None: ...


@runtime_checkable
class ObjectStore(Protocol):
    """The file of a document while it waits for its parse, keyed by the document's id."""

    async def open_writer(self, document_id: uuid.UUID, *, content_type: str) -> ObjectWriter: ...

    async def download_to_path(self, document_id: uuid.UUID, path: Path) -> int: ...

    async def exists(self, document_id: uuid.UUID) -> bool: ...

    async def delete(self, document_id: uuid.UUID) -> None: ...

    async def delete_many(self, document_ids: Sequence[uuid.UUID]) -> None: ...

    async def discard(self, document_id: uuid.UUID) -> bool:
        """The end of a parse: delete the file unless its document waits for a parse again; ``True`` when deleted."""
        ...

    async def check(self) -> None: ...


_UNIQUE_VIOLATION: Final = "23505"
#: Writers open at once; each holds a connection and a transaction, so the store's pool needs this many (plus reads).
#: 16 = what the importers can stream at once (2 Box or Dropbox imports x 4 download slots, ``api.imports``, plus the
#: Drive imports' 4 files in flight, ``api.drive_import.runner.FILES_IN_FLIGHT``) + 4 that only uploads get. A test
#: pins the sum (``test_specflow_api_rfix``).
MAX_WRITERS: Final = 16
#: The pool of the store's own engine (api): the writers plus the reads and deletes, and nothing past it.
POOL_SIZE: Final = MAX_WRITERS + 2
POOL_OVERFLOW: Final = 0


def _is_unique_violation(error: IntegrityError) -> bool:
    orig: Any = error.orig
    candidates = (orig, getattr(orig, "__cause__", None))
    return any(getattr(candidate, "sqlstate", None) == _UNIQUE_VIOLATION for candidate in candidates)


class PostgresObjectWriter:
    """One create-only write: a connection, its open transaction and a writer slot until ``close()`` or ``abort()``."""

    def __init__(
        self,
        connection: AsyncConnection,
        transaction: AsyncTransaction,
        document_id: uuid.UUID,
        content_type: str,
        slot: asyncio.Semaphore,
    ) -> None:
        self._connection, self._transaction, self._slot = connection, transaction, slot
        self._slot_held = True
        self._id, self._content_type = document_id, content_type
        self._buffer = bytearray()
        self._seq = 0
        self._size = 0
        self._done = False

    async def write(self, chunk: bytes) -> None:
        if self._done:
            raise ObjectStoreError("writer is closed")
        self._buffer += chunk
        self._size += len(chunk)
        while len(self._buffer) >= CHUNK_SIZE:
            piece = bytes(self._buffer[:CHUNK_SIZE])
            del self._buffer[:CHUNK_SIZE]
            try:
                await self._insert_chunk(piece)
            except BaseException:
                await self.abort()  # a refused chunk (ObjectAlreadyExistsError) or a broken connection
                raise

    async def close(self) -> StoredObject:
        if self._done:
            raise ObjectStoreError("writer is closed")
        try:
            if self._buffer:
                await self._insert_chunk(bytes(self._buffer))
                self._buffer.clear()
            # The header's time is the close, not the start of the transaction (``now()``): a stream that took
            # longer than the sweep's ORPHAN_AFTER must not look old when it commits (db.parse_jobs.sweep_originals).
            await self._run(
                insert(PendingOriginal).values(
                    document_id=self._id,
                    content_type=self._content_type,
                    size=self._size,
                    created_at=func.clock_timestamp(),
                )
            )
            await self._transaction.commit()
        except BaseException:
            await self.abort()
            raise
        self._done = True
        try:
            await self._connection.close()
        finally:
            self._free_slot()
        return StoredObject(self._id, self._size)

    async def abort(self) -> None:
        """Roll back: nothing of this write stays. Safe to call repeatedly; shielded from a cancelled caller."""

        if self._done:
            return
        self._done = True
        self._buffer.clear()
        await asyncio.shield(self._release())

    async def _release(self) -> None:
        try:
            await self._transaction.rollback()
        finally:
            try:
                await self._connection.close()
            finally:
                self._free_slot()

    def _free_slot(self) -> None:
        if self._slot_held:
            self._slot_held = False
            self._slot.release()

    async def _insert_chunk(self, data: bytes) -> None:
        await self._run(insert(PendingOriginalChunk).values(document_id=self._id, seq=self._seq, data=data))
        self._seq += 1

    async def _run(self, statement: Any) -> None:
        try:
            await self._connection.execute(statement)
        except IntegrityError as error:
            if _is_unique_violation(error):
                raise ObjectAlreadyExistsError(str(self._id)) from None
            raise


class PostgresObjectStore:
    """``ObjectStore`` on the app's database; ``engine`` stays the caller's to dispose.

    At most ``max_writers`` writers are open at once: a further ``open_writer`` waits for a slot before it takes a
    connection, so uploads never hold more than that many connections of the engine's pool.
    """

    def __init__(self, engine: AsyncEngine, *, max_writers: int = MAX_WRITERS) -> None:
        self._engine = engine
        self._writers = asyncio.Semaphore(max_writers)

    async def open_writer(self, document_id: uuid.UUID, *, content_type: str) -> PostgresObjectWriter:
        await self._writers.acquire()
        try:
            connection = await self._engine.connect()
            try:
                transaction = await connection.begin()
            except BaseException:
                await connection.close()
                raise
        except BaseException:
            self._writers.release()
            raise
        return PostgresObjectWriter(connection, transaction, document_id, content_type, self._writers)

    async def download_to_path(self, document_id: uuid.UUID, path: Path) -> int:
        """Stream the chunks to ``path`` in ``seq`` order (never the whole file in memory); the size written."""

        try:
            return await self._download(document_id, path)
        except BaseException:
            await asyncio.to_thread(path.unlink, missing_ok=True)
            raise

    async def _download(self, document_id: uuid.UUID, path: Path) -> int:
        async with self._engine.connect() as connection:
            size = await connection.scalar(
                select(PendingOriginal.size).where(PendingOriginal.document_id == document_id)
            )
            if size is None:
                raise ObjectNotFoundError(str(document_id))
            result = await connection.stream(
                select(PendingOriginalChunk.data)
                .where(PendingOriginalChunk.document_id == document_id)
                .order_by(PendingOriginalChunk.seq)
            )
            written = 0
            out: BinaryIO = await asyncio.to_thread(path.open, "wb")
            try:
                async for (data,) in result:
                    await asyncio.to_thread(out.write, data)
                    written += len(data)
            finally:
                await asyncio.to_thread(out.close)
        if written != size:  # deleted while it was read
            raise ObjectNotFoundError(str(document_id))
        return written

    async def exists(self, document_id: uuid.UUID) -> bool:
        async with self._engine.connect() as connection:
            found = await connection.scalar(
                select(PendingOriginal.document_id).where(PendingOriginal.document_id == document_id)
            )
        return found is not None

    async def delete(self, document_id: uuid.UUID) -> None:
        """Delete the file and its chunks; a document with no file counts as success (idempotent)."""

        async with self._engine.begin() as connection:
            await connection.execute(delete(PendingOriginal).where(PendingOriginal.document_id == document_id))

    async def delete_many(self, document_ids: Sequence[uuid.UUID]) -> None:
        """Delete the files of ``document_ids`` in one transaction; ids without a file count as success."""

        async with self._engine.begin() as connection:
            await connection.execute(delete(PendingOriginal).where(PendingOriginal.document_id.in_(document_ids)))

    async def discard(self, document_id: uuid.UUID) -> bool:
        """Delete the file once its document no longer waits for a parse (the row is gone, or its status is not
        ``uploaded``/``processing``); ``False`` when it is kept.

        Decided and done in one transaction under a share lock of the document row. A read-again of the same document
        (``db.batches``) locks that row for update before it looks at the file and until it commits: either it runs
        first, and this sees the document waiting again and keeps its new file, or this runs first, and the read-again
        then finds no file of the document and puts the new upload in its place. So the delete of an ended parse never
        removes the file of a later read-again.
        """

        async with self._engine.begin() as connection:
            status = await connection.scalar(
                select(Document.status).where(Document.id == document_id).with_for_update(read=True)
            )
            if status in WAITING:
                return False
            await connection.execute(delete(PendingOriginal).where(PendingOriginal.document_id == document_id))
        return True

    async def check(self) -> None:
        async with self._engine.connect() as connection:
            await connection.execute(select(1).select_from(PendingOriginal).limit(1))
