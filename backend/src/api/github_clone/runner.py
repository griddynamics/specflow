"""``CloneCheckRunner``: runs the clone checks of the API process (docs/github/clone.md "Where it runs").

A check is one asyncio task per repository. The task tries the check at most ``MAX_ATTEMPTS`` times: an unexpected
error is tried once more after ``RETRY_DELAY_SECONDS`` (the check records the last one on the row), and an attempt that
runs longer than ``ATTEMPT_TIMEOUT_SECONDS`` ends the repository ``failed`` with ``github_clone_failed``. A closed
failure is recorded by the check and is not tried again.

A restart ends the tasks, so at startup (``start_recovery``) every repository still ``pending`` or ``cloning`` is
marked ``failed`` and the member checks it again. One API replica is assumed (``Recreate``), as for the imports. Events
carry ids and codes only.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime
from typing import Any, Final

from api.contained import Contained
from db import github as github_db
from file_parsers.leftovers import remove_leftovers
from github.clone_check import CLONE_PREFIX, CloneCheck
from github.codes import GitHubCode
from logger.logger import INFO, WARNING, get_logger, log_event

logger = get_logger("api.github_clone")

MAX_ATTEMPTS: Final = 2
RETRY_DELAY_SECONDS: Final = 10.0
ATTEMPT_TIMEOUT_SECONDS: Final = 20 * 60  # the clone takes 10 minutes at most; two attempts fit the check


class CloneRunnerClosedError(Exception):
    """A check was started after the runner was closed."""


class CloneCheckRunner:
    """Starts, bounds and stops the clone checks of this process; held on ``Runtime.github_clones``."""

    def __init__(
        self,
        check: CloneCheck,
        *,
        transaction: Callable[[], AbstractAsyncContextManager[Any]],
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        attempt_timeout: float = ATTEMPT_TIMEOUT_SECONDS,
    ) -> None:
        self._check = check
        self._transaction = transaction
        self._sleep = sleep
        self._attempt_timeout = attempt_timeout
        self._tasks: dict[uuid.UUID, asyncio.Task[None]] = {}
        self._closed = False

    def start(self, project_id: uuid.UUID, repository_id: uuid.UUID) -> None:
        """Run the check of the repository in the background; a repository that has a task is not started again."""

        if self._closed:
            raise CloneRunnerClosedError
        if repository_id in self._tasks:
            return
        task = asyncio.create_task(self._run(project_id, repository_id), name=f"github-clone-{repository_id}")
        self._tasks[repository_id] = task
        task.add_done_callback(lambda _done: self._tasks.pop(repository_id, None))

    async def start_recovery(self) -> None:
        """End the checks a stopped process left ``pending`` or ``cloning`` and remove its clone directories
        (``CLONE_PREFIX``, under the temporary directory), before anything is served, so no check of this process is
        open yet. A failure is logged by class and never stops the start."""

        await remove_leftovers(CLONE_PREFIX)

        with Contained() as recovered:
            async with self._transaction() as session:
                ended = await github_db.fail_open_clones(session, now=datetime.now(UTC))
        if recovered.failed:
            log_event(logger, WARNING, "api.github_clone.recovery_failed", error_type=recovered.error_type)
        elif ended:
            log_event(logger, WARNING, "api.github_clone.interrupted", repositories=ended)

    async def aclose(self) -> None:
        """Cancel the running checks (their rows are ended by the next start's recovery)."""

        self._closed = True
        tasks = [task for task in self._tasks.values() if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run(self, project_id: uuid.UUID, repository_id: uuid.UUID) -> None:
        ids: dict[str, Any] = {"project_id": str(project_id), "repository_id": str(repository_id)}
        for attempt in range(1, MAX_ATTEMPTS + 1):
            last = attempt == MAX_ATTEMPTS
            with Contained() as tried:
                async with asyncio.timeout(self._attempt_timeout) as limit:
                    await self._check.run(project_id, repository_id, last_attempt=last)
            if not tried.failed:
                return
            if limit.expired():
                log_event(logger, WARNING, "api.github_clone.timeout", **ids)
                await self._fail(project_id, repository_id, ids)
                return
            log_event(
                logger, WARNING, "api.github_clone.attempt_failed", **ids, attempt=attempt, error_type=tried.error_type
            )
            if last:  # the check itself could not record it (the database, say): end the row here
                await self._fail(project_id, repository_id, ids)
                return
            await self._sleep(RETRY_DELAY_SECONDS)

    async def _fail(self, project_id: uuid.UUID, repository_id: uuid.UUID, ids: dict[str, Any]) -> None:
        with Contained() as ended:
            async with self._transaction() as session:
                await github_db.fail_clone(
                    session, project_id, repository_id, GitHubCode.CLONE_FAILED.value, now=datetime.now(UTC)
                )
        if ended.failed:  # the next start's recovery ends the row
            log_event(logger, WARNING, "api.github_clone.settle_failed", **ids, error_type=ended.error_type)
        else:
            log_event(logger, INFO, "api.github_clone.failed", **ids, code=GitHubCode.CLONE_FAILED.value)
