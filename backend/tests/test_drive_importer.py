"""Tier 1: the steps of a Drive import (``drive.importer``) without Postgres.

The order of the steps (the runner) is covered by ``test_api_drive_import_runner.py``. Here: constants, the key and
id builders, and the importer's branches over fake repositories and the in-memory store. Requirements: INT-GDUI-0004,
FR-GDUI-0017/0018, NFR-MAIN-0001.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from db import repositories
from db import sources as sources_repo
from drive import importer as imp
from drive.fake import TINY_PDF, FakeDriveGateway
from drive.gateway import DriveError
from drive.import_models import (
    DriveImportInput,
    FinishItemInput,
    WaitDocumentInput,
)
from drive.importer import DriveImportError, ItemTransientError, drive_document_id
from drive.reasons import Reason
from drive_import_offline_support import (
    CID,
    OTHER,
    PID,
    Repo,
    build,
    data,
    fake_item_of,
    make_item,
)
from logger_harness import events, fields
from storage import ObjectStoreError
from storage.keys import document_original, document_original_json
from storage.memory import InMemoryObjectStore


# ----------------------------------------------------------------- constants, ids
def test_a_file_is_tried_three_times():
    assert imp.ITEM_MAX_ATTEMPTS == 3


def test_ids_and_keys_are_deterministic():
    one = drive_document_id(CID, "fileid12345")
    assert one == drive_document_id(CID, "fileid12345")
    assert one != drive_document_id(CID, "fileid12346")
    assert one != drive_document_id(uuid.uuid4(), "fileid12345")
    assert document_original("p", "d") == "projects/p/documents/d/original.pdf"
    assert document_original_json("p", "d") == "projects/p/documents/d/original.json"
    with pytest.raises(ValueError, match="single non-empty path segment"):
        document_original_json("p", "../d")


# ------------------------------------------------------------ importer branches
@pytest.fixture
def pool():
    executor = ThreadPoolExecutor(2)
    yield executor
    executor.shutdown(wait=False)


@pytest.fixture
def store():
    return InMemoryObjectStore(app_env="local")


async def test_a_pdf_streams_to_the_store_hashed_and_asks_for_the_parse(monkeypatch, store, pool):
    importer, drive = build(store, pool)
    pdf = fake_item_of(drive, "application/pdf")
    item = make_item(file_id=pdf.id)
    repo = Repo(monkeypatch, item)

    result = await importer.drive_import_item(data(item, "pdf"), attempt=1)

    doc_id = drive_document_id(CID, pdf.id)
    assert (result.action, result.document_id) == ("parse", doc_id)
    key = document_original(str(PID), str(doc_id))
    assert store.objects[key] == TINY_PDF and store.content_types[key] == "application/pdf"
    [inserted] = repo.inserted
    assert inserted["content_hash"] == hashlib.sha256(TINY_PDF).hexdigest()
    assert (inserted["status"], inserted["size_bytes"]) == ("processing", len(TINY_PDF))
    assert repo.finished == []  # the runner finishes it after the parse


async def test_a_twin_in_the_same_source_links_to_the_stored_file_and_drops_its_object(monkeypatch, store, pool):
    importer, drive = build(store, pool)
    pdf = fake_item_of(drive, "application/pdf")
    item = make_item(file_id=pdf.id)
    repo = Repo(monkeypatch, item)
    other = uuid.uuid4()
    repo.duplicate_of = SimpleNamespace(id=other, status="parsed", source_id=CID)

    result = await importer.drive_import_item(data(item, "pdf"), attempt=1)

    assert result.action == "done"
    assert repo.finished == [
        {
            "state": "processed",
            "document_id": other,
            "error_reason": None,
            "error_step": None,
        }
    ]
    assert store.objects == {}  # no second copy


async def test_a_duplicate_of_a_failed_document_is_a_parse_error(monkeypatch, store, pool):
    importer, drive = build(store, pool)
    pdf = fake_item_of(drive, "application/pdf")
    item = make_item(file_id=pdf.id)
    repo = Repo(monkeypatch, item)
    repo.duplicate_of = SimpleNamespace(id=uuid.uuid4(), status="failed", source_id=CID)
    await importer.drive_import_item(data(item, "pdf"), attempt=1)
    assert (
        repo.finished[0]["state"],
        repo.finished[0]["error_reason"],
        repo.finished[0]["error_step"],
    ) == (
        "error",
        "parse_failed",
        "parse",
    )


async def test_a_retry_with_a_parsed_row_is_done_and_one_without_a_parse_runs_it(monkeypatch, store, pool):
    importer, drive = build(store, pool)
    pdf = fake_item_of(drive, "application/pdf")
    item = make_item(file_id=pdf.id)
    repo = Repo(monkeypatch, item, existing_doc=SimpleNamespace(status="parsed", source_id=CID))
    done = await importer.drive_import_item(data(item, "pdf"), attempt=1)
    assert done.action == "done" and repo.finished[0]["state"] == "processed"

    item2 = make_item(file_id=pdf.id)
    repo2 = Repo(monkeypatch, item2, existing_doc=SimpleNamespace(status="processing", source_id=CID))
    again = await importer.drive_import_item(data(item2, "pdf"), attempt=1)
    assert again.action == "parse" and repo2.finished == [] and store.objects == {}


async def test_a_retry_with_a_failed_row_ends_the_file_without_a_parse(monkeypatch, store, pool):
    """A resumed import reopens a file whose document failed already: a new parse would only find its bytes gone and
    write ``original_not_found`` over the document's own failure code."""

    importer, drive = build(store, pool)
    pdf = fake_item_of(drive, "application/pdf")
    item = make_item(file_id=pdf.id)
    own = drive_document_id(CID, pdf.id)
    repo = Repo(monkeypatch, item, existing_doc=SimpleNamespace(id=own, status="failed", source_id=CID))

    result = await importer.drive_import_item(data(item, "pdf"), attempt=1)

    assert result.action == "done"
    assert repo.finished == [
        {"state": "error", "document_id": own, "error_reason": "parse_failed", "error_step": "parse"}
    ]
    assert store.objects == {}


async def test_an_orphan_pdf_object_without_a_row_is_replaced(monkeypatch, store, pool):
    importer, drive = build(store, pool)
    pdf = fake_item_of(drive, "application/pdf")
    item = make_item(file_id=pdf.id)
    repo = Repo(monkeypatch, item)
    key = document_original(str(PID), str(drive_document_id(CID, pdf.id)))
    store.objects[key] = b"left by a killed attempt"

    result = await importer.drive_import_item(data(item, "pdf"), attempt=1)

    assert result.action == "parse" and store.objects[key] == TINY_PDF
    assert repo.inserted[0]["content_hash"] == hashlib.sha256(TINY_PDF).hexdigest()


async def test_a_stored_only_file_stores_no_file(monkeypatch, store, pool):
    """A file the app does not read is listed and ends ``stored``; its bytes are never downloaded or kept."""

    importer, drive = build(store, pool)
    drive.download_error = AssertionError("a stored-only file is never downloaded")
    image = fake_item_of(drive, "image/png")
    item = make_item(file_id=image.id, mime="image/png", category="images")
    repo = Repo(monkeypatch, item)

    result = await importer.drive_import_item(data(item, "stored"), attempt=1)

    assert result.action == "done" and store.objects == {}
    assert repo.finished[0]["state"] == "stored" and repo.inserted == []


async def test_a_google_file_stores_markdown_and_links_duplicates(monkeypatch, store, pool):
    importer, drive = build(store, pool)
    doc = fake_item_of(drive, "application/vnd.google-apps.document")
    item = make_item(file_id=doc.id, mime=doc.mime_type, category="google_docs")
    repo = Repo(monkeypatch, item)

    result = await importer.drive_import_item(data(item, "google"), attempt=1)

    doc_id = drive_document_id(CID, doc.id)
    assert (result.action, repo.finished[0]["state"]) == ("done", "processed")
    assert repo.finished[0]["document_id"] == doc_id
    raw = imp._encode_json(drive.read_google(doc.id, doc.mime_type))  # the Google answer: hashed, never stored
    assert json.loads(raw)
    [inserted] = repo.inserted
    assert inserted["markdown"].startswith("# ") and inserted["status"] == "parsed"
    assert inserted["content_hash"] == hashlib.sha256(raw).hexdigest()
    assert inserted["original_key"] == document_original_json(str(PID), str(doc_id))  # names no object
    assert "\x00" not in inserted["markdown"]
    assert "contentUri" not in raw.decode() and "googleusercontent" not in inserted["markdown"]

    # the same content already is a document: link it
    second = [i for i in drive.list_all("fake-synthetic-30").items if i.mime_type == doc.mime_type][1]
    item2 = make_item(file_id=second.id, mime=doc.mime_type, category="google_docs")
    repo2 = Repo(monkeypatch, item2)
    repo2.duplicate_of = SimpleNamespace(id=uuid.uuid4(), status="parsed", source_id=CID)
    await importer.drive_import_item(data(item2, "google"), attempt=1)
    assert repo2.finished[0]["document_id"] == repo2.duplicate_of.id
    assert store.objects == {}


async def test_a_google_document_stores_no_file(monkeypatch, store, pool):
    importer, drive = build(store, pool)
    doc = fake_item_of(drive, "application/vnd.google-apps.document")
    item = make_item(file_id=doc.id, mime=doc.mime_type, category="google_docs")
    repo = Repo(monkeypatch, item)

    await importer.drive_import_item(data(item, "google"), attempt=1)

    assert [f["state"] for f in repo.finished] == ["processed"] and len(repo.inserted) == 1
    assert store.objects == {}


@pytest.mark.parametrize(
    "case",
    [("application/vnd.google-apps.document", "google_docs", "google"), ("application/pdf", "pdf", "pdf")],
)
async def test_a_repeated_attempt_finds_the_row_and_writes_nothing_twice(monkeypatch, store, pool, case):
    """A claimed file whose document row (its own id, this source) is there ends ``processed``: Drive is not read
    again, nothing is inserted or stored."""

    mime, category, kind = case
    importer, drive = build(store, pool)
    drive.read_error = AssertionError("Google is not read again")
    drive.download_error = AssertionError("Drive is not read again")
    found = fake_item_of(drive, mime)
    item = make_item(file_id=found.id, mime=mime, category=category)
    item.state = "processing"  # the attempt before claimed it
    own = drive_document_id(CID, found.id)
    repo = Repo(monkeypatch, item, existing_doc=SimpleNamespace(id=own, status="parsed", source_id=CID))

    result = await importer.drive_import_item(data(item, kind), attempt=2)

    assert result.action == "done"
    assert [(f["state"], f["document_id"]) for f in repo.finished] == [("processed", own)]
    assert repo.inserted == [] and store.objects == {}


async def test_converted_markdown_over_the_cap_is_a_convert_error(monkeypatch, store, pool):
    """The output size cap (03 handoff): oversize -> ``convert_failed`` / ``convert``."""

    importer, drive = build(store, pool, max_markdown_bytes=10)
    doc = fake_item_of(drive, "application/vnd.google-apps.document")
    item = make_item(file_id=doc.id, mime=doc.mime_type, category="google_docs")
    repo = Repo(monkeypatch, item)

    result = await importer.drive_import_item(data(item, "google"), attempt=1)

    assert result.action == "done" and repo.inserted == []
    assert (repo.finished[0]["error_reason"], repo.finished[0]["error_step"]) == (
        "convert_failed",
        "convert",
    )
    assert imp.MAX_MARKDOWN_BYTES == 5 * 1024 * 1024
    assert store.objects == {}


async def test_a_malformed_google_payload_is_a_convert_error(monkeypatch, store, pool):
    importer, drive = build(store, pool)
    drive.payload = []
    doc = fake_item_of(drive, "application/vnd.google-apps.document")
    item = make_item(file_id=doc.id, mime=doc.mime_type, category="google_docs")
    repo = Repo(monkeypatch, item)
    await importer.drive_import_item(data(item, "google"), attempt=1)
    assert repo.finished[0]["error_reason"] == "convert_failed"


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (DriveError(Reason.NO_ACCESS), "no_access"),
        (DriveError(Reason.SETUP_ERROR), "unknown_error"),
        (DriveError(Reason.TOO_SLOW), "unknown_error"),
    ],
)
async def test_permanent_drive_errors_end_the_file_at_once(monkeypatch, store, pool, error, reason):
    importer, drive = build(store, pool)
    drive.download_error = error
    pdf = fake_item_of(drive, "application/pdf")
    item = make_item(file_id=pdf.id)
    repo = Repo(monkeypatch, item)
    result = await importer.drive_import_item(data(item, "pdf"), attempt=1)
    assert result.action == "done"
    assert (repo.finished[0]["error_reason"], repo.finished[0]["error_step"]) == (
        reason,
        "download",
    )
    assert store.objects == {}


async def test_a_transient_error_retries_then_the_last_attempt_records_it(monkeypatch, store, pool, caplog):
    caplog.set_level("INFO")
    importer, drive = build(store, pool)
    drive.download_error = DriveError(Reason.DRIVE_UNAVAILABLE, http_status=503)
    pdf = fake_item_of(drive, "application/pdf")
    item = make_item(file_id=pdf.id, name="Secret plan.pdf")
    repo = Repo(monkeypatch, item)

    for attempt in (1, 2):
        with pytest.raises(ItemTransientError) as raised:
            await importer.drive_import_item(data(item, "pdf"), attempt=attempt)
        assert str(raised.value) == "drive_unavailable:download"
    assert repo.finished == []

    result = await importer.drive_import_item(data(item, "pdf"), attempt=3)
    assert result.action == "done"
    assert (repo.finished[0]["error_reason"], repo.finished[0]["error_step"]) == (
        "drive_unavailable",
        "download",
    )
    [logged] = events(caplog, "drive.import.file_failed")
    expected = {
        "project_id": str(PID),
        "connection_id": str(CID),
        "file_id": pdf.id,
        "mime_type": "application/pdf",
        "step": "download",
        "reason": "drive_unavailable",
    }
    assert {k: fields(logged)[k] for k in expected} == expected
    assert "Secret plan" not in caplog.text


async def test_a_store_failure_is_store_failed_after_retries_and_leaves_no_object(monkeypatch, pool):
    class Broken(InMemoryObjectStore):
        async def open_writer(self, *_args, **_kwargs):
            raise ObjectStoreError("secret store text")

    store = Broken(app_env="local")
    importer, drive = build(store, pool)
    pdf = fake_item_of(drive, "application/pdf")
    item = make_item(file_id=pdf.id)
    repo = Repo(monkeypatch, item)
    with pytest.raises(ItemTransientError) as raised:
        await importer.drive_import_item(data(item, "pdf"), attempt=1)
    assert str(raised.value) == "store_failed:store"
    assert "secret" not in str(raised.value)
    await importer.drive_import_item(data(item, "pdf"), attempt=3)
    assert repo.finished[0]["error_reason"] == "store_failed"
    assert store.objects == {}


async def test_a_failed_stream_aborts_the_writer_so_no_partial_object_stays(monkeypatch, store, pool):
    class Dies(FakeDriveGateway):
        def iter_download(self, *_args, **_kwargs):
            yield b"first chunk"
            raise DriveError(Reason.DRIVE_UNAVAILABLE)

    importer, drive = build(store, pool, Dies(app_env="local", file_delay_s=0, role="worker"))
    pdf = fake_item_of(drive, "application/pdf")
    item = make_item(file_id=pdf.id)
    Repo(monkeypatch, item)
    with pytest.raises(ItemTransientError):
        await importer.drive_import_item(data(item, "pdf"), attempt=1)
    assert store.objects == {}


async def test_a_deleted_or_failed_connection_or_a_finished_file_is_quiet(monkeypatch, store, pool):
    importer, drive = build(store, pool)
    pdf = fake_item_of(drive, "application/pdf")
    for state in ("failed", "done", "listing"):
        item = make_item(file_id=pdf.id)
        repo = Repo(monkeypatch, item, state=state)
        result = await importer.drive_import_item(data(item, "pdf"), attempt=1)
        assert result.action == "done" and repo.finished == [] and repo.inserted == []
    item = make_item(file_id=pdf.id)
    repo = Repo(monkeypatch, item)
    repo.connection = None
    result = await importer.drive_import_item(data(item, "pdf"), attempt=1)
    assert result.action == "done" and repo.finished == [] and store.objects == {}
    item = make_item(file_id=pdf.id)
    item.state = "processed"
    repo = Repo(monkeypatch, item)
    result = await importer.drive_import_item(data(item, "pdf"), attempt=1)
    assert result.action == "done" and repo.finished == [] and store.objects == {}


async def test_an_unexpected_error_leaves_as_a_fixed_code_and_logs_only_its_type(monkeypatch, store, pool, caplog):
    caplog.set_level("INFO")
    importer, _ = build(store, pool)

    async def boom(*args, **kwargs):
        raise RuntimeError("INSERT ... name='Secret Plan.pdf'")

    monkeypatch.setattr(sources_repo, "get_connection", boom)
    with pytest.raises(DriveImportError) as raised:
        await importer.drive_list(SimpleNamespace(project_id=PID, connection_id=CID))
    assert str(raised.value) == "internal_error"
    assert raised.value.__context__ is None or raised.value.__suppress_context__
    assert "Secret Plan" not in caplog.text
    [logged] = events(caplog, "drive.import.activity_failed")
    assert fields(logged)["error_type"] == "RuntimeError"
    assert fields(logged)["activity"] == "drive_list"


async def test_finish_item_for_an_already_final_file_changes_nothing(monkeypatch, store, pool):
    importer, _ = build(store, pool)
    item = make_item()
    item.state = "error"
    repo = Repo(monkeypatch, item)
    await importer.drive_finish_item(
        FinishItemInput(project_id=PID, connection_id=CID, item_id=item.id, state="processed")
    )
    assert repo.finished == []


# ------------------------------------------- shared documents still being parsed
async def test_a_duplicate_of_a_processing_document_stays_pending_and_waits(monkeypatch, store, pool):
    importer, drive = build(store, pool)
    pdf = fake_item_of(drive, "application/pdf")
    item = make_item(file_id=pdf.id)
    repo = Repo(monkeypatch, item)
    other = uuid.uuid4()
    repo.duplicate_of = SimpleNamespace(id=other, status="processing", source_id=CID)

    result = await importer.drive_import_item(data(item, "pdf"), attempt=1)

    assert (result.action, result.document_id) == ("wait", other)
    assert repo.finished == [] and item.state == "processing"  # claimed, waiting
    assert store.objects == {}


async def test_the_wait_returns_the_final_status(monkeypatch, store, pool):
    importer, _ = build(store, pool)
    importer._wait_interval = 0.01
    states = iter(["processing", "processing", "parsed"])

    async def state(session, project_id, document_id):
        return SimpleNamespace(status=next(states))

    monkeypatch.setattr(repositories, "get_document_state", state)
    arg = WaitDocumentInput(project_id=PID, document_id=uuid.uuid4())
    done = await importer.drive_wait_document(arg)
    assert done.status == "parsed"

    async def failed(session, project_id, document_id):
        return SimpleNamespace(status="failed")

    monkeypatch.setattr(repositories, "get_document_state", failed)
    assert (await importer.drive_wait_document(arg)).status == "failed"

    async def gone(session, project_id, document_id):
        return None

    monkeypatch.setattr(repositories, "get_document_state", gone)
    assert (await importer.drive_wait_document(arg)).status == "failed"

    async def stuck(session, project_id, document_id):
        return SimpleNamespace(status="processing")

    monkeypatch.setattr(repositories, "get_document_state", stuck)
    monkeypatch.setattr(imp, "WAIT_LIMIT_SECONDS", 0.05)
    assert (await importer.drive_wait_document(arg)).status == "timeout"


async def test_a_lost_parse_marks_its_own_processing_document_failed(monkeypatch, store, pool):
    importer, _ = build(store, pool)
    item = make_item()
    repo = Repo(monkeypatch, item)
    own = drive_document_id(CID, item.external_id)
    marked = []

    async def state(session, project_id, document_id):
        return SimpleNamespace(status="processing")

    async def mark(session, project_id, document_id, code):
        marked.append((document_id, code))

    monkeypatch.setattr(repositories, "get_document_state", state)
    monkeypatch.setattr(repositories, "mark_failed", mark)
    args = {
        "project_id": PID,
        "connection_id": CID,
        "item_id": item.id,
        "state": "error",
        "reason": "parse_failed",
        "step": "parse",
    }
    await importer.drive_finish_item(FinishItemInput(document_id=own, **args))
    assert marked == [(own, "internal_error")]
    assert repo.finished[0]["error_reason"] == "parse_failed"

    # a document of another flow (upload, other file) is never touched
    item.state = "pending"
    marked.clear()
    await importer.drive_finish_item(FinishItemInput(document_id=uuid.uuid4(), **args))
    assert marked == []


# ------------------------------------- sources-ux: claim, fence, duplicate, finish
async def test_a_file_is_claimed_before_work_and_a_retry_claims_it_again(monkeypatch, store, pool):
    importer, drive = build(store, pool)
    pdf = fake_item_of(drive, "application/pdf")
    item = make_item(file_id=pdf.id)
    repo = Repo(monkeypatch, item)
    await importer.drive_import_item(data(item, "pdf"), attempt=1)
    assert repo.claims == 1 and item.state == "processing"

    # a stopped process left the file ``processing``; the next attempt continues
    store.objects.clear()
    result = await importer.drive_import_item(data(item, "pdf"), attempt=2)
    assert repo.claims == 2 and result.action == "parse"
    assert len(store.objects) == 1


async def test_a_removed_or_final_file_is_never_claimed_or_written(monkeypatch, store, pool):
    importer, drive = build(store, pool)
    pdf = fake_item_of(drive, "application/pdf")
    for state in ("duplicate", "stored", "skipped", "error"):
        item = make_item(file_id=pdf.id)
        item.state = state
        repo = Repo(monkeypatch, item)
        result = await importer.drive_import_item(data(item, "pdf"), attempt=1)
        assert result.action == "done" and repo.claims == 0 and repo.inserted == []
    assert store.objects == {}


async def test_the_fence_drops_a_pdf_whose_source_was_removed_during_the_download(monkeypatch, store, pool):
    importer, drive = build(store, pool)
    pdf = fake_item_of(drive, "application/pdf")
    item = make_item(file_id=pdf.id)
    repo = Repo(monkeypatch, item)
    repo.removed_at_fence = True

    result = await importer.drive_import_item(data(item, "pdf"), attempt=1)

    assert result.action == "done"
    assert repo.inserted == [] and repo.finished == []  # no document row, no state
    assert store.objects == {}  # the own object is deleted


async def test_the_fence_keeps_an_object_that_a_document_row_owns(monkeypatch, store, pool):
    importer, drive = build(store, pool)
    pdf = fake_item_of(drive, "application/pdf")
    item = make_item(file_id=pdf.id)
    repo = Repo(monkeypatch, item)
    repo.removed_at_fence = True
    rows = iter([None, SimpleNamespace(status="parsed", source_id=OTHER)])

    async def state(session, project_id, document_id):
        return next(rows)  # none at the start, a handed-over row at the fence

    monkeypatch.setattr(repositories, "get_document_state", state)
    await importer.drive_import_item(data(item, "pdf"), attempt=1)
    assert len(store.objects) == 1 and repo.inserted == []


async def test_the_fence_drops_a_google_file_whose_source_was_removed(monkeypatch, store, pool):
    importer, drive = build(store, pool)
    doc = fake_item_of(drive, "application/vnd.google-apps.document")
    item = make_item(file_id=doc.id, mime=doc.mime_type, category="google_docs")
    repo = Repo(monkeypatch, item)
    repo.removed_at_fence = True

    result = await importer.drive_import_item(data(item, "google"), attempt=1)

    assert result.action == "done" and repo.inserted == [] and repo.finished == []
    assert store.objects == {}


async def test_the_insert_names_the_source_as_the_holder(monkeypatch, store, pool):
    importer, drive = build(store, pool)
    pdf = fake_item_of(drive, "application/pdf")
    doc = fake_item_of(drive, "application/vnd.google-apps.document")
    for kind, found, mime in (
        ("pdf", pdf, "application/pdf"),
        ("google", doc, doc.mime_type),
    ):
        item = make_item(file_id=found.id, mime=mime)
        repo = Repo(monkeypatch, item)
        await importer.drive_import_item(data(item, kind), attempt=1)
        assert repo.inserted[0]["source_id"] == CID


@pytest.mark.parametrize("status", ["parsed", "failed", "processing", "uploaded"])
@pytest.mark.parametrize("holder", [OTHER, None], ids=["other-source", "no-holder"])
async def test_content_held_by_another_source_is_a_duplicate_at_once(monkeypatch, store, pool, status, holder):
    """SD6: content Failed in a Local batch is a duplicate too; no wait, no parse."""

    importer, drive = build(store, pool)
    pdf = fake_item_of(drive, "application/pdf")
    item = make_item(file_id=pdf.id)
    repo = Repo(monkeypatch, item)
    other = uuid.uuid4()
    repo.duplicate_of = SimpleNamespace(id=other, status=status, source_id=holder)

    result = await importer.drive_import_item(data(item, "pdf"), attempt=1)

    assert result.action == "done"
    assert repo.finished == [
        {
            "state": "duplicate",
            "document_id": other,
            "error_reason": None,
            "error_step": None,
        }
    ]
    assert store.objects == {}  # no second copy


async def test_a_google_file_held_by_another_source_is_a_duplicate(monkeypatch, store, pool):
    importer, drive = build(store, pool)
    doc = fake_item_of(drive, "application/vnd.google-apps.document")
    item = make_item(file_id=doc.id, mime=doc.mime_type, category="google_docs")
    repo = Repo(monkeypatch, item)
    other = uuid.uuid4()
    repo.duplicate_of = SimpleNamespace(id=other, status="parsed", source_id=OTHER)
    await importer.drive_import_item(data(item, "google"), attempt=1)
    assert [(f["state"], f["document_id"]) for f in repo.finished] == [("duplicate", other)]
    assert store.objects == {}


async def test_a_twin_in_the_same_folder_keeps_the_one_stored_files_state(monkeypatch, store, pool):
    """SD9: the same holder is unchanged: processed, parse error, or wait."""

    importer, drive = build(store, pool)
    pdf = fake_item_of(drive, "application/pdf")
    seen = []
    for status in ("parsed", "failed", "processing"):
        item = make_item(file_id=pdf.id)
        repo = Repo(monkeypatch, item)
        repo.duplicate_of = SimpleNamespace(id=uuid.uuid4(), status=status, source_id=CID)
        result = await importer.drive_import_item(data(item, "pdf"), attempt=1)
        seen.append((result.action, [f["state"] for f in repo.finished]))
    assert seen == [("done", ["processed"]), ("done", ["error"]), ("wait", [])]


async def test_an_own_id_row_held_by_another_source_is_linked_and_its_object_kept(monkeypatch, store, pool):
    importer, drive = build(store, pool)
    pdf = fake_item_of(drive, "application/pdf")
    item = make_item(file_id=pdf.id)
    own = drive_document_id(CID, pdf.id)
    repo = Repo(
        monkeypatch,
        item,
        existing_doc=SimpleNamespace(id=own, status="parsed", source_id=OTHER),
    )
    key = document_original(str(PID), str(own))
    store.objects[key] = b"the holder's object"

    result = await importer.drive_import_item(data(item, "pdf"), attempt=1)

    assert result.action == "done" and repo.inserted == []  # no stream, no insert
    assert [(f["state"], f["document_id"]) for f in repo.finished] == [("duplicate", own)]
    assert store.objects == {key: b"the holder's object"}


async def test_finish_and_the_last_failed_attempt_accept_a_processing_file(monkeypatch, store, pool):
    importer, _ = build(store, pool)
    item = make_item()
    item.state = "processing"
    repo = Repo(monkeypatch, item)
    await importer.drive_finish_item(
        FinishItemInput(project_id=PID, connection_id=CID, item_id=item.id, state="processed")
    )
    assert [f["state"] for f in repo.finished] == ["processed"]

    item2 = make_item()
    item2.state = "processing"
    repo2 = Repo(monkeypatch, item2)
    await importer._finish_error(data(item2, "pdf"), "unknown_error", "download")
    assert [f["state"] for f in repo2.finished] == ["error"]


# ----------------------------------------------- review-03: M1 guards, m5 statuses
async def test_a_google_content_duplicate_links_the_content_when_another_source_holds_the_own_id(
    monkeypatch, store, pool
):
    """M1: the own-id row is held by another source and the content matches a third
    document: the file is a duplicate of that third document; nothing is stored."""

    importer, drive = build(store, pool)
    doc = fake_item_of(drive, "application/vnd.google-apps.document")
    item = make_item(file_id=doc.id, mime=doc.mime_type, category="google_docs")
    own = drive_document_id(CID, doc.id)
    repo = Repo(
        monkeypatch,
        item,
        existing_doc=SimpleNamespace(id=own, status="parsed", source_id=OTHER),
    )
    third = uuid.uuid4()
    repo.duplicate_of = SimpleNamespace(id=third, status="parsed", source_id=OTHER)

    await importer.drive_import_item(data(item, "google"), attempt=1)

    assert store.objects == {}
    assert [(f["state"], f["document_id"]) for f in repo.finished] == [("duplicate", third)]


async def test_a_google_content_duplicate_without_an_own_row_is_a_duplicate(monkeypatch, store, pool):
    importer, drive = build(store, pool)
    doc = fake_item_of(drive, "application/vnd.google-apps.document")
    item = make_item(file_id=doc.id, mime=doc.mime_type, category="google_docs")
    repo = Repo(monkeypatch, item)
    repo.duplicate_of = SimpleNamespace(id=uuid.uuid4(), status="parsed", source_id=OTHER)
    await importer.drive_import_item(data(item, "google"), attempt=1)
    assert store.objects == {} and repo.finished[0]["state"] == "duplicate"


async def test_a_pdf_content_duplicate_keeps_an_object_that_a_row_owns(monkeypatch, store, pool):
    importer, drive = build(store, pool)
    pdf = fake_item_of(drive, "application/pdf")
    item = make_item(file_id=pdf.id)
    own = drive_document_id(CID, pdf.id)
    repo = Repo(monkeypatch, item)
    rows = iter([None, SimpleNamespace(id=own, status="parsed", source_id=OTHER)])

    async def state(session, project_id, document_id):
        return next(rows)  # none at the start, a row at the guard (a race)

    monkeypatch.setattr(repositories, "get_document_state", state)
    repo.duplicate_of = SimpleNamespace(id=uuid.uuid4(), status="parsed", source_id=OTHER)
    await importer.drive_import_item(data(item, "pdf"), attempt=1)
    assert len(store.objects) == 1 and repo.finished[0]["state"] == "duplicate"


async def test_the_google_fence_writes_nothing_when_another_source_holds_the_own_id(monkeypatch, store, pool):
    importer, drive = build(store, pool)
    doc = fake_item_of(drive, "application/vnd.google-apps.document")
    item = make_item(file_id=doc.id, mime=doc.mime_type, category="google_docs")
    repo = Repo(
        monkeypatch,
        item,
        existing_doc=SimpleNamespace(status="parsed", source_id=OTHER),
    )
    repo.removed_at_fence = True
    await importer.drive_import_item(data(item, "google"), attempt=1)
    assert store.objects == {} and repo.inserted == [] and repo.finished == []


@pytest.mark.parametrize("status", ["ingested", "partially_ingested"])
async def test_every_processed_status_is_done_on_a_retry_and_for_a_twin(monkeypatch, store, pool, status):
    """m5: ``parsed``, ``ingested`` and ``partially_ingested`` all count as processed."""

    importer, drive = build(store, pool)
    pdf = fake_item_of(drive, "application/pdf")
    item = make_item(file_id=pdf.id)
    repo = Repo(monkeypatch, item, existing_doc=SimpleNamespace(status=status, source_id=CID))
    result = await importer.drive_import_item(data(item, "pdf"), attempt=1)
    assert result.action == "done" and repo.finished[0]["state"] == "processed"

    twin = make_item(file_id=pdf.id)
    repo2 = Repo(monkeypatch, twin)
    repo2.duplicate_of = SimpleNamespace(id=uuid.uuid4(), status=status, source_id=CID)
    result = await importer.drive_import_item(data(twin, "pdf"), attempt=1)
    assert result.action == "done" and repo2.finished[0]["state"] == "processed"


# ------------------------------------------------- the files the owner unchecked
async def _listed(monkeypatch, store, pool, exclude, caplog=None):
    """Run the listing step over the fake Drive; returns (result, the item ids that were stored)."""

    importer, _ = build(store, pool)
    stored: list[str] = []

    async def get_connection(_session, _project_id, _connection_id):
        return SimpleNamespace(id=CID, state="listing", external_id="fake-synthetic-30")

    async def locked(_session, _project_id, _connection_id):
        return SimpleNamespace(state="listing")

    async def upsert(_session, _connection_id, _project_id, items):
        stored.extend(item.id for item in items)

    async def set_state(_session, _connection_id, _state, **_kw):
        return None

    monkeypatch.setattr(sources_repo, "get_connection", get_connection)
    monkeypatch.setattr(sources_repo, "upsert_items", upsert)
    monkeypatch.setattr(sources_repo, "set_connection_state", set_state)
    monkeypatch.setattr(imp.DriveImporter, "_lock", staticmethod(locked))
    arg = DriveImportInput(project_id=PID, connection_id=CID, exclude=exclude)
    return await importer.drive_list(arg), stored


async def test_the_listing_skips_the_excluded_files(monkeypatch, store, pool, caplog):
    caplog.set_level("INFO")
    everything = [i.id for i in FakeDriveGateway(app_env="local").list_all("fake-synthetic-30").items]
    skipped = [everything[0], everything[7], "not-in-this-folder"]
    result, stored = await _listed(monkeypatch, store, pool, skipped)
    assert result.outcome == "listed" and result.files == len(everything) - 2
    assert stored == [i for i in everything if i not in skipped]
    [logged] = events(caplog, "drive.import.listed")
    assert fields(logged)["excluded"] == 2 and fields(logged)["file_count"] == len(everything) - 2
    assert everything[0] not in caplog.text


async def test_the_listing_without_exclude_stores_every_file(monkeypatch, store, pool):
    everything = [i.id for i in FakeDriveGateway(app_env="local").list_all("fake-synthetic-30").items]
    result, stored = await _listed(monkeypatch, store, pool, [])
    assert result.files == len(everything) and stored == everything


def test_the_exclude_rides_in_the_listing_input():
    ids = ["a1", "b-2", "c_3"]
    first = DriveImportInput(project_id=PID, connection_id=CID, exclude=ids)
    assert DriveImportInput.model_validate_json(first.model_dump_json()).exclude == ids
    assert DriveImportInput(project_id=PID, connection_id=CID).exclude == []
