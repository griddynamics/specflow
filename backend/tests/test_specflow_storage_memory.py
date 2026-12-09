"""In-memory store: same contract as the PostgreSQL store, local only (AC-4.3, AC-4.6)."""

from __future__ import annotations

import uuid

import pytest

from storage.base import (
    ObjectAlreadyExistsError,
    ObjectNotFoundError,
    ObjectStore,
    ObjectStoreError,
)
from storage.memory import InMemoryObjectStore


@pytest.mark.parametrize("env", ["dev", "prod", "", "LOCAL"])
def test_refused_outside_local(env):
    with pytest.raises(ObjectStoreError):
        InMemoryObjectStore(app_env=env)


def test_satisfies_the_protocol():
    assert isinstance(InMemoryObjectStore(app_env="local"), ObjectStore)


async def test_write_download_exists_delete(tmp_path):
    store = InMemoryObjectStore(app_env="local")
    document = uuid.uuid4()
    w = await store.open_writer(document, content_type="application/pdf")
    await w.write(b"he")
    await w.write(b"llo")
    stored = await w.close()
    assert (stored.document_id, stored.size) == (document, 5)
    assert await store.exists(document)
    assert store.content_types[document] == "application/pdf"
    out = tmp_path / "o"
    assert await store.download_to_path(document, out) == 5
    assert out.read_bytes() == b"hello"
    await store.delete(document)
    await store.delete(document)  # idempotent
    assert not await store.exists(document)
    with pytest.raises(ObjectNotFoundError):
        await store.download_to_path(document, out)


async def test_create_only_and_abort_leave_nothing():
    store = InMemoryObjectStore(app_env="local")
    document, other = uuid.uuid4(), uuid.uuid4()
    first = await store.open_writer(document, content_type="x/y")
    await first.write(b"1")
    await first.close()
    second = await store.open_writer(document, content_type="x/y")
    await second.write(b"2")
    with pytest.raises(ObjectAlreadyExistsError):
        await second.close()
    assert store.objects[document] == b"1"
    third = await store.open_writer(other, content_type="x/y")
    await third.write(b"3")
    await third.abort()
    assert other not in store.objects
