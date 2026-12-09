"""``DELETE /projects/{pid}/sources/{sid}``: remove a source (INT-SRC-0003, SPECS 5).

Requirements: FR-SRC-0016/0017, NFR-REL-0003, NFR-PERF-0003, NFR-SEC-0002,
NFR-MAIN-0002.

One transaction deletes the rows. After the commit, in this order [R09]: cancel the Drive import (it has ended
when the cancel returns, so nothing writes an object after the deletes), start the re-reads (16 at once), delete the
objects inline (re-reads and deletes share one 20 s budget [R08]), answer 204. The prefixes the budget cut off are
deleted by a background task of the same request (``LEFTOVER_BUDGET_SECONDS``); what an api restart interrupts is
left to the sweep of the stored files. Nothing after the commit can change the answer. Logs: ids, counts and
codes, never a name.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import Any, Final

from fastapi import APIRouter, BackgroundTasks, Response

from api.batch_files import retry_once, start_parse_or_mark_failed
from api.contained import Contained
from api.deps import RuntimeDep, UserDep
from api.errors import ApiError, removal_unavailable, source_not_found
from api.routers.documents import require_project
from api.runtime import Runtime
from db import removal
from db.batches import LockConflictError, LockTimeoutError, SourceNotFoundError
from db.removal import Removal, RevisionChainError
from logger.logger import INFO, WARNING, get_logger, log_event
from storage.base import ObjectStore

logger = get_logger("api.routers.source_removal")
router = APIRouter(tags=["sources"])

DELETE_BUDGET_SECONDS: Final = 20.0  # R08: the inline object deletes stop here
DELETE_CONCURRENCY: Final = 16
REPARSE_CONCURRENCY: Final = 16  # re-read starts at once; they share the 20 s budget
LEFTOVER_BUDGET_SECONDS: Final = 600.0  # the background deletes of what the inline budget left
LOGGED_IDS: Final = 20


def _millis(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


async def run_bounded[T](
    items: Iterable[T],
    work: Callable[[T], Awaitable[object]],
    *,
    budget: float,
    concurrency: int,
) -> list[T]:
    """``work(item)`` for every item, ``concurrency`` at once, stopping at ``budget`` seconds.

    Returns the items that did NOT complete (raised, or still waiting at the budget).
    """

    items = list(items)
    slots = asyncio.Semaphore(concurrency)

    async def one(item: T) -> None:
        async with slots:
            await work(item)

    tasks = [asyncio.ensure_future(one(item)) for item in items]
    if not tasks:
        return []
    try:
        _, pending = await asyncio.wait(tasks, timeout=budget)
    except BaseException:
        for task in tasks:
            task.cancel()
        raise
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    return [item for item, task in zip(items, tasks, strict=True) if task.cancelled() or task.exception() is not None]


async def delete_objects(
    store: ObjectStore,
    prefixes: Iterable[str],
    *,
    budget: float,
    concurrency: int,
    ids: Mapping[str, Any] | None = None,
) -> list[str]:
    """Delete the objects under each document prefix, ``concurrency`` calls at once, stop at ``budget`` seconds.

    Returns the prefixes NOT deleted (failed, or still waiting at the budget) and logs how many; ``ids`` are the
    ids the log line carries.
    """

    left = await run_bounded(
        dict.fromkeys(prefixes),
        store.delete_by_prefix,
        budget=budget,
        concurrency=concurrency,
    )
    if left:
        log_event(
            logger, WARNING, "api.source.objects_left", **(ids or {}), failed_count=len(left), budget_seconds=budget
        )
    return left


async def _attempt(runtime: Runtime, pid: uuid.UUID, sid: uuid.UUID) -> Removal:
    """One removal transaction: the rows, then the commit."""

    async with runtime.transaction() as session:
        return await removal.remove_source(session, pid, sid)


async def _stop_drive_import(runtime: Runtime, sid: uuid.UUID) -> None:
    """Best-effort stop of the removed source's Drive import; never raises (SPECS 6.2). No running import (finished,
    never started) is the normal case. Late writes of a Drive thread that outlives the task are fenced in the
    database."""

    runner = runtime.drive_imports
    outcome, error_type = "not_running", None
    with Contained() as cancel:
        if runner is not None and runner.is_running(sid):
            await runner.cancel(sid)
            outcome = "cancelled"
    if cancel.failed:
        outcome, error_type = "failed", cancel.error_type
    log_event(
        logger,
        WARNING if outcome == "failed" else INFO,
        "api.source.drive_terminate",
        source_id=str(sid),
        outcome=outcome,
        error_type=error_type,
    )


async def _after_commit(
    runtime: Runtime, user_id: uuid.UUID, pid: uuid.UUID, sid: uuid.UUID, done: Removal, *, background: BackgroundTasks
) -> None:
    """Cancel the import, re-read, delete objects (R09). Each step is isolated: the answer is 204."""

    ids: dict[str, Any] = {"project_id": str(pid), "source_id": str(sid)}
    if done.kind == "gdrive":
        await _stop_drive_import(runtime, sid)  # never raises; the import has ended when it returns
    began = time.monotonic()

    async def reparse(document_id: uuid.UUID) -> None:
        with Contained() as start:  # the deletes and the next read are unaffected
            await start_parse_or_mark_failed(runtime, user_id, pid, document_id)
        if start.failed:
            log_event(
                logger,
                WARNING,
                "api.source.reparse_failed",
                project_id=str(pid),
                source_id=str(sid),
                document_id=str(document_id),
                error_type=start.error_type,
            )

    waiting = await run_bounded(
        done.reparse,
        reparse,
        budget=DELETE_BUDGET_SECONDS,
        concurrency=REPARSE_CONCURRENCY,
    )
    if waiting:
        log_event(
            logger,
            WARNING,
            "api.source.reparse_left",
            project_id=str(pid),
            source_id=str(sid),
            failed_count=len(waiting),
            document_ids=[str(i) for i in waiting[:LOGGED_IDS]],
        )
    left_budget = max(DELETE_BUDGET_SECONDS - (time.monotonic() - began), 0.0)
    left = list(done.object_prefixes)  # all of them go on in the background when the deletes fail as a whole
    with Contained() as delete:
        left = await delete_objects(
            runtime.store,
            done.object_prefixes,
            budget=left_budget,
            concurrency=DELETE_CONCURRENCY,
            ids=ids,
        )
    if delete.failed:
        log_event(logger, WARNING, "api.source.delete_failed", **ids, error_type=delete.error_type)
    if left:
        background.add_task(
            delete_objects,
            runtime.store,
            left,
            budget=LEFTOVER_BUDGET_SECONDS,
            concurrency=DELETE_CONCURRENCY,
            ids=ids,
        )


@router.delete("/projects/{pid}/sources/{sid}", status_code=204)
async def remove_source(
    pid: uuid.UUID, sid: uuid.UUID, runtime: RuntimeDep, user: UserDep, background: BackgroundTasks
) -> Response:
    await require_project(runtime, user.id, pid)
    started = time.monotonic()
    ids: dict[str, Any] = {"user_id": str(user.id), "project_id": str(pid), "source_id": str(sid)}
    log_event(logger, INFO, "api.source.remove_started", **ids)

    def failed(outcome: str) -> None:
        log_event(
            logger,
            WARNING,
            "api.source.remove_failed",
            **ids,
            duration_ms=_millis(started),
            outcome=outcome,
        )

    try:
        # a deadlock or an FK error from a writer outside the lock order: once more
        done = await retry_once(lambda: _attempt(runtime, pid, sid))
    except SourceNotFoundError:
        failed("not_found")
        raise source_not_found() from None
    except LockTimeoutError:
        failed("lock_timeout")
        raise removal_unavailable() from None
    except RevisionChainError:  # R14: never retried
        failed("revision_fk")
        raise removal_unavailable() from None
    except LockConflictError:  # the second conflict
        failed("error")
        raise removal_unavailable() from None
    except ApiError:  # database_unavailable: rolled back, its own answer
        failed("error")
        raise
    except Exception:
        failed("error")
        raise
    await _after_commit(runtime, user.id, pid, sid, done, background=background)
    log_event(
        logger,
        INFO,
        "api.source.removed",
        **ids,
        kind=done.kind,
        file_count=done.file_count,
        handed_over=len(done.handed_over),
        duration_ms=_millis(started),
        outcome="removed",
    )
    return Response(status_code=204)
