"""Tier 1: ``DELETE /projects/{pid}/sources/{sid}`` (INT-SRC-0003, SPECS 4.3 and 5).

Requirements: INT-SRC-0003, FR-SRC-0016/0017/0019, NFR-REL-0003, NFR-PERF-0003,
NFR-SEC-0002, NFR-MAIN-0002. The removal rows are ``FakeBatches`` (the real hand-over
and key rules are covered by ``test_db_removal_*``); what is tested here is the router:
the order of the steps, the retry, the deletes and the answers.
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest

from api.routers import source_removal
from db import removal
from db.batches import LockTimeoutError
from db.removal import RevisionChainError
from logger_harness import events, fields
from specflow_api_support import PDF, bearer
from test_specflow_api_batches import code, end, project, start, url

ALICE = "alice@example.com"


async def delete(harness, pid, sid, email=ALICE):
    return await harness.client.delete(url(pid, f"/{sid}"), headers=bearer(email))


def put_doc(harness, pid, source, name, *, status="parsed", content=None):
    """A document held by ``source`` with its object in the store and an item for it."""

    did = uuid.uuid4()
    doc = harness.repo.documents[did] = SimpleNamespace(
        id=did,
        project_id=uuid.UUID(pid),
        content_hash=content or str(did),
        original_filename=name,
        size_bytes=5,
        uploaded_by=None,
        status=status,
        error=None,
        markdown=None,
        created_at=None,
        media_type="application/pdf",
        source_id=source.id,
        updated_at=datetime.now(UTC),
    )
    harness.store.objects[did] = PDF
    harness.batches.add_item(source, name, document=doc)
    return doc


async def batch_of(harness, pid, files=3):
    """An ended upload batch with ``files`` parsed documents (through the API)."""

    sid = (await start(harness, pid, files)).json()["source"]["id"]
    source = harness.batches.sources[uuid.UUID(sid)]
    for n in range(files):
        put_doc(harness, pid, source, f"f{n}.pdf")
    await end(harness, pid, sid)
    return source


def trace(harness, monkeypatch):
    """Record the order of the steps around the commit."""

    order: list[str] = []
    armed = {"on": False}  # the membership check's own transaction is not part of the order
    runtime, parses, store = harness.runtime, harness.parses, harness.store
    real_tx = runtime.transaction

    @asynccontextmanager
    async def tx():
        async with real_tx() as session:
            try:
                yield session
            except BaseException:
                if armed["on"]:
                    order.append("rollback")
                raise
        if armed["on"]:
            order.append("commit")

    imports = runtime.drive_imports
    enqueue, cancel, delete_object = (
        parses.enqueue,
        imports.cancel,
        store.delete_many,
    )

    async def started(session, project_id, document_id):
        order.append("queue_parse")
        return await enqueue(session, project_id, document_id)

    async def cancelled(connection_id):
        order.append("terminate")
        return await cancel(connection_id)

    async def deleted(document_ids):
        order.append("delete")
        return await delete_object(document_ids)

    remove_source = harness.batches.remove_source

    async def removing(*a, **k):
        armed["on"] = True
        order.append("db")
        return await remove_source(*a, **k)

    monkeypatch.setattr(runtime, "transaction", tx)
    monkeypatch.setattr(parses, "enqueue", started)
    monkeypatch.setattr(imports, "cancel", cancelled)
    monkeypatch.setattr(store, "delete_many", deleted)

    monkeypatch.setattr(removal, "remove_source", removing)
    return order


# ---- success ------------------------------------------------------------------------


async def test_removing_a_batch_is_204_and_leaves_no_row_or_object(harness, caplog):
    pid = await project(harness)
    source = await batch_of(harness, pid, 3)
    keys = {d.id for d in harness.repo.documents.values()}
    assert keys <= set(harness.store.objects)
    with caplog.at_level("INFO"):
        response = await delete(harness, pid, source.id)
    assert response.status_code == 204 and response.content == b""
    assert not harness.repo.documents and not harness.store.objects
    assert source.id not in harness.batches.sources and not harness.batches.items
    assert harness.batches.removed[uuid.UUID(pid)] == 3  # FR-SRC-0018: the counter
    status = (await harness.client.get(url(pid, "?batches=1"), headers=bearer())).json()
    assert (status["sources"], status["removed_files"]) == ([], 3)
    [started] = events(caplog, "api.source.remove_started")
    [done] = events(caplog, "api.source.removed")
    assert set(fields(started)) >= {"user_id", "project_id", "source_id"}
    logged = fields(done)
    assert (logged["kind"], logged["file_count"], logged["handed_over"]) == ("upload", 3, 0)
    assert logged["outcome"] == "removed" and "duration_ms" in logged
    assert logged["source_id"] == str(source.id) and logged["project_id"] == pid


async def test_a_removal_queues_no_parse(harness):
    pid = await project(harness)
    source = await batch_of(harness, pid, 2)
    harness.parses.calls.clear()
    harness.parses.fail = RuntimeError("database down")  # a removal of uploaded files must not touch it
    response = await delete(harness, pid, source.id)
    assert response.status_code == 204
    assert harness.parses.calls == []
    assert not harness.repo.documents and not harness.store.objects


async def test_the_drive_import_is_cancelled_before_the_objects_are_deleted(harness, monkeypatch):
    pid = await project(harness)
    drive = harness.batches.add_source(uuid.UUID(pid), kind="gdrive")
    for n in range(3):
        put_doc(harness, pid, drive, f"f{n}.pdf")
    harness.runtime.drive_imports.running.add(drive.id)
    seen: list[str] = []
    cancel, delete_object = harness.runtime.drive_imports.cancel, harness.store.delete_many

    async def cancelled(connection_id):
        seen.append("drive.cancel")
        return await cancel(connection_id)

    async def deleted(document_ids):
        seen.append(f"store.delete_many:{len(document_ids)}")
        return await delete_object(document_ids)

    monkeypatch.setattr(harness.runtime.drive_imports, "cancel", cancelled)
    monkeypatch.setattr(harness.store, "delete_many", deleted)
    assert (await delete(harness, pid, drive.id)).status_code == 204
    assert seen == ["drive.cancel", "store.delete_many:3"]  # one batch
    assert not harness.store.objects


async def test_the_after_commit_steps_run_in_the_spec_order(harness, monkeypatch):
    """R09: terminate the import -> start the re-reads -> delete the objects -> 204."""

    pid = await project(harness)
    drive = harness.batches.add_source(uuid.UUID(pid), kind="gdrive")
    other = harness.batches.add_source(uuid.UUID(pid), kind="gdrive")
    gone = put_doc(harness, pid, drive, "gone.pdf")
    shared = put_doc(harness, pid, drive, "shared.pdf", status="uploaded")
    harness.batches.add_item(other, "shared.pdf", document=shared)  # the second lister
    harness.runtime.drive_imports.running.add(drive.id)  # its import still runs
    order = trace(harness, monkeypatch)
    response = await delete(harness, pid, drive.id)
    assert response.status_code == 204
    assert order == [
        "db",
        "commit",
        "terminate",
        "queue_parse",
        "commit",  # the parse is queued in a transaction of its own
        "delete",
    ]
    assert harness.runtime.drive_imports.cancelled == [drive.id]
    assert gone.id not in harness.store.objects
    assert shared.id in harness.store.objects  # handed over: its file survives
    assert (shared.source_id, shared.status) == (other.id, "processing")
    assert harness.parses.calls == [shared.id]


async def test_an_upload_batch_terminates_nothing(harness):
    pid = await project(harness)
    source = await batch_of(harness, pid, 1)
    assert (await delete(harness, pid, source.id)).status_code == 204
    assert harness.runtime.drive_imports.cancelled == []


@pytest.mark.parametrize(
    ("failure", "outcome"), [("terminate", "failed"), ("not_running", "not_running"), ("none", "cancelled")]
)
async def test_a_failed_or_missing_terminate_never_changes_the_answer(harness, caplog, failure, outcome):
    pid = await project(harness)
    drive = harness.batches.add_source(uuid.UUID(pid), kind="gdrive")
    put_doc(harness, pid, drive, "a.pdf")
    if failure != "not_running":
        harness.runtime.drive_imports.running.add(drive.id)
    if failure == "terminate":
        harness.runtime.drive_imports.cancel_error = RuntimeError("cancel failed secret-text")
    with caplog.at_level("INFO"):
        response = await delete(harness, pid, drive.id)
    assert response.status_code == 204 and not harness.repo.documents
    [record] = events(caplog, "api.source.drive_terminate")
    assert fields(record)["outcome"] == outcome
    assert fields(record)["error_type"] == ("RuntimeError" if failure == "terminate" else None)
    assert "secret-text" not in caplog.text
    assert not harness.store.objects  # the objects were still deleted


async def test_a_reparse_start_that_fails_marks_the_document_failed_and_still_204(harness):
    pid = await project(harness)
    drive = harness.batches.add_source(uuid.UUID(pid), kind="gdrive")
    other = harness.batches.add_source(uuid.UUID(pid), kind="gdrive")
    shared = put_doc(harness, pid, drive, "shared.pdf", status="uploaded")
    harness.batches.add_item(other, "shared.pdf", document=shared)
    harness.parses.fail = RuntimeError("database down")
    response = await delete(harness, pid, drive.id)
    assert response.status_code == 204
    assert (shared.status, shared.error) == ("failed", "workflow_start_failed")


# ---- the deletes of the waiting files ----------------------------------------------------


async def test_the_waiting_files_are_deleted_before_the_answer(harness, monkeypatch):
    pid = await project(harness)
    source = await batch_of(harness, pid, 3)
    order: list[str] = []
    real = harness.store.delete_many

    async def delete_object(document_ids):
        await real(document_ids)
        order.append(f"deleted:{len(document_ids)}")

    async def watched(scope, receive, send):
        async def sending(message):
            if message["type"] == "http.response.start":
                order.append(f"answer:{message['status']}")
            await send(message)

        await harness.app(scope, receive, sending)

    monkeypatch.setattr(harness.store, "delete_many", delete_object)
    monkeypatch.setattr(source_removal, "DELETE_BATCH", 2)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=watched), base_url="http://test") as client:
        response = await client.delete(url(pid, f"/{source.id}"), headers=bearer(ALICE))
    assert response.status_code == 204
    assert order == ["deleted:2", "deleted:1", "answer:204"]  # batches of the files, then the answer
    assert not harness.store.objects


async def test_only_the_documents_that_have_a_waiting_file_are_deleted(harness, monkeypatch):
    """Review M1: most removed documents were parsed and have no file; no delete is spent on them."""

    pid = await project(harness)
    source = await batch_of(harness, pid, 3)
    ids = sorted(harness.repo.documents)
    parsed, waiting = ids[:2], ids[2:]
    for document_id in parsed:
        del harness.store.objects[document_id]  # their parse deleted the bytes
    calls: list[list] = []
    real = harness.store.delete_many

    async def delete_many(document_ids):
        calls.append(list(document_ids))
        await real(document_ids)

    monkeypatch.setattr(harness.store, "delete_many", delete_many)
    assert (await delete(harness, pid, source.id)).status_code == 204
    assert calls == [waiting]
    assert not harness.store.objects


async def test_a_delete_that_fails_is_logged_with_counts_only_and_the_answer_stays_204(harness, monkeypatch, caplog):
    pid = await project(harness)
    source = await batch_of(harness, pid, 3)
    first = min(d.id for d in harness.repo.documents.values())

    async def delete_object(document_ids):
        raise OSError("store 503")

    monkeypatch.setattr(harness.store, "delete_many", delete_object)
    with caplog.at_level("INFO"):
        assert (await delete(harness, pid, source.id)).status_code == 204
    [failed] = events(caplog, "api.source.delete_failed")
    assert (fields(failed)["failed_count"], fields(failed)["error_type"]) == (3, "OSError")  # the batch
    assert fields(failed)["source_id"] == str(source.id) and fields(failed)["project_id"] == pid
    assert "store 503" not in caplog.text and str(first) not in caplog.text
    assert len(harness.store.objects) == 3  # the sweep takes them
    assert len(events(caplog, "api.source.removed")) == 1


# ---- errors ----------------------------------------------------------------------------


async def test_an_unknown_source_is_404_source_not_found(harness, caplog):
    pid = await project(harness)
    with caplog.at_level("INFO"):
        response = await delete(harness, pid, uuid.uuid4())
    assert response.status_code == 404 and code(response) == "source_not_found"
    assert fields(events(caplog, "api.source.remove_failed")[0])["outcome"] == "not_found"


async def test_two_concurrent_deletes_give_one_204_and_one_404(harness):
    pid = await project(harness)
    source = await batch_of(harness, pid, 2)
    first, second = await asyncio.gather(delete(harness, pid, source.id), delete(harness, pid, source.id))
    assert sorted([first.status_code, second.status_code]) == [204, 404]
    failed = first if first.status_code == 404 else second
    assert code(failed) == "source_not_found"
    assert harness.batches.removed[uuid.UUID(pid)] == 2  # counted once


@pytest.mark.parametrize(
    ("error", "outcome"),
    [(LockTimeoutError("slow"), "lock_timeout"), (RevisionChainError("fk"), "revision_fk")],
)
async def test_a_lock_timeout_or_a_revision_chain_is_503_removal_unavailable_without_retry(
    harness, caplog, error, outcome
):
    pid = await project(harness)
    source = await batch_of(harness, pid, 1)
    harness.batches.raises["remove_source"] = [error, error]
    with caplog.at_level("INFO"):
        response = await delete(harness, pid, source.id)
    assert response.status_code == 503 and code(response) == "removal_unavailable"
    assert harness.batches.calls.count("remove_source") == 1  # R14: the FK is never retried
    assert fields(events(caplog, "api.source.remove_failed")[0])["outcome"] == outcome
    assert not events(caplog, "api.source.removed")
    assert source.id in harness.batches.sources  # unchanged


async def test_a_lock_conflict_is_retried_once(harness, caplog):
    pid = await project(harness)
    source = await batch_of(harness, pid, 1)
    harness.batches.conflicts = 1
    with caplog.at_level("INFO"):
        response = await delete(harness, pid, source.id)
    assert response.status_code == 204
    assert harness.batches.calls.count("remove_source") == 2
    assert not events(caplog, "api.source.remove_failed")


async def test_a_second_lock_conflict_is_503_removal_unavailable(harness, caplog):
    pid = await project(harness)
    source = await batch_of(harness, pid, 1)
    harness.batches.conflicts = 2
    with caplog.at_level("INFO"):
        response = await delete(harness, pid, source.id)
    assert response.status_code == 503 and code(response) == "removal_unavailable"
    assert harness.batches.calls.count("remove_source") == 2
    assert fields(events(caplog, "api.source.remove_failed")[0])["outcome"] == "error"


async def test_an_unexpected_error_is_500_and_an_unreachable_database_503(harness, caplog):
    pid = await project(harness)
    source = await batch_of(harness, pid, 1)
    harness.batches.raises["remove_source"] = [RuntimeError("boom"), ConnectionError("db gone")]
    with caplog.at_level("INFO"):
        crashed = await delete(harness, pid, source.id)
        unreachable = await delete(harness, pid, source.id)
    assert crashed.status_code == 500 and code(crashed) == "internal_error"
    assert unreachable.status_code == 503 and code(unreachable) == "database_unavailable"
    assert [fields(r)["outcome"] for r in events(caplog, "api.source.remove_failed")] == ["error", "error"]


# ---- membership, cross-project, logs ----------------------------------------------------


async def test_a_non_member_and_another_projects_id_cannot_remove(harness):
    mine, theirs = await project(harness), await project(harness)
    source = await batch_of(harness, theirs, 2)
    wrong_project = await delete(harness, mine, source.id)
    assert wrong_project.status_code == 404 and code(wrong_project) == "source_not_found"
    await project(harness, "bob@example.com")
    stranger = await delete(harness, theirs, source.id, "bob@example.com")
    assert stranger.status_code == 404 and code(stranger) == "project_not_found"
    assert source.id in harness.batches.sources and len(harness.repo.documents) == 2
    assert len(harness.store.objects) == 2 and not harness.batches.removed


async def test_the_removal_logs_carry_no_name_or_email(harness, caplog):
    pid = await project(harness, "carol.secret@example.com")
    source = harness.batches.add_source(uuid.UUID(pid), kind="gdrive", name="Confidential Folder")
    put_doc(harness, pid, source, "Secret Plan.pdf")
    harness.runtime.drive_imports.running.add(source.id)
    with caplog.at_level("DEBUG"):
        response = await delete(harness, pid, source.id, "carol.secret@example.com")
    assert response.status_code == 204
    assert "Confidential" not in caplog.text and "Secret Plan" not in caplog.text
    assert "carol.secret" not in caplog.text
