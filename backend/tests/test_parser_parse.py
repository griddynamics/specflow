"""Tier 1: one parse job (``parser.parse.ParseWorker``) with a fake queue, fake rows and the in-memory store.

The queue (``db.parse_jobs``) and the repository functions are replaced on the module; the conversion step is a fake
unless a test runs the real ``conversion.convert`` (limits first), where only the engine entry point
``file_to_markdown`` is replaced by a recorder. Real PDFs are built with ``pdf_builder_support`` (a 501-page one
needs no conversion: pdfium reads the page tree). The live end-to-end run is in ``test_parse_jobs_live.py``.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql

from db import parse_jobs, source_files
from db.parse_jobs import ParseJob
from db.repositories import PARSE_ERROR_CODES
from db.sources import UPLOAD_STALE_AFTER
from file_parsers import formats
from file_parsers.convert import ParsedMarkdown, PdfParseError
from file_parsers.engines.docling import engine_id
from file_parsers.engines.port import UnsupportedFormatError
from file_parsers.limits import MAX_PDF_PAGES, DocumentParseFailedError, DocumentTooLargeError
from object_store_fake import InMemoryObjectStore
from parser import conversion
from parser import parse as parser_parse
from parser.parse import ParseWorker
from parser_parse_support import FakeQueue, FakeRows, FakeSessions, install_queue, install_rows
from pdf_builder_support import build_pdf

PID = UUID("00000000-0000-4000-8000-0000000000a1")
DOC = UUID("00000000-0000-4000-8000-0000000000d1")
KEY = DOC  # a waiting file is kept under its document's id
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
PRIVATE_NAME = "confidential-contract-name.pdf"
UNTIL_SECONDS = 10
TICK_SECONDS = 0.01


# ---------------------------------------------------------------------------------------------------------- fixtures
@pytest.fixture
def queue(monkeypatch) -> FakeQueue:
    return install_queue(monkeypatch, FakeQueue())


@pytest.fixture
def rows(monkeypatch) -> FakeRows:
    return install_rows(monkeypatch, FakeRows())


@pytest.fixture
def store() -> InMemoryObjectStore:
    store = InMemoryObjectStore()
    store.objects[KEY] = b"%PDF-fake"
    return store


@pytest.fixture
def executor():
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="parse-test")
    yield pool
    pool.shutdown(wait=True)


def job(attempt: int = 1) -> ParseJob:
    return ParseJob(document_id=DOC, project_id=PID, attempt=attempt)


def returns(markdown: str, parser: str = "docling") -> Any:
    def parse(_path: Path, *_args: object) -> ParsedMarkdown:
        return ParsedMarkdown(markdown=markdown, parser=parser)

    return parse


def raises(error: Exception) -> Any:
    def parse(_path: Path, *_args: object) -> ParsedMarkdown:
        raise error

    return parse


def build(store, executor, parse=None, **options) -> ParseWorker:
    return ParseWorker(FakeSessions(), store, executor, parse=parse or returns("# text"), **options)


# ---------------------------------------------------------------------------------------------------------- outcomes
async def test_a_parsed_document_is_stored_and_its_job_completed(queue, rows, store, executor):
    await build(store, executor).run_one(job())

    assert rows.parsed == (PID, DOC, "# text", "docling")
    assert queue.completed == [job()]
    assert queue.released == [] and rows.failed is None


async def test_nul_characters_are_removed(queue, rows, store, executor):
    await build(store, executor, returns("a\x00b")).run_one(job())

    assert rows.parsed == (PID, DOC, "ab", "docling")


@pytest.mark.parametrize(
    ("raised", "code"),
    [
        (PdfParseError("x"), "pdf_parse_failed"),
        (DocumentTooLargeError("pdf", 501, 500), "document_too_large"),
        (DocumentParseFailedError("x"), "document_parse_failed"),
        (UnsupportedFormatError("x"), "document_parse_failed"),
    ],
)
async def test_an_expected_failure_fails_the_document_and_is_not_tried_again(
    *, raised, code, queue, rows, store, executor
):
    await build(store, executor, raises(raised)).run_one(job())

    assert rows.failed == code and code in PARSE_ERROR_CODES
    assert queue.completed == [job()]
    assert queue.released == [] and rows.parsed is None


async def test_a_missing_original_fails_the_document(queue, rows, executor):
    await build(InMemoryObjectStore(), executor).run_one(job())

    assert rows.failed == "original_not_found"
    assert queue.completed == [job()]


async def test_an_unexpected_error_on_the_first_attempt_releases_the_job(queue, rows, store, executor):
    await build(store, executor, raises(RuntimeError("boom"))).run_one(job())

    assert queue.released == [job()]
    assert queue.completed == [] and rows.failed is None and rows.parsed is None


async def test_an_unexpected_error_on_the_last_attempt_fails_the_document(queue, rows, store, executor):
    last = job(attempt=parse_jobs.MAX_ATTEMPTS)

    await build(store, executor, raises(RuntimeError("boom"))).run_one(last)

    assert rows.failed == "internal_error"
    assert queue.completed == [last] and queue.released == []


async def test_a_database_error_on_the_write_is_an_unexpected_error(queue, rows, store, executor):
    rows.fail_with = RuntimeError("connection to host db.internal password=hunter2 failed")

    await build(store, executor).run_one(job())

    assert queue.released == [job()] and rows.failed is None
    assert store.objects  # kept for the next attempt


async def test_a_result_after_a_lost_lease_is_not_written(monkeypatch, rows, store, executor):
    queue = FakeQueue(complete_returns=False)
    monkeypatch.setattr(parser_parse, "parse_jobs", queue)

    await build(store, executor).run_one(job())

    assert rows.parsed is None and rows.failed is None
    assert store.objects  # the attempt that holds the job needs them


async def test_an_expected_failure_after_a_lost_lease_is_not_written(monkeypatch, rows, store, executor):
    monkeypatch.setattr(parser_parse, "parse_jobs", FakeQueue(complete_returns=False))

    await build(store, executor, raises(PdfParseError("x"))).run_one(job())

    assert rows.failed is None


async def test_a_lease_lost_while_parsing_writes_nothing(queue, rows, store, executor):
    """The heartbeat learns that another attempt holds the job: the result of this one is dropped."""

    queue.extend_returns = False
    lost = threading.Event()
    queue.on_extend = lambda *_pages: lost.set()

    def parse(_path: Path, *_args: object) -> ParsedMarkdown:
        assert lost.wait(UNTIL_SECONDS), "no heartbeat ran"
        return ParsedMarkdown(markdown="late", parser="docling")

    await build(store, executor, parse, heartbeat_interval=0.01).run_one(job())

    assert rows.parsed is None and queue.completed == []
    assert store.objects


async def test_the_heartbeat_extends_the_lease_with_the_pages_done(queue, rows, store, executor):
    shown = threading.Event()
    queue.on_extend = lambda done, total: shown.set() if (done, total) == (10, 40) else None

    def reports(_path: Path, _media_type: str, on_progress) -> ParsedMarkdown:
        on_progress(10, 40)
        assert shown.wait(UNTIL_SECONDS), "no heartbeat showed the progress"
        return ParsedMarkdown(markdown="ok", parser="docling")

    await build(store, executor, reports, heartbeat_interval=0.01).run_one(job())

    assert queue.extended[-1] == (job(), 10, 40)
    assert rows.parsed is not None


async def test_the_heartbeat_stops_extending_after_the_attempt_limit(queue, rows, store, executor, monkeypatch):
    monkeypatch.setattr(parser_parse, "ATTEMPT_LIMIT", timedelta(0))
    release = threading.Event()

    def slow(_path: Path, *_args: object) -> ParsedMarkdown:
        release.wait(0.2)  # several heartbeat intervals
        return ParsedMarkdown(markdown="ok", parser="docling")

    await build(store, executor, slow, heartbeat_interval=0.01).run_one(job())

    assert queue.extended == []


async def test_the_heartbeat_ends_with_its_job(queue, rows, store, executor):
    before = {task for task in asyncio.all_tasks() if not task.done()}

    await build(store, executor, heartbeat_interval=0.01).run_one(job())
    await asyncio.sleep(0)

    assert {task for task in asyncio.all_tasks() if not task.done()} - before == set()


async def test_a_vanished_document_completes_the_job(queue, rows, store, executor):
    rows.exists = False

    await build(store, executor).run_one(job())

    assert queue.completed == [job()]
    assert rows.parsed is None and rows.failed is None and queue.released == []


async def test_a_parsed_row_without_bytes_completes_without_a_second_parse(queue, rows, executor):
    """A job of a document that is parsed already and whose bytes are gone ends as done, not as original_not_found."""

    rows.status, rows.markdown = "parsed", "# done"
    calls: list[Path] = []

    def parse(path: Path, *_args: object) -> ParsedMarkdown:
        calls.append(path)
        return ParsedMarkdown(markdown="again", parser="docling")

    await build(InMemoryObjectStore(), executor, parse).run_one(job())

    assert calls == [] and rows.failed is None and rows.parsed is None
    assert queue.completed == [job()]


async def test_reaped_jobs_fail_their_documents(monkeypatch, rows, store, executor):
    queue = FakeQueue(reaped=[job(attempt=2)])
    monkeypatch.setattr(parser_parse, "parse_jobs", queue)

    assert await build(store, executor).reap() == 1

    assert rows.failed == "internal_error"
    assert queue.swept == 0  # the loop sweeps on its own interval


async def test_a_reap_with_nothing_to_reap_changes_nothing(queue, rows, store, executor):
    assert await build(store, executor).reap() == 0

    assert rows.failed is None and queue.swept == 0 and store.objects


async def test_the_sweep_runs_the_queue_sweep_and_returns_its_count(queue, rows, store, executor):
    assert await build(store, executor).sweep() == 0

    assert queue.swept == 1


# ------------------------------------------------------------------------------------------------- no file is kept
@pytest.mark.parametrize("ending", ["parsed", "expected_failure", "last_attempt_error", "vanished", "reaped"])
async def test_the_bytes_are_deleted_when_the_parse_ends(ending, monkeypatch, rows, store, executor):
    queue = FakeQueue(reaped=[job(attempt=2)] if ending == "reaped" else None)
    monkeypatch.setattr(parser_parse, "parse_jobs", queue)
    attempt, parse = 1, returns("# text")
    if ending == "expected_failure":
        parse = raises(PdfParseError("x"))
    elif ending == "last_attempt_error":
        attempt, parse = parse_jobs.MAX_ATTEMPTS, raises(RuntimeError("boom"))
    elif ending == "vanished":
        rows.vanishes = True
    worker = build(store, executor, parse)

    if ending == "reaped":
        await worker.reap()
    else:
        await worker.run_one(job(attempt))

    assert store.objects == {}


async def test_a_released_job_keeps_its_bytes(queue, rows, store, executor):
    await build(store, executor, raises(RuntimeError("boom"))).run_one(job())

    assert store.objects == {KEY: b"%PDF-fake"}


async def test_a_read_again_between_the_end_and_the_delete_keeps_the_new_upload(
    queue, rows, store, executor, monkeypatch
):
    """Review I1: the parse ends failed; before its delete, an upload of the same content reads the document again (it
    is ``processing`` again and its file is the new upload). The delete of the ended parse must not remove that file,
    and the next parse reads the new bytes."""

    store.waiting = lambda _document_id: rows.status in ("uploaded", "processing")
    mark_failed = rows.mark_failed

    async def failed_then_read_again(*args: Any) -> bool:
        found = await mark_failed(*args)
        rows.status, store.objects[DOC] = "processing", b"%PDF-new upload"  # the read-again commits in between
        return found

    monkeypatch.setattr(parser_parse.repositories, "mark_failed", failed_then_read_again)

    await build(store, executor, raises(PdfParseError("x"))).run_one(job())

    assert store.objects == {DOC: b"%PDF-new upload"}  # kept: the document waits for its new parse
    seen: list[bytes] = []

    def reads(path: Path, *_args: object) -> ParsedMarkdown:
        seen.append(path.read_bytes())
        return ParsedMarkdown(markdown="# again", parser="docling")

    await build(store, executor, reads).run_one(job(attempt=2))

    assert seen == [b"%PDF-new upload"] and rows.parsed == (PID, DOC, "# again", "docling")
    assert store.objects == {}  # parsed: now the bytes go


async def test_the_bytes_of_a_document_that_waits_again_are_not_deleted(queue, rows, store, executor):
    """The guard of the parse-end delete: it deletes only once the document no longer waits for a parse."""

    store.waiting = lambda _document_id: True  # a read-again made the document wait again

    await build(store, executor).run_one(job())

    assert rows.parsed is not None and store.objects == {DOC: b"%PDF-fake"}


async def test_a_failed_delete_does_not_change_the_outcome(*, queue, rows, store, executor, monkeypatch, caplog):
    async def refuse(_key: UUID) -> None:
        raise OSError("connection lost")

    monkeypatch.setattr(store, "delete", refuse)
    caplog.set_level(logging.WARNING)

    await build(store, executor).run_one(job())

    assert rows.parsed == (PID, DOC, "# text", "docling") and queue.completed == [job()]
    assert queue.released == []
    assert any(record.getMessage() == "document.original.delete_failed" for record in caplog.records)


# ------------------------------------------------------------------------------------------------------------- logs
async def test_no_message_or_file_name_reaches_a_log(queue, rows, store, executor, caplog):
    caplog.set_level(logging.DEBUG)

    await build(store, executor, raises(RuntimeError(f"secret.pdf at /Users/someone/{PRIVATE_NAME}"))).run_one(job())
    await build(store, executor, raises(PdfParseError(f"cannot parse {PRIVATE_NAME}"))).run_one(job())
    await build(store, executor, raises(RuntimeError("secret.pdf"))).run_one(job(attempt=2))

    text = "\n".join(f"{record.getMessage()} {record.__dict__}" for record in caplog.records)
    assert "secret.pdf" not in text and PRIVATE_NAME not in text and "/Users/someone" not in text
    assert all(record.exc_info is None for record in caplog.records)
    events = {record.getMessage() for record in caplog.records}
    assert {"document.parse.attempt_failed", "document.parse.rejected", "document.parse.failed"} <= events


@pytest.mark.parametrize(
    ("parse", "attempt", "level"),
    [
        (raises(PdfParseError("x")), 1, logging.WARNING),  # an expected failure: the user's file
        (raises(RuntimeError("boom")), parse_jobs.MAX_ATTEMPTS, logging.ERROR),  # a real problem
    ],
    ids=["expected", "unexpected"],
)
async def test_an_expected_failure_is_a_warning_and_an_unexpected_one_an_error(
    *, parse, attempt, level, queue, rows, store, executor, caplog
):
    caplog.set_level(logging.DEBUG)

    await build(store, executor, parse).run_one(job(attempt))

    [failed] = [r for r in caplog.records if r.getMessage() == "document.parse.failed"]
    assert failed.levelno == level
    if level == logging.WARNING:
        assert [r.levelno for r in caplog.records if r.getMessage() == "document.parse.rejected"] == [logging.WARNING]
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    else:
        assert [r.levelno for r in caplog.records if r.getMessage() == "document.parse.attempt_failed"] == [
            logging.ERROR
        ]


async def test_a_cancelled_job_raises_and_leaves_the_job_the_row_and_the_bytes(queue, rows, store, executor):
    """A cancellation (the loop's grace ran out) is never contained: nothing is completed, released or written, and
    the bytes stay for the attempt that takes the job when its lease runs out."""

    started, release = threading.Event(), threading.Event()

    def slow(_path: Path, *_args: object) -> ParsedMarkdown:
        started.set()
        release.wait(UNTIL_SECONDS)
        return ParsedMarkdown(markdown="late", parser="docling")

    task = asyncio.create_task(build(store, executor, slow, heartbeat_interval=0.01).run_one(job()))
    try:
        assert await asyncio.to_thread(started.wait, UNTIL_SECONDS)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()

    assert queue.completed == [] and queue.released == []
    assert rows.parsed is None and rows.failed is None
    assert store.objects == {KEY: b"%PDF-fake"}


async def test_a_retry_logs_the_previous_attempt(queue, rows, store, executor, caplog):
    caplog.set_level(logging.WARNING)

    await build(store, executor).run_one(job(attempt=2))

    record = next(r for r in caplog.records if r.getMessage() == "document.parse.previous_attempt")
    assert (record.document_id, record.attempt) == (str(DOC), 2)


# ------------------------------------------------------------------------------------------- the thread and the slot
async def test_the_parse_runs_off_the_event_loop(queue, rows, store, executor):
    threads: set[str] = set()

    def tracked(_path: Path, *_args: object) -> ParsedMarkdown:
        threads.add(threading.current_thread().name)
        threading.Event().wait(0.2)
        return ParsedMarkdown(markdown="ok", parser="docling")

    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(TICK_SECONDS)

    task = asyncio.create_task(ticker())
    await build(store, executor, tracked).run_one(job())
    task.cancel()

    assert all(name.startswith("parse-test") for name in threads) and threads
    assert ticks > 5  # the loop stayed responsive during 0.2 s of parsing


async def test_the_temp_directory_is_removed_on_success_and_failure(queue, rows, store, executor):
    seen: list[Path] = []

    def spy(path: Path, *_args: object) -> ParsedMarkdown:
        assert path.exists()
        seen.append(path.parent)
        if len(seen) == 2:
            raise PdfParseError("x")
        return ParsedMarkdown(markdown="ok", parser="docling")

    worker = build(store, executor, spy)
    await worker.run_one(job())
    store.objects[KEY] = b"%PDF-fake"  # read again from a new upload
    rows.status = "processing"
    await worker.run_one(job())

    assert len(seen) == 2
    assert not any(directory.exists() for directory in seen)


# --------------------------------------------------------------------------- the real conversion: key, routing, limits
class Recorder:
    """Replaces ``conversion.file_to_markdown``: records the calls and returns or raises on demand."""

    def __init__(self, result: ParsedMarkdown | None = None, raises: Exception | None = None) -> None:
        self.calls: list[tuple[str, str]] = []
        self.result = result or ParsedMarkdown(markdown="# Doc\n\ntext", parser="stub@1")
        self.raises = raises

    def __call__(self, path: Path, media_type: str, *, on_progress=None, **_: Any) -> ParsedMarkdown:
        del on_progress  # the recorder reports no ranges
        self.calls.append((path.name, media_type))
        if self.raises is not None:
            raise self.raises
        return self.result


@pytest.fixture
def recorder(monkeypatch) -> Recorder:
    recorder = Recorder()
    monkeypatch.setattr(conversion, "file_to_markdown", recorder)
    return recorder


def store_with(key: UUID, content: bytes) -> InMemoryObjectStore:
    store = InMemoryObjectStore()
    store.objects[key] = content
    return store


def real(store, executor, **options) -> ParseWorker:
    return ParseWorker(FakeSessions(), store, executor, **options)


async def test_the_file_of_the_document_is_downloaded_under_the_name_of_its_type(queue, rows, executor, recorder):
    rows.media_type = DOCX

    await real(store_with(KEY, b"PK\x03\x04docx"), executor).run_one(job())

    assert rows.parsed is not None
    assert recorder.calls == [("original.docx", DOCX)]


async def test_a_missing_stored_original_is_original_not_found(queue, rows, executor, recorder):
    await real(InMemoryObjectStore(), executor).run_one(job())

    assert rows.failed == "original_not_found"
    assert recorder.calls == []


@pytest.mark.parametrize("spec", formats.FORMATS, ids=lambda spec: spec.format.value)
async def test_every_media_type_is_routed_to_the_facade_with_its_own_type_and_extension(
    spec, queue, rows, executor, recorder
):
    rows.media_type = spec.media_type

    def no_limits(path: Path, media_type: str, on_progress) -> ParsedMarkdown:
        return recorder(path, media_type, on_progress=on_progress)  # the page-tree check needs a real PDF

    content = b"%PDF-" if spec.media_type == formats.PDF_MEDIA_TYPE else b"x"
    await real(store_with(KEY, content), executor, parse=no_limits).run_one(job())

    assert recorder.calls == [(f"original{spec.extension}", spec.media_type)]


async def test_an_unknown_media_type_is_a_parse_failure_not_an_internal_error(queue, rows, executor):
    rows.media_type = "application/x-unknown"

    await real(store_with(KEY, b"x"), executor).run_one(job())

    assert rows.failed == "document_parse_failed" and queue.released == []


async def test_an_office_type_is_document_parse_failed_while_the_engine_does_not_support_it(
    queue, rows, executor, monkeypatch
):
    monkeypatch.setattr(conversion, "file_to_markdown", Recorder(raises=UnsupportedFormatError(DOCX)))
    rows.media_type = DOCX

    await real(store_with(KEY, b"PK"), executor).run_one(job())

    assert rows.failed == "document_parse_failed"


def page_pdf(pages: int) -> bytes:
    return build_pdf([[] for _ in range(pages)])


async def test_a_501_page_pdf_fails_before_any_conversion_with_document_too_large(queue, rows, executor, recorder):
    await real(store_with(KEY, page_pdf(MAX_PDF_PAGES + 1)), executor).run_one(job())

    assert rows.failed == "document_too_large"
    assert recorder.calls == []  # the engine was never reached


async def test_exactly_500_pages_pass_the_limit_and_reach_the_engine(queue, rows, executor, recorder):
    await real(store_with(KEY, page_pdf(MAX_PDF_PAGES)), executor).run_one(job())

    assert rows.parsed is not None
    assert recorder.calls == [("original.pdf", formats.PDF_MEDIA_TYPE)]


async def test_a_zero_page_pdf_is_pdf_parse_failed_because_pdfium_cannot_open_it(queue, rows, executor, recorder):
    await real(store_with(KEY, page_pdf(0)), executor).run_one(job())

    assert rows.failed == "pdf_parse_failed"
    assert recorder.calls == []


async def test_a_corrupt_pdf_is_pdf_parse_failed_from_the_limit_check(queue, rows, executor, recorder):
    await real(store_with(KEY, b"%PDF-1.4\nthis is not a real pdf\n"), executor).run_one(job())

    assert rows.failed == "pdf_parse_failed"
    assert recorder.calls == []


async def test_a_real_pdf_parse_stores_docling_markdown_and_reports_its_progress(queue, rows, executor, caplog):
    """extraction.pdf through the whole job: Docling Markdown, the Docling engine id, one range logged."""

    pdf = Path(__file__).parent / "data" / "specs" / "extraction.pdf"
    caplog.set_level(logging.INFO)

    await real(store_with(KEY, pdf.read_bytes()), executor).run_one(job())

    assert rows.parsed is not None
    _pid, _did, markdown, parser = rows.parsed
    assert parser == engine_id() and parser.startswith("docling@")
    assert markdown.strip()
    done = [r for r in caplog.records if "document.parse.progress" in r.getMessage()]
    assert len(done) == 1


# ----------------------------------------------------------------------------------------- codes shown to the user
@pytest.mark.parametrize("code", ["pdf_parse_failed", "document_too_large", "document_parse_failed"])
def test_the_three_parse_codes_show_as_the_reason_read_failed(code):
    outcome = source_files.file_state(
        source_failed=False,
        item_state="processed",
        item_error_reason=None,
        holds=True,
        doc_status="failed",
        doc_error=code,
        doc_age=timedelta(minutes=1),
    )

    assert (outcome.state, outcome.reason) == ("failed", "read_failed")


@pytest.mark.parametrize("code", ["internal_error", "document_not_found", "original_not_found", None])
def test_the_other_codes_keep_the_reason_unknown(code):
    outcome = source_files.file_state(
        source_failed=False,
        item_state="processed",
        item_error_reason=None,
        holds=True,
        doc_status="failed",
        doc_error=code,
        doc_age=timedelta(minutes=1),
    )

    assert (outcome.state, outcome.reason) == ("failed", "unknown")


def test_the_closed_reason_set_is_unchanged():
    assert source_files.REASON_CODES == (
        "source_failed",
        "read_failed",
        "unknown",
        "already_in_project",
        "not_readable",
        "not_imported",
        "access_lost",
        "drive_unavailable",
        "store_failed",
    )


def test_the_read_failed_sql_covers_the_same_codes():
    compiled = source_files._files_cte(uuid4()).compile(dialect=postgresql.dialect())
    bound = [value for value in compiled.params.values() if isinstance(value, (list, tuple))]

    assert list(source_files.READ_FAILED_DOCUMENT_ERRORS) in [list(value) for value in bound]


# ------------------------------------------------------------------------------------------------------ time limits
MARGIN_MINUTES = 10


def test_the_limits_are_the_designed_values():
    assert timedelta(minutes=120) == parse_jobs.ATTEMPT_LIMIT
    assert parse_jobs.MAX_ATTEMPTS == 2
    assert timedelta(seconds=60) == parse_jobs.LEASE  # it detects a dead parser
    assert parse_jobs.LEASE.total_seconds() == parse_jobs.HEARTBEAT_SECONDS * 3  # two missed beats are survived
    assert timedelta(seconds=5) == parse_jobs.RETRY_DELAY


def test_one_maximum_size_parse_fits_one_attempt_with_room_for_a_queue():
    worst_parse = timedelta(seconds=MAX_PDF_PAGES * 2.86 * 1.2)  # DESIGN: 2.86 s per page, +20 % noise
    assert worst_parse * 3 < parse_jobs.ATTEMPT_LIMIT


def test_an_upload_goes_stale_only_after_every_attempt_could_have_run():
    """A parse may legitimately run for every attempt; earlier the upload is not stale (DESIGN D11)."""

    limit = parse_jobs.MAX_ATTEMPTS * parse_jobs.ATTEMPT_LIMIT + timedelta(minutes=MARGIN_MINUTES)
    assert limit <= UPLOAD_STALE_AFTER == timedelta(minutes=250)
