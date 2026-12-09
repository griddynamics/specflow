"""Object storage contract (SPECS §7): errors, value types and the Protocol."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

MiB = 1024 * 1024
#: Chunk size of the pending_original_chunks rows. 8 MiB grew RSS by ~120 MiB per 200 MiB on macOS
#: (SP-B); 4 MiB stays flat.
CHUNK_SIZE = 4 * MiB


class ObjectStoreError(Exception):
    """Base class for storage failures."""


class ObjectAlreadyExistsError(ObjectStoreError):
    """A create-only write hit a document that has a file already."""


class ObjectNotFoundError(ObjectStoreError):
    """The document has no file."""


class StorageUnavailableError(ObjectStoreError):
    """The readiness listing failed or timed out."""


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

    async def check(self) -> None: ...


@runtime_checkable
class ManagedObjectStore(ObjectStore, Protocol):
    """An ``ObjectStore`` that also releases its client on shutdown."""

    async def close(self) -> None: ...
