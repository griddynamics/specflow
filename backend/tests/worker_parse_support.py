"""Fakes of one parse job's collaborators (no tests here): the queue functions of ``db.parse_jobs``, the repository
functions and a session factory. ``test_worker_parse`` and the Drive import tests run ``worker.parse.ParseWorker``
on them.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from uuid import UUID

from db.parse_jobs import ParseJob
from db.repositories import PARSE_ERROR_CODES
from file_parsers import formats
from worker import parse as worker_parse


class FakeSession:
    async def __aenter__(self) -> FakeSession:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    def begin(self) -> FakeSession:
        return self


class FakeSessions:
    def __call__(self) -> FakeSession:
        return FakeSession()


class FakeQueue:
    """The six functions of ``db.parse_jobs`` the worker calls; records every call."""

    def __init__(self, *, complete_returns: bool = True, reaped: list[ParseJob] | None = None) -> None:
        self.complete_returns = complete_returns
        self.extend_returns = True
        self.reaped = list(reaped or [])
        self.claimable: list[ParseJob] = []
        self.completed: list[ParseJob] = []
        self.released: list[ParseJob] = []
        self.extended: list[tuple[ParseJob, int | None, int | None]] = []
        self.swept = 0
        self.on_extend: Any = None

    async def claim(self, _session: Any, **_options: Any) -> ParseJob | None:
        return self.claimable.pop(0) if self.claimable else None

    async def extend(self, _session: Any, job: ParseJob, *, pages_done=None, pages_total=None, **_: Any) -> bool:
        self.extended.append((job, pages_done, pages_total))
        if self.on_extend is not None:
            self.on_extend(pages_done, pages_total)
        return self.extend_returns

    async def complete(self, _session: Any, job: ParseJob) -> bool:
        if self.complete_returns:
            self.completed.append(job)
        return self.complete_returns

    async def release(self, _session: Any, job: ParseJob, **_: Any) -> bool:
        self.released.append(job)
        return True

    async def reap(self, _session: Any, **_: Any) -> list[ParseJob]:
        reaped, self.reaped = self.reaped, []
        return reaped

    async def sweep_originals(self, _session: Any, **_: Any) -> int:
        self.swept += 1
        return 0


class FakeRows:
    """Stand-ins for the ``repositories`` functions the worker calls."""

    def __init__(self, *, original_key: str, media_type: str = formats.PDF_MEDIA_TYPE) -> None:
        self.exists = True
        self.vanishes = False  # the row is there when read, gone at the write
        self.media_type = media_type
        self.original_key = original_key
        self.status = "processing"
        self.markdown: str | None = None
        self.parsed: tuple[UUID, UUID, str, str] | None = None
        self.failed: str | None = None
        self.fail_with: Exception | None = None

    async def get_document(self, _session: Any, _project_id: UUID, _document_id: UUID) -> object | None:
        if not self.exists:
            return None
        return SimpleNamespace(
            original_key=self.original_key, media_type=self.media_type, status=self.status, markdown=self.markdown
        )

    async def mark_parsed(self, _session, project_id, document_id, markdown, parser) -> bool:
        if self.fail_with is not None:
            raise self.fail_with
        if self.vanishes:
            return False
        self.parsed = (project_id, document_id, markdown, parser)
        self.status, self.markdown = "parsed", markdown
        return True

    async def mark_failed(self, _session, _project_id, _document_id, code) -> bool:
        if code not in PARSE_ERROR_CODES:
            raise ValueError("unknown error code")
        self.failed = code
        self.status = "failed"
        return not self.vanishes


def install_queue(monkeypatch: Any, queue: FakeQueue) -> FakeQueue:
    monkeypatch.setattr(worker_parse, "parse_jobs", queue)
    return queue


def install_rows(monkeypatch: Any, rows: FakeRows) -> FakeRows:
    for name in ("get_document", "mark_parsed", "mark_failed"):
        monkeypatch.setattr(worker_parse.repositories, name, getattr(rows, name))
    return rows
