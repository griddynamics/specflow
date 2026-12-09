"""Queue the parse of a document (``db.parse_jobs``; the parser process works it off), and the work of this process
that a route hands on (the Drive import, the clone check).

Status ownership (AN 3.3): the caller has already written the "started" state;
here only the start call happens. A document whose parse is queued or running already is not queued twice.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from api.contained import Contained
from api.errors import required
from api.runtime import Runtime
from db import parse_jobs
from logger.logger import INFO, WARNING, get_logger, log_event

logger = get_logger("api.workflows")


async def start_parse(runtime: Runtime, project_id: uuid.UUID, document_id: uuid.UUID) -> bool:
    """Queue the document's parse in its own transaction; ``False`` when its job exists already (queued or running).

    A failure to queue raises: the caller marks the document failed (``workflow_start_failed``).
    """

    async with runtime.transaction() as session:
        return await parse_jobs.enqueue(session, project_id, document_id)


async def start_drive_import(
    runtime: Runtime,
    project_id: uuid.UUID,
    connection_id: uuid.UUID,
    exclude: Sequence[str] = (),
) -> None:
    """Start the Drive import of a saved source (INT-GDUI-0003) as a task of this process (``Runtime.drive_imports``);
    a source that has a running import is not started twice. ``exclude`` (Drive file ids) stays in the task's memory:
    a restart that finds the source still ``listing`` fails it. Without the runner this raises, so the route removes
    the new source again."""

    required(runtime.drive_imports, "the Drive imports run in the api").start(project_id, connection_id, exclude)


async def start_github_snapshot(runtime: Runtime, project_id: uuid.UUID, repository_id: uuid.UUID) -> None:
    """Start the clone check of a project repository (docs/github/clone.md) as a task of this process; a repository
    that has a running check is not started twice. The task reads the token of the repository's ``added_by`` itself."""

    required(runtime.github_clones, "the clone checks exist when GitHub is configured").start(project_id, repository_id)


async def terminate_drive_import(runtime: Runtime, connection_id: uuid.UUID) -> None:
    """Best-effort stop of a removed source's Drive import; never raises (SPECS 6.2).

    Cancels the import's task and returns when it has ended. No running import (finished, never started) is the
    normal case. Late writes of a Drive thread that outlives the task are fenced in the database.
    """

    runner = runtime.drive_imports
    outcome, error_type = "not_running", None
    with Contained() as cancel:
        if runner is not None and runner.is_running(connection_id):
            await runner.cancel(connection_id)
            outcome = "cancelled"
    if cancel.failed:
        outcome, error_type = "failed", cancel.error_type
    log_event(
        logger,
        WARNING if outcome == "failed" else INFO,
        "api.source.drive_terminate",
        source_id=str(connection_id),
        outcome=outcome,
        error_type=error_type,
    )
