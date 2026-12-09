"""The object store on PostgreSQL: an uploaded file waits in ``pending_originals`` until it is parsed.

A file is a header row (``pending_originals``: key, content type, size) and its bytes in chunk rows
(``pending_original_chunks``, ``CHUNK_SIZE`` each, the last one shorter, in ``seq`` order). One writer holds one
connection and one transaction from ``open_writer`` to ``close()``/``abort()``: the chunks are inserted as the buffer
fills, the header last, and the commit makes the file visible whole. A second file of the same key is refused with
``ObjectAlreadyExistsError`` (the primary keys); a dropped connection rolls back by itself, so no half file stays.
The engine belongs to the caller: ``close()`` releases nothing.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, BinaryIO, Final

from sqlalchemy import delete, func, insert, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncTransaction

from db.models import PendingOriginal, PendingOriginalChunk
from storage.base import CHUNK_SIZE, ObjectAlreadyExistsError, ObjectNotFoundError, ObjectStoreError, StoredObject
from storage.keys import validate_key, validate_prefix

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
        key: str,
        content_type: str,
        slot: asyncio.Semaphore,
    ) -> None:
        self._connection, self._transaction, self._slot = connection, transaction, slot
        self._slot_held = True
        self._key, self._content_type = key, content_type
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
                    key=self._key,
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
        return StoredObject(self._key, self._size)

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
        await self._run(insert(PendingOriginalChunk).values(key=self._key, seq=self._seq, data=data))
        self._seq += 1

    async def _run(self, statement: Any) -> None:
        try:
            await self._connection.execute(statement)
        except IntegrityError as error:
            if _is_unique_violation(error):
                raise ObjectAlreadyExistsError(self._key) from None
            raise


class PostgresObjectStore:
    """``ObjectStore`` on the app's database; ``engine`` stays the caller's to dispose.

    At most ``max_writers`` writers are open at once: a further ``open_writer`` waits for a slot before it takes a
    connection, so uploads never hold more than that many connections of the engine's pool.
    """

    def __init__(self, engine: AsyncEngine, *, max_writers: int = MAX_WRITERS) -> None:
        self._engine = engine
        self._writers = asyncio.Semaphore(max_writers)

    async def open_writer(self, key: str, *, content_type: str) -> PostgresObjectWriter:
        key = validate_key(key)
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
        return PostgresObjectWriter(connection, transaction, key, content_type, self._writers)

    async def download_to_path(self, key: str, path: Path) -> int:
        """Stream the chunks to ``path`` in ``seq`` order (never the whole file in memory); the size written."""

        key = validate_key(key)
        try:
            return await self._download(key, path)
        except BaseException:
            await asyncio.to_thread(path.unlink, missing_ok=True)
            raise

    async def _download(self, key: str, path: Path) -> int:
        async with self._engine.connect() as connection:
            size = await connection.scalar(select(PendingOriginal.size).where(PendingOriginal.key == key))
            if size is None:
                raise ObjectNotFoundError(key)
            result = await connection.stream(
                select(PendingOriginalChunk.data)
                .where(PendingOriginalChunk.key == key)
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
            raise ObjectNotFoundError(key)
        return written

    async def exists(self, key: str) -> bool:
        key = validate_key(key)
        async with self._engine.connect() as connection:
            found = await connection.scalar(select(PendingOriginal.key).where(PendingOriginal.key == key))
        return found is not None

    async def delete(self, key: str) -> None:
        """Delete the file and its chunks; a missing key counts as success (idempotent)."""

        key = validate_key(key)
        async with self._engine.begin() as connection:
            await connection.execute(delete(PendingOriginal).where(PendingOriginal.key == key))

    async def delete_by_prefix(self, prefix: str) -> int:
        """Delete every file whose key starts with ``prefix`` (``_`` and ``%`` match themselves); the count."""

        prefix = validate_prefix(prefix)
        async with self._engine.begin() as connection:
            statement = delete(PendingOriginal).where(PendingOriginal.key.startswith(prefix, autoescape=True))
            result = await connection.execute(statement)
        return int(getattr(result, "rowcount", 0) or 0)

    async def check(self) -> None:
        async with self._engine.connect() as connection:
            await connection.execute(select(1).select_from(PendingOriginal).limit(1))

    async def close(self) -> None:
        """Nothing to release: the engine belongs to the caller."""
