"""Start the parse workflow by NAME (only the workflow timeouts are imported), and the work of this process that a
route hands on (the Drive import, the clone check).

Status ownership (AN 3.3): the caller has already written the "started" state;
here only the start call happens, with ``USE_EXISTING`` so a repeat click
returns the running handle.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Final

from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy

from api.contained import Contained
from api.errors import required
from api.runtime import Runtime
from logger.logger import INFO, WARNING, get_logger, log_event
from temporal.cleanup.models import SourceCleanupInput
from temporal.cleanup.workflows import (
    EXECUTION_TIMEOUT as CLEANUP_EXECUTION_TIMEOUT,
)
from temporal.cleanup.workflows import (
    WORKFLOW_NAME as CLEANUP_WORKFLOW,
)
from temporal.documents.models import ParseDocumentInput
from temporal.documents.workflows import (
    EXECUTION_TIMEOUT as PARSE_EXECUTION_TIMEOUT,
)
from temporal.ids import (
    CLEANUP_CHUNK_SIZE,
    chunk_ids,
    cleanup_workflow_id,
    parse_workflow_id,
)
from temporal.queues import queue_name

logger = get_logger("api.workflows")

PARSE_WORKFLOW: Final = "ParseDocumentWorkflow"


class CleanupChunkError(ValueError):
    """A cleanup workflow was asked to take more ids than one chunk holds."""


async def start_parse(runtime: Runtime, project_id: uuid.UUID, document_id: uuid.UUID) -> str:
    temporal = required(runtime.settings.temporal, "the api role requires temporal settings")
    handle = await runtime.temporal.start_workflow(
        PARSE_WORKFLOW,
        ParseDocumentInput(project_id=project_id, document_id=document_id),
        id=parse_workflow_id(document_id, prefix=runtime.id_prefix),
        task_queue=queue_name(temporal, "parse", prefix=runtime.id_prefix),
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
        execution_timeout=PARSE_EXECUTION_TIMEOUT,
    )
    return str(handle.id)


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


async def start_cleanup(
    runtime: Runtime,
    project_id: uuid.UUID,
    source_id: uuid.UUID,
    document_ids: list[uuid.UUID],
    *,
    removal_id: uuid.UUID,
    chunk: int = 0,
) -> str:
    """Start ONE ``SourceCleanupWorkflow`` for at most ``CLEANUP_CHUNK_SIZE`` ids (R07).

    Called inside the removal transaction, before the commit (NFR-REL-0003): the id is
    ``source-cleanup-{removal_id}-{chunk}``, ``REJECT_DUPLICATE``, on the ``parse`` queue.
    The input holds ids only. A failure propagates: the caller rolls the removal back.
    """

    if len(document_ids) > CLEANUP_CHUNK_SIZE:
        raise CleanupChunkError("one cleanup workflow takes at most one chunk of ids")
    temporal = required(runtime.settings.temporal, "the api role requires temporal settings")
    handle = await runtime.temporal.start_workflow(
        CLEANUP_WORKFLOW,
        SourceCleanupInput(
            project_id=project_id,
            source_id=source_id,
            document_ids=document_ids,
            id_prefix=runtime.id_prefix,
        ),
        id=cleanup_workflow_id(removal_id, chunk, prefix=runtime.id_prefix),
        task_queue=queue_name(temporal, "parse", prefix=runtime.id_prefix),
        id_conflict_policy=WorkflowIDConflictPolicy.FAIL,
        id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
        execution_timeout=CLEANUP_EXECUTION_TIMEOUT,
    )
    return str(handle.id)


async def start_cleanups(
    runtime: Runtime,
    project_id: uuid.UUID,
    source_id: uuid.UUID,
    document_ids: list[uuid.UUID],
    removal_id: uuid.UUID,
) -> list[str]:
    """One cleanup workflow per chunk of ids, in order (none for no ids)."""

    return [
        await start_cleanup(runtime, project_id, source_id, ids, removal_id=removal_id, chunk=number)
        for number, ids in enumerate(chunk_ids(document_ids))
    ]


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
