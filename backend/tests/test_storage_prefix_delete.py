"""Document keys by media type and ``ObjectStore.delete_by_prefix`` of the in-memory store (the PostgreSQL store:
``test_storage_postgres_live``).

A prefix delete ends with ``/`` so that ``documents/{did}/`` never matches another document id.
"""

from __future__ import annotations

import pytest

from file_parsers.formats import FORMATS
from storage.base import InvalidObjectKeyError, ObjectStore
from storage.keys import document_original, document_prefix, repository_prefix, repository_snapshot, validate_prefix
from storage.memory import InMemoryObjectStore

PID, DID = (
    "11111111-1111-1111-1111-111111111111",
    "22222222-2222-2222-2222-222222222222",
)
OTHER = DID[:-1] + "3"
PREFIX = f"projects/{PID}/documents/{DID}/"


# ---- keys -------------------------------------------------------------------------------


def test_the_pdf_key_is_unchanged_and_is_the_default():
    assert document_original(PID, DID) == PREFIX + "original.pdf"
    assert document_original(PID, DID, "application/pdf") == PREFIX + "original.pdf"


@pytest.mark.parametrize("spec", FORMATS, ids=lambda spec: spec.extension)
def test_every_accepted_media_type_has_a_key_with_its_extension(spec):
    assert document_original(PID, DID, spec.media_type) == f"{PREFIX}original{spec.extension}"


def test_a_media_type_with_parameters_or_upper_case_maps_like_the_trusted_type():
    assert document_original(PID, DID, "Text/HTML; charset=utf-8") == PREFIX + "original.html"


@pytest.mark.parametrize(
    "media_type",
    ["", "application/msword", "../../etc/passwd", "text/plain", "x/y; .exe"],
)
def test_an_unknown_media_type_never_becomes_part_of_a_key(media_type):
    with pytest.raises(InvalidObjectKeyError):
        document_original(PID, DID, media_type)


def test_the_document_prefix_ends_with_a_slash_and_holds_every_original():
    assert document_prefix(PID, DID) == PREFIX
    assert document_original(PID, DID, "text/csv").startswith(PREFIX)
    assert not f"projects/{PID}/documents/{OTHER}/original.pdf".startswith(PREFIX)


@pytest.mark.parametrize("ids", [("a/b", DID), (PID, "../x"), ("", DID), (PID, "")])
def test_the_document_prefix_refuses_a_path_in_an_id(ids):
    with pytest.raises(InvalidObjectKeyError):
        document_prefix(*ids)


@pytest.mark.parametrize("prefix", ["", "/", "a", "a//", "../", "a/../", "/a/", "a\\b/", "a/\x00/"])
def test_validate_prefix_refuses_what_is_not_a_safe_prefix_with_a_trailing_slash(
    prefix,
):
    with pytest.raises(InvalidObjectKeyError):
        validate_prefix(prefix)


@pytest.mark.parametrize(
    "prefix",
    [
        "projects/",
        f"projects/{PID}/",
        f"projects/{PID}/documents/",
        f"projects/{PID}/documents/{DID}/original.pdf/",
        f"projects/{PID}/other/{DID}/",
        f"files/{PID}/documents/{DID}/",
        "a/b/c/d/",
    ],
)
def test_validate_prefix_refuses_anything_but_a_document_prefix(prefix):
    with pytest.raises(InvalidObjectKeyError):
        validate_prefix(prefix)


def test_validate_prefix_returns_a_safe_prefix_unchanged():
    assert validate_prefix(PREFIX) == PREFIX


# ---- in memory --------------------------------------------------------------------------


def seeded_memory() -> InMemoryObjectStore:
    store = InMemoryObjectStore(app_env="local")
    for name in ("original.pdf", "original.docx", "original.json", "original.bin"):
        store.objects[PREFIX + name] = b"x"
        store.content_types[PREFIX + name] = "x/y"
    store.objects[f"projects/{PID}/documents/{OTHER}/original.pdf"] = b"keep"
    store.objects[f"projects/{PID}/documents/{DID}x/original.pdf"] = b"keep"
    return store


async def test_memory_deletes_every_object_of_the_document_and_nothing_else():
    store = seeded_memory()
    assert isinstance(store, ObjectStore)
    assert await store.delete_by_prefix(PREFIX) == 4
    assert sorted(store.objects) == sorted(
        [
            f"projects/{PID}/documents/{OTHER}/original.pdf",
            f"projects/{PID}/documents/{DID}x/original.pdf",
        ]
    )
    assert not any(key.startswith(PREFIX) for key in store.content_types)


async def test_memory_prefix_delete_is_idempotent():
    store = seeded_memory()
    await store.delete_by_prefix(PREFIX)
    assert await store.delete_by_prefix(PREFIX) == 0


@pytest.mark.parametrize("prefix", [f"projects/{PID}/documents/{DID}", "", "../"])
async def test_memory_refuses_a_prefix_without_a_trailing_slash(prefix):
    store = seeded_memory()
    with pytest.raises(InvalidObjectKeyError):
        await store.delete_by_prefix(prefix)
    assert len(store.objects) == 6


SHA = "a" * 40


def test_the_repository_keys_live_under_their_own_prefix_which_a_prefix_delete_accepts():
    prefix = repository_prefix(PID, DID)

    assert prefix == f"projects/{PID}/repositories/{DID}/"
    assert validate_prefix(prefix) == prefix
    assert repository_snapshot(PID, DID, SHA) == f"{prefix}{SHA}.tar.gz"


@pytest.mark.parametrize("sha", ["", "abc", "A" * 40, "g" * 40, "../" + "a" * 37, "a" * 41])
def test_a_snapshot_key_needs_a_full_hex_commit_id(sha):
    with pytest.raises(InvalidObjectKeyError):
        repository_snapshot(PID, DID, sha)


@pytest.mark.parametrize("ids", [("a/b", DID), (PID, "../x"), ("", DID), (PID, "")])
def test_the_repository_prefix_refuses_a_path_in_an_id(ids):
    with pytest.raises(InvalidObjectKeyError):
        repository_prefix(*ids)
