"""Tier 1: ``DriveImportRunner``, the order of the steps of a Drive import in the API process.

The steps themselves (``drive.importer``) are faked: the importer records every call and answers from a script. The
database functions the runner calls itself (the clock, the source's age, the recovery) are faked too. Covered: the
order list -> batches -> files -> complete, the parse and its wait, the attempts and their spacing, the soft deadline,
the file concurrency, the cancellation, the exclusion list and the recovery at start.
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from api import app as app_module
from api.drive_import import runner as runner_module
from api.drive_import.runner import (
    BATCH_SIZE,
    DB_ATTEMPTS,
    DB_RETRY_SECONDS,
    FILES_IN_FLIGHT,
    HARD_DEADLINE,
    ITEM_ATTEMPT_TIMEOUT,
    ITEM_CONCURRENCY,
    ITEM_RETRY_SECONDS,
    LIST_ATTEMPTS,
    LIST_RETRY_SECONDS,
    LIST_TIMEOUT,
    PARSE_CONCURRENCY,
    SOFT_DEADLINE,
    DriveImportRunner,
    DriveImportRunnerClosedError,
)
from db import imports as imports_db
from db import sources as sources_repo
from drive.import_models import BatchItem, BatchResult, ImportItemResult, ListResult, WaitDocumentResult
from drive.importer import ITEM_MAX_ATTEMPTS, DriveImportError, ItemTransientError
from logger_harness import events, fields

PID, SID, DOC = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
CREATED = datetime(2026, 12, 9, 8, 0, tzinfo=UTC)


class FakeImporter:
    """A ``DriveImporter`` that records its calls and answers from a script.

    ``batches``: the files of each batch (``kind`` strings), then a batch with nothing pending. ``item_action``:
    what every file answers. ``item_raises``: raised by every attempt of every file. ``blocking``: every file waits on
    ``release`` (``in_flight`` / ``max_in_flight`` count them)."""

    def __init__(
        self,
        *,
        batches: list[list[str]] | None = None,
        list_outcome: str = "listed",
        item_action: str = "done",
        item_raises: type[Exception] | None = None,
        wait_status: str = "parsed",
        blocking: bool = False,
        fail_raises: bool = False,
    ) -> None:
        self.batches = [["document"] * 3] if batches is None else batches
        self.list_outcome, self.item_action, self.item_raises = list_outcome, item_action, item_raises
        self.wait_status, self.blocking, self.fail_raises = wait_status, blocking, fail_raises
        self.calls: list[tuple[str, Any]] = []
        self.attempts: dict[uuid.UUID, list[int]] = {}
        self.release = asyncio.Event()
        self.in_flight = self.max_in_flight = 0
        self.entered = asyncio.Event()

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]

    def of(self, name: str) -> list[Any]:
        return [data for called, data in self.calls if called == name]

    async def drive_list(self, data):
        self.calls.append(("drive_list", data))
        return ListResult(outcome=self.list_outcome, files=sum(map(len, self.batches)))

    async def drive_next_batch(self, data):
        self.calls.append(("drive_next_batch", data))
        if not self.batches:
            return BatchResult(pending=0)
        kinds = self.batches.pop(0)
        items = [BatchItem(item_id=uuid.uuid4(), kind=kind) for kind in kinds]
        return BatchResult(pending=len(items), items=items)

    async def drive_import_item(self, data, *, attempt):
        self.calls.append(("drive_import_item", data))
        self.attempts.setdefault(data.item_id, []).append(attempt)
        if self.blocking:
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            self.entered.set()
            try:
                await self.release.wait()
            finally:
                self.in_flight -= 1
        if self.item_raises is not None:
            raise self.item_raises("drive_unavailable:download")
        return ImportItemResult(action=self.item_action, document_id=None if self.item_action == "done" else DOC)

    async def drive_finish_item(self, data):
        self.calls.append(("drive_finish_item", data))

    async def drive_wait_document(self, data):
        self.calls.append(("drive_wait_document", data))
        return WaitDocumentResult(status=self.wait_status)

    async def drive_complete(self, data):
        self.calls.append(("drive_complete", data))

    async def drive_fail_import(self, data):
        self.calls.append(("drive_fail_import", data))
        if self.fail_raises:
            raise DriveImportError("internal_error")


class Rows:
    """The database functions the runner calls itself: the clock, the source's age and the recovery."""

    def __init__(self, *, now: datetime = CREATED + timedelta(minutes=1), created: datetime | None = CREATED) -> None:
        self.now, self.created = now, created
        self.importing: list[tuple[uuid.UUID, uuid.UUID]] = []
        self.listing: list[uuid.UUID] = []
        self.calls: list[tuple[str, Any]] = []

    @asynccontextmanager
    async def transaction(self):
        yield self

    async def database_now(self, _session):
        return self.now

    async def get_connection(self, _session, project_id, connection_id):
        if self.created is None:
            return None
        return SimpleNamespace(id=connection_id, project_id=project_id, created_at=self.created)

    async def fail_interrupted(self, _session, kinds, *, before, states):
        self.calls.append(("fail_interrupted", (tuple(kinds), before, tuple(states))))
        failed, self.listing = self.listing, []
        return failed

    async def importing_connections(self, _session, kind):
        self.calls.append(("importing_connections", kind))
        return list(self.importing)

    async def reopen_claimed_items(self, _session, connection_id):
        self.calls.append(("reopen_claimed_items", connection_id))
        return 2


@pytest.fixture
def rows(monkeypatch) -> Rows:
    fake = Rows()
    monkeypatch.setattr(imports_db, "database_now", fake.database_now)
    monkeypatch.setattr(imports_db, "fail_interrupted", fake.fail_interrupted)
    monkeypatch.setattr(sources_repo, "get_connection", fake.get_connection)
    monkeypatch.setattr(sources_repo, "importing_connections", fake.importing_connections)
    monkeypatch.setattr(sources_repo, "reopen_claimed_items", fake.reopen_claimed_items)
    return fake


class Sleeps:
    def __init__(self) -> None:
        self.waited: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.waited.append(seconds)


class Parses:
    def __init__(self, error: Exception | None = None) -> None:
        self.started: list[tuple[uuid.UUID, uuid.UUID]] = []
        self.error = error

    async def __call__(self, project_id, document_id):
        self.started.append((project_id, document_id))
        if self.error is not None:
            raise self.error
        return "doc-parse"


def make(importer, rows, parses=None, sleeps=None) -> DriveImportRunner:
    return DriveImportRunner(importer, parses or Parses(), transaction=rows.transaction, sleep=sleeps or Sleeps())


async def finish(runner: DriveImportRunner) -> None:
    await asyncio.gather(*runner._tasks.values())


def test_the_numbers_of_the_workflow_are_kept():
    assert (BATCH_SIZE, ITEM_CONCURRENCY, PARSE_CONCURRENCY, ITEM_MAX_ATTEMPTS) == (50, 4, 2, 3)
    assert FILES_IN_FLIGHT == 4
    assert (LIST_ATTEMPTS, LIST_RETRY_SECONDS, LIST_TIMEOUT) == (3, 5.0, 20 * 60)
    assert (ITEM_RETRY_SECONDS, ITEM_ATTEMPT_TIMEOUT) == (2.0, 30 * 60)
    assert (DB_ATTEMPTS, DB_RETRY_SECONDS) == (5, 2.0)
    assert timedelta(hours=11) == SOFT_DEADLINE < HARD_DEADLINE == timedelta(hours=12)
    assert HARD_DEADLINE == sources_repo.DRIVE_IMPORT_EXECUTION_TIMEOUT


async def test_an_import_lists_then_imports_every_batch_then_completes(rows):
    importer = FakeImporter(batches=[["document", "stored", "google"]])
    runner = make(importer, rows)

    runner.start(PID, SID)
    await finish(runner)

    assert importer.names() == [
        "drive_list",
        "drive_next_batch",
        "drive_import_item",
        "drive_import_item",
        "drive_import_item",
        "drive_next_batch",
        "drive_complete",
    ]
    [completed] = importer.of("drive_complete")
    assert (completed.project_id, completed.connection_id) == (PID, SID)
    assert {item.kind for item in importer.of("drive_import_item")} == {"document", "stored", "google"}
    assert runner.running() == 0


async def test_a_pdf_is_parsed_and_waited_for(rows):
    importer, parses = FakeImporter(batches=[["pdf"]], item_action="parse"), Parses()
    runner = make(importer, rows, parses)

    runner.start(PID, SID)
    await finish(runner)

    assert parses.started == [(PID, DOC)]
    names = importer.names()
    assert names.index("drive_wait_document") == names.index("drive_import_item") + 1
    [waited] = importer.of("drive_wait_document")
    assert (waited.project_id, waited.document_id) == (PID, DOC)
    [finished] = importer.of("drive_finish_item")
    assert (finished.state, finished.document_id, finished.reason, finished.step) == ("processed", DOC, None, None)
    assert names[-1] == "drive_complete"


async def test_a_failed_parse_ends_the_file_in_error(rows):
    importer = FakeImporter(batches=[["pdf"]], item_action="parse", wait_status="failed")
    runner = make(importer, rows)

    runner.start(PID, SID)
    await finish(runner)

    [finished] = importer.of("drive_finish_item")
    assert (finished.state, finished.document_id, finished.reason, finished.step) == (
        "error",
        DOC,
        "parse_failed",
        "parse",
    )
    assert importer.names()[-1] == "drive_complete"


async def test_a_parse_that_cannot_start_ends_the_file_in_error_without_a_wait(rows, caplog):
    caplog.set_level("INFO")
    importer = FakeImporter(batches=[["pdf"]], item_action="parse")
    runner = make(importer, rows, Parses(RuntimeError("database down secret-text")))

    runner.start(PID, SID)
    await finish(runner)

    assert "drive_wait_document" not in importer.names()
    [finished] = importer.of("drive_finish_item")
    assert (finished.state, finished.document_id, finished.reason, finished.step) == (
        "error",
        DOC,
        "parse_failed",
        "parse",
    )
    [logged] = events(caplog, "api.drive_import.parse_start_failed")
    assert fields(logged)["error_type"] == "RuntimeError"
    assert "secret-text" not in caplog.text


async def test_a_twin_still_being_parsed_is_waited_for_without_a_parse(rows):
    importer, parses = FakeImporter(batches=[["document"]], item_action="wait"), Parses()
    runner = make(importer, rows, parses)

    runner.start(PID, SID)
    await finish(runner)

    assert parses.started == []
    [finished] = importer.of("drive_finish_item")
    assert (finished.state, finished.document_id) == ("processed", DOC)


async def test_a_transient_file_error_is_tried_three_times(rows):
    importer, sleeps = FakeImporter(batches=[["document"]], item_raises=ItemTransientError), Sleeps()
    runner = make(importer, rows, sleeps=sleeps)

    runner.start(PID, SID)
    await finish(runner)

    [attempts] = importer.attempts.values()
    assert attempts == [1, 2, 3]
    assert sleeps.waited == [2.0, 4.0]  # 2 s, then doubled
    [finished] = importer.of("drive_finish_item")
    assert (finished.state, finished.reason, finished.step, finished.document_id) == (
        "error",
        "unknown_error",
        "download",
        None,
    )
    assert importer.names()[-1] == "drive_complete"  # a file never fails the import


async def test_a_google_file_whose_every_attempt_raised_ends_with_step_read(rows):
    importer = FakeImporter(batches=[["google"]], item_raises=DriveImportError)
    runner = make(importer, rows)

    runner.start(PID, SID)
    await finish(runner)

    [finished] = importer.of("drive_finish_item")
    assert (finished.state, finished.reason, finished.step) == ("error", "unknown_error", "read")


async def test_an_attempt_that_runs_too_long_is_tried_again(rows, monkeypatch):
    monkeypatch.setattr(runner_module, "ITEM_ATTEMPT_TIMEOUT", 0.01)
    importer = FakeImporter(batches=[["document"]], blocking=True)  # never released: every attempt times out
    runner = make(importer, rows)

    runner.start(PID, SID)
    await finish(runner)

    [attempts] = importer.attempts.values()
    assert attempts == [1, 2, 3]
    [finished] = importer.of("drive_finish_item")
    assert (finished.state, finished.reason) == ("error", "unknown_error")


async def test_a_failed_listing_ends_the_run_without_batches(rows):
    for outcome in ("failed", "stop"):
        importer = FakeImporter(list_outcome=outcome)
        runner = make(importer, rows)

        runner.start(PID, SID)
        await finish(runner)

        assert importer.names() == ["drive_list"]  # the listing recorded the failure itself


async def test_a_listing_that_keeps_raising_is_tried_three_times_then_fails_the_import(rows, caplog):
    caplog.set_level("INFO")
    importer, sleeps = FakeImporter(), Sleeps()

    async def broken(data):
        importer.calls.append(("drive_list", data))
        raise DriveImportError("internal_error")

    importer.drive_list = broken
    runner = make(importer, rows, sleeps=sleeps)

    runner.start(PID, SID)
    await finish(runner)

    assert importer.names() == ["drive_list"] * 3 + ["drive_fail_import"]
    assert sleeps.waited == [5.0, 5.0]
    [failed] = importer.of("drive_fail_import")
    assert (failed.project_id, failed.connection_id, failed.reason) == (PID, SID, "unknown_error")
    [logged] = events(caplog, "api.drive_import.run_failed")
    assert fields(logged)["error_type"] == "DriveImportError"


async def test_a_database_step_is_tried_five_times_two_seconds_apart(rows):
    importer, sleeps = FakeImporter(), Sleeps()
    real = importer.drive_next_batch
    failures = iter([True] * 4)

    async def flaky(data):
        if next(failures, False):
            importer.calls.append(("drive_next_batch", data))
            raise DriveImportError("internal_error")
        return await real(data)

    importer.drive_next_batch = flaky
    runner = make(importer, rows, sleeps=sleeps)

    runner.start(PID, SID)
    await finish(runner)

    assert sleeps.waited[:4] == [2.0] * 4
    assert importer.names()[-1] == "drive_complete"


async def test_the_soft_deadline_fails_the_import(rows):
    rows.now = CREATED + timedelta(hours=11, minutes=1)  # the database clock
    importer = FakeImporter()
    runner = make(importer, rows)

    runner.start(PID, SID)
    await finish(runner)

    assert importer.names() == ["drive_list", "drive_fail_import"]  # checked before the first batch
    assert "drive_complete" not in importer.names()


async def test_the_soft_deadline_is_checked_before_every_file(rows, monkeypatch):
    rows.now = CREATED + timedelta(hours=10, minutes=59, seconds=59)
    importer = FakeImporter(batches=[["document"] * 2])
    real = importer.drive_next_batch

    async def batch_then_late(data):
        result = await real(data)
        rows.now = CREATED + timedelta(hours=12)
        clock["late"] = True
        return result

    clock = {"late": False}
    loop_time = asyncio.get_running_loop().time

    def late_time() -> float:
        return loop_time() + (2.0 if clock["late"] else 0.0)

    monkeypatch.setattr(runner_module, "_monotonic", late_time)
    importer.drive_next_batch = batch_then_late
    runner = make(importer, rows)

    runner.start(PID, SID)
    await finish(runner)

    assert "drive_import_item" not in importer.names()
    assert importer.names()[-1] == "drive_fail_import"


async def test_an_import_past_the_hard_deadline_is_stopped_and_failed(rows, monkeypatch, caplog):
    caplog.set_level("INFO")
    monkeypatch.setattr(runner_module, "SOFT_DEADLINE", timedelta(hours=13))  # only the hard deadline can stop it
    rows.now = CREATED + HARD_DEADLINE - timedelta(milliseconds=50)  # the database clock: 50 ms left
    importer = FakeImporter(batches=[["document"]], blocking=True)  # a file step that never returns
    runner = make(importer, rows)

    runner.start(PID, SID)
    await importer.entered.wait()
    await finish(runner)

    assert runner.running() == 0
    assert importer.in_flight == 0  # the file step was cancelled and has ended
    assert importer.names().count("drive_fail_import") == 1
    names = importer.names()
    assert "drive_finish_item" not in names and "drive_complete" not in names
    [failed] = importer.of("drive_fail_import")
    assert (failed.connection_id, failed.reason) == (SID, "unknown_error")  # what the soft deadline writes
    [logged] = events(caplog, "api.drive_import.run_failed")
    assert fields(logged)["error_type"] == "DeadlineExceededError"


async def test_a_resumed_import_keeps_the_original_deadline(rows, monkeypatch):
    monkeypatch.setattr(runner_module, "SOFT_DEADLINE", timedelta(hours=13))  # only the hard deadline can stop it
    rows.now = CREATED + HARD_DEADLINE + timedelta(minutes=1)  # the restart comes after created_at + 12 h
    rows.importing = [(PID, SID)]
    importer = FakeImporter(batches=[["document"]], blocking=True)
    runner = make(importer, rows)

    await runner.start_recovery()
    await finish(runner)

    # Not 12 h from the resume: the first step that waits is stopped, no file ends, the source fails.
    names = importer.names()
    assert "drive_list" not in names and names[-1] == "drive_fail_import" and names.count("drive_fail_import") == 1
    assert "drive_finish_item" not in names and "drive_complete" not in names
    assert runner.running() == 0 and importer.in_flight == 0


async def test_a_source_that_is_gone_before_the_start_does_nothing(rows):
    rows.created = None
    importer = FakeImporter()
    runner = make(importer, rows)

    runner.start(PID, SID)
    await finish(runner)

    assert importer.calls == []


async def test_a_failure_of_the_fail_step_is_logged_by_class_only(rows, caplog):
    caplog.set_level("INFO")
    rows.now = CREATED + timedelta(hours=12)
    importer = FakeImporter(fail_raises=True)
    runner = make(importer, rows)

    runner.start(PID, SID)
    await finish(runner)

    assert importer.names() == ["drive_list"] + ["drive_fail_import"] * DB_ATTEMPTS
    [logged] = events(caplog, "api.drive_import.settle_failed")
    assert fields(logged)["error_type"] == "DriveImportError"


async def test_at_most_four_files_run_at_once(rows):
    importer = FakeImporter(batches=[["document"] * 10], blocking=True)
    runner = make(importer, rows)

    runner.start(PID, SID)
    await importer.entered.wait()
    for _ in range(5):
        await asyncio.sleep(0)
    assert importer.in_flight == ITEM_CONCURRENCY
    importer.release.set()
    await finish(runner)

    assert importer.max_in_flight == 4
    assert importer.names().count("drive_import_item") == 10


async def test_two_imports_share_the_files_in_flight(rows):
    other = uuid.uuid4()
    importer = FakeImporter(batches=[["document"] * 6, ["document"] * 6], blocking=True)
    runner = make(importer, rows)

    runner.start(PID, SID)
    runner.start(PID, other)
    await importer.entered.wait()
    for _ in range(20):
        await asyncio.sleep(0)
    assert importer.in_flight == FILES_IN_FLIGHT  # not 2 x ITEM_CONCURRENCY
    importer.release.set()
    await finish(runner)

    assert importer.max_in_flight == 4
    assert importer.names().count("drive_import_item") == 12
    assert {data.connection_id for data in importer.of("drive_complete")} == {SID, other}


async def test_an_import_whose_files_wait_for_a_slot_is_cancelled_cleanly(rows):
    other = uuid.uuid4()
    importer = FakeImporter(batches=[["document"] * 4, ["document"] * 2], blocking=True)
    runner = make(importer, rows)
    runner.start(PID, SID)  # takes every slot
    await importer.entered.wait()
    runner.start(PID, other)  # its files wait for a slot
    for _ in range(20):
        await asyncio.sleep(0)
    assert importer.in_flight == FILES_IN_FLIGHT
    assert all(data.connection_id == SID for data in importer.of("drive_import_item"))

    await runner.cancel(other)

    assert not runner.is_running(other)
    importer.release.set()
    await finish(runner)
    later = [data for name, data in importer.calls if name != "drive_list" and data.connection_id == other]
    assert [type(data).__name__ for data in later] == ["BatchRequest"]  # only its batch read: no file, no fail
    assert importer.names().count("drive_complete") == 1


async def test_a_file_that_waited_for_a_slot_past_the_soft_deadline_is_not_started(rows, monkeypatch):
    other, late = uuid.uuid4(), {"by": 0.0}
    loop_time = asyncio.get_running_loop().time
    monkeypatch.setattr(runner_module, "_monotonic", lambda: loop_time() + late["by"])
    importer = FakeImporter(batches=[["document"] * 4, ["document"] * 2], blocking=True)
    runner = make(importer, rows)
    runner.start(PID, SID)
    await importer.entered.wait()
    runner.start(PID, other)
    for _ in range(20):
        await asyncio.sleep(0)

    late["by"] = 11 * 3600.0  # the soft deadline passes while its files wait
    importer.release.set()
    await finish(runner)

    assert not [data for data in importer.of("drive_import_item") if data.connection_id == other]
    assert other in {data.connection_id for data in importer.of("drive_fail_import")}


async def test_at_most_two_parses_run_at_once(rows):
    importer = FakeImporter(batches=[["pdf"] * 6], item_action="parse")
    release, running = asyncio.Event(), {"now": 0, "max": 0}

    async def wait(data):
        importer.calls.append(("drive_wait_document", data))
        running["now"] += 1
        running["max"] = max(running["max"], running["now"])
        await release.wait()
        running["now"] -= 1
        return WaitDocumentResult(status="parsed")

    importer.drive_wait_document = wait
    runner = make(importer, rows)

    runner.start(PID, SID)
    for _ in range(20):
        await asyncio.sleep(0)
    assert running["now"] == PARSE_CONCURRENCY
    release.set()
    await finish(runner)

    assert running["max"] == 2 and len(importer.of("drive_finish_item")) == 6


async def test_cancel_returns_after_the_task_has_ended_and_writes_nothing(rows):
    importer = FakeImporter(batches=[["document"]], blocking=True)
    runner = make(importer, rows)
    runner.start(PID, SID)
    await importer.entered.wait()
    assert runner.is_running(SID)

    await runner.cancel(SID)

    assert runner.running() == 0 and not runner.is_running(SID)
    assert "drive_fail_import" not in importer.names() and "drive_finish_item" not in importer.names()
    assert "drive_complete" not in importer.names()
    await runner.cancel(SID)  # no task is not an error
    await runner.cancel(uuid.uuid4())


async def test_a_second_start_of_a_running_import_does_nothing(rows):
    importer = FakeImporter(batches=[["document"]], blocking=True)
    runner = make(importer, rows)
    runner.start(PID, SID)
    await importer.entered.wait()

    runner.start(PID, SID)

    assert runner.running() == 1
    importer.release.set()
    await finish(runner)
    assert importer.names().count("drive_list") == 1


async def test_the_exclusion_list_reaches_the_listing(rows):
    importer = FakeImporter()
    runner = make(importer, rows)

    runner.start(PID, SID, ["x1", "y2"])
    await finish(runner)

    [listed] = importer.of("drive_list")
    assert (listed.project_id, listed.connection_id, listed.exclude) == (PID, SID, ["x1", "y2"])


async def test_recovery_resumes_importing_and_fails_listing(rows, caplog):
    caplog.set_level("INFO")
    importing, listing = uuid.uuid4(), uuid.uuid4()
    rows.importing, rows.listing = [(PID, importing)], [listing]
    importer = FakeImporter(batches=[["document"]])
    runner = make(importer, rows)

    await runner.start_recovery()
    await finish(runner)

    assert rows.calls == [
        ("fail_interrupted", (("gdrive",), rows.now, ("listing",))),
        ("importing_connections", "gdrive"),
        ("reopen_claimed_items", importing),
    ]
    assert importer.names() == ["drive_next_batch", "drive_import_item", "drive_next_batch", "drive_complete"]
    assert {data.connection_id for _, data in importer.calls} == {importing}
    [logged] = events(caplog, "api.drive_import.recovered")
    assert (fields(logged)["failed"], fields(logged)["resumed"]) == (1, 1)


async def test_a_recovery_that_cannot_read_the_database_is_logged_and_never_raises(rows, caplog, monkeypatch):
    caplog.set_level("INFO")

    async def down(_session):
        raise OSError("database is down secret-text")

    importer = FakeImporter()
    runner = make(importer, rows)
    monkeypatch.setattr(imports_db, "database_now", down)

    await runner.start_recovery()

    assert runner.running() == 0 and importer.calls == []
    [logged] = events(caplog, "api.drive_import.recovery_failed")
    assert fields(logged)["error_type"] == "OSError"
    assert "secret-text" not in caplog.text


async def test_aclose_cancels_the_imports_and_refuses_new_ones(rows):
    importer = FakeImporter(batches=[["document"]], blocking=True)
    runner = make(importer, rows)
    runner.start(PID, SID)
    await importer.entered.wait()

    await runner.aclose()

    assert runner.running() == 0
    assert "drive_fail_import" not in importer.names()  # the next start's recovery resumes it
    with pytest.raises(DriveImportRunnerClosedError):
        runner.start(PID, uuid.uuid4())


async def test_the_app_builds_the_runner_on_an_import_role_gateway_and_runs_the_recovery(rows):
    runtime = SimpleNamespace(
        drive_imports=None, cleanups=[], session_factory=None, store=object(), transaction=rows.transaction
    )

    await app_module.start_drive_imports(runtime, "local")

    runner = runtime.drive_imports
    assert isinstance(runner, DriveImportRunner)
    assert runner._importer._drive._role == "import"  # the fake fails ``fake-import-fails`` in this role only
    assert [name for name, _ in rows.calls] == ["fail_interrupted", "importing_connections"]
    assert runner.aclose in runtime.cleanups  # closed with the runtime
    for cleanup in reversed(runtime.cleanups):
        await cleanup()
    with pytest.raises(DriveImportRunnerClosedError):
        runner.start(PID, SID)

    kept = object()
    tests_runtime = SimpleNamespace(drive_imports=kept)
    await app_module.start_drive_imports(tests_runtime, "local")
    assert tests_runtime.drive_imports is kept
