"""The in-memory fake of ``db.pending_originals.ObjectStore`` that the offline tests use."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path

from db.pending_originals import (
    ObjectAlreadyExistsError,
    ObjectNotFoundError,
    ObjectStoreError,
    ObjectWriter,
    StoredObject,
)


class InMemoryObjectStore:
    """Dict-backed store with the same create-only and abort semantics as the PostgreSQL store."""

    def __init__(self) -> None:
        self.objects: dict[uuid.UUID, bytes] = {}
        self.content_types: dict[uuid.UUID, str] = {}
        #: Whether a document waits for a parse (the PostgreSQL store reads its row); a test sets it.
        self.waiting: Callable[[uuid.UUID], bool] = lambda _document_id: False

    async def open_writer(self, document_id: uuid.UUID, *, content_type: str) -> ObjectWriter:
        return _MemoryWriter(self, document_id, content_type)

    async def download_to_path(self, document_id: uuid.UUID, path: Path) -> int:
        data = self._get(document_id)
        await asyncio.to_thread(path.write_bytes, data)
        return len(data)

    async def exists(self, document_id: uuid.UUID) -> bool:
        return document_id in self.objects

    async def delete(self, document_id: uuid.UUID) -> None:
        self.objects.pop(document_id, None)
        self.content_types.pop(document_id, None)

    async def delete_many(self, document_ids: Sequence[uuid.UUID]) -> None:
        for document_id in document_ids:
            await self.delete(document_id)

    async def discard(self, document_id: uuid.UUID) -> bool:
        if self.waiting(document_id):
            return False
        await self.delete(document_id)
        return True

    async def check(self) -> None:
        return None

    def _get(self, document_id: uuid.UUID) -> bytes:
        try:
            return self.objects[document_id]
        except KeyError:
            raise ObjectNotFoundError(str(document_id)) from None


class _MemoryWriter:
    def __init__(self, store: InMemoryObjectStore, document_id: uuid.UUID, content_type: str) -> None:
        self._store, self._id, self._content_type = store, document_id, content_type
        self._buffer = bytearray()
        self._done = False

    async def write(self, chunk: bytes) -> None:
        if self._done:
            raise ObjectStoreError("writer is closed")
        self._buffer += chunk

    async def close(self) -> StoredObject:
        if self._done:
            raise ObjectStoreError("writer is closed")
        self._done = True
        if self._id in self._store.objects:
            raise ObjectAlreadyExistsError(str(self._id))
        self._store.objects[self._id] = bytes(self._buffer)
        self._store.content_types[self._id] = self._content_type
        return StoredObject(self._id, len(self._buffer))

    async def abort(self) -> None:
        self._done = True
        self._buffer.clear()
