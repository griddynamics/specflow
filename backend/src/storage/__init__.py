"""Object storage: Protocol, the PostgreSQL store (``storage.postgres``), test-only memory adapter, key rules."""

from __future__ import annotations

from storage.base import (
    InvalidObjectKeyError,
    ManagedObjectStore,
    ObjectAlreadyExistsError,
    ObjectNotFoundError,
    ObjectStore,
    ObjectStoreError,
    ObjectWriter,
    StorageUnavailableError,
    StoredObject,
)

__all__ = [
    "InvalidObjectKeyError",
    "ManagedObjectStore",
    "ObjectAlreadyExistsError",
    "ObjectNotFoundError",
    "ObjectStore",
    "ObjectStoreError",
    "ObjectWriter",
    "StorageUnavailableError",
    "StoredObject",
]
