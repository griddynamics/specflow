"""The clone check of a project repository (docs/github/clone.md): one shallow clone, its facts, no archive.

``CloneCheck.run`` records every closed failure on the row itself and returns its code, so a closed failure is never
tried again. An unexpected error is raised while attempts are left and, on the last attempt, ends the row ``failed``
with ``github_clone_failed``, so no row stays ``cloning``. The working tree lives in a temporary folder only while the
check runs. Logs and errors carry ids and codes only: never the token, the repository name, a GitHub text or git's
stderr.
"""

from __future__ import annotations

import asyncio
import tempfile
import time
import uuid
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Protocol

from db.github import Snapshot, fail_clone, finish_clone, lock_repository, start_clone
from github import clone as git
from github.codes import CLONE_FAILURE_CODES, GitHubCode, GitHubError
from github.connections import GitHubConnections
from logger.containment import Contain
from logger.logger import ERROR, INFO, WARNING, get_logger, log_event

logger = get_logger("github.clone_check")

FAILED_CODE: Final = GitHubCode.CLONE_FAILED.value
#: The name of a clone's temporary directory starts with this; the next start removes what a killed process left
#: (``api.github_clone.runner.CloneCheckRunner.start_recovery``).
CLONE_PREFIX: Final = "gh-clone-"


def _utc_now() -> datetime:
    return datetime.now(UTC)


class CloneCheckError(RuntimeError):
    """An unexpected error of an attempt that is not the last; the text is fixed, the cause is in the log."""


@dataclass(frozen=True)
class Target:
    """What the check needs from the row: whose token to use and which GitHub repository."""

    added_by: uuid.UUID | None
    github_repo_id: int


class SnapshotRows(Protocol):
    """The row changes of a check, each in its own short transaction."""

    async def start(self, project_id: uuid.UUID, repository_id: uuid.UUID) -> Target | None:
        """``cloning``; ``None`` when the repository is gone."""

    async def finish(
        self, project_id: uuid.UUID, repository_id: uuid.UUID, snapshot: Snapshot, *, now: datetime
    ) -> tuple[bool, str | None]:
        """``cloned``: (the row still exists, the snapshot key it replaced)."""

    async def fail(self, project_id: uuid.UUID, repository_id: uuid.UUID, code: str, *, now: datetime) -> bool:
        """``failed`` with ``code`` (the last good facts stay); false when the repository is gone."""


class SessionSnapshotRows:
    """``SnapshotRows`` over a session transaction of the application role (the api's ``Runtime.transaction``: one
    session, committed on success), through ``db.github``."""

    def __init__(self, transaction: Callable[[], AbstractAsyncContextManager[Any]]) -> None:
        self._transaction = transaction

    async def start(self, project_id: uuid.UUID, repository_id: uuid.UUID) -> Target | None:
        async with self._transaction() as session:
            row = await lock_repository(session, project_id, repository_id)
            if row is None or not await start_clone(session, project_id, repository_id):
                return None
            return Target(added_by=row.added_by, github_repo_id=row.github_repo_id)

    async def finish(
        self, project_id: uuid.UUID, repository_id: uuid.UUID, snapshot: Snapshot, *, now: datetime
    ) -> tuple[bool, str | None]:
        async with self._transaction() as session:
            if await lock_repository(session, project_id, repository_id) is None:
                return False, None
            return True, await finish_clone(session, project_id, repository_id, snapshot, now=now)

    async def fail(self, project_id: uuid.UUID, repository_id: uuid.UUID, code: str, *, now: datetime) -> bool:
        async with self._transaction() as session:
            return await fail_clone(session, project_id, repository_id, code, now=now)


class _CheckFailedError(Exception):
    """A closed failure of the check; ``code`` goes to the row."""

    def __init__(self, code: GitHubCode) -> None:
        super().__init__(code.value)
        self.code = code


@dataclass(frozen=True)
class CloneCheckOptions:
    """The seams of the check; production uses the defaults (tests inject a local remote, a fake git or a clock)."""

    remote: Callable[[str], git.Remote] = git.github_remote
    runner: git.GitRunner = git.run_git
    clone_seconds: float = git.CLONE_TIMEOUT_SECONDS
    temp_root: str | None = None  # None = TMPDIR (a disk volume of the api)
    now: Callable[[], datetime] = _utc_now


class CloneCheck:
    """The clone check over one row store and ``GitHubConnections`` (``None``: GitHub is not configured, every check
    ends ``github_auth_failed``)."""

    def __init__(
        self,
        rows: SnapshotRows,
        connections: GitHubConnections | None,
        options: CloneCheckOptions | None = None,
    ) -> None:
        self._rows = rows
        self._connections = connections
        self._options = options or CloneCheckOptions()

    async def run(self, project_id: uuid.UUID, repository_id: uuid.UUID, *, last_attempt: bool) -> str | None:
        """The whole check. ``None`` on success or when the repository is gone, else the closed failure code recorded
        on the row. An unexpected error is raised (``CloneCheckError``) unless this is the last attempt, where it is
        recorded as ``github_clone_failed``. A cancellation propagates and leaves the row for the next start."""

        started = time.monotonic()
        ids: dict[str, Any] = {"project_id": str(project_id), "repository_id": str(repository_id)}
        with Contain() as contained:
            try:
                await self._check(project_id, repository_id, ids, started)
            except _CheckFailedError as failure:
                return await self._record_failure(project_id, repository_id, ids, failure.code, started)
            return None
        log_event(logger, ERROR, "github.clone.error", **ids, error_type=contained.error_type, last=last_attempt)
        if last_attempt:
            return await self._record_failure(project_id, repository_id, ids, GitHubCode.CLONE_FAILED, started)
        raise CloneCheckError("clone_check_failed") from None

    async def _record_failure(
        self, project_id: uuid.UUID, repository_id: uuid.UUID, ids: dict[str, Any], code: GitHubCode, started: float
    ) -> str:
        await self._rows.fail(project_id, repository_id, code.value, now=self._options.now())
        log_event(
            logger,
            WARNING,
            "github.clone.failed",
            **ids,
            code=code.value,
            duration_ms=round((time.monotonic() - started) * 1000),
        )
        return code.value

    async def _check(
        self, project_id: uuid.UUID, repository_id: uuid.UUID, ids: dict[str, Any], started: float
    ) -> None:
        target = await self._rows.start(project_id, repository_id)
        if target is None:
            log_event(logger, INFO, "github.clone.gone", **ids)
            return
        log_event(logger, INFO, "github.clone.started", **ids)
        if self._connections is None:
            log_event(logger, WARNING, "github.clone.unconfigured", **ids)
            raise _CheckFailedError(GitHubCode.AUTH_FAILED)
        if target.added_by is None:
            raise _CheckFailedError(GitHubCode.NOT_CONNECTED)
        token, full_name = await _access(self._connections, target.added_by, target.github_repo_id)
        with tempfile.TemporaryDirectory(prefix=CLONE_PREFIX, dir=self._options.temp_root) as workdir:
            cloned = await self._clone(full_name, token, Path(workdir))
            stats = await asyncio.to_thread(git.tree_stats, cloned.path)
            try:
                git.check_limits(stats)
            except GitHubError as error:
                raise _CheckFailedError(error.code) from None
        facts = Snapshot(
            default_branch=cloned.branch,
            head_sha=cloned.head_sha,
            file_count=stats.file_count,
            size_bytes=stats.size_bytes,
            snapshot_key=None,
            snapshot_bytes=None,
        )
        found, _replaced = await self._rows.finish(project_id, repository_id, facts, now=self._options.now())
        if not found:  # removed while it was cloned
            return
        log_event(
            logger,
            INFO,
            "github.clone.finished",
            **ids,
            file_count=stats.file_count,
            size_bytes=stats.size_bytes,
            links_skipped=stats.links_skipped,
            duration_ms=round((time.monotonic() - started) * 1000),
        )

    async def _clone(self, full_name: str, token: str, work: Path) -> git.Clone:
        options = self._options
        try:
            remote = options.remote(full_name)
            return await git.clone(remote, token, work, runner=options.runner, seconds=options.clone_seconds)
        except GitHubError as error:
            raise _CheckFailedError(_clone_code(error.code)) from None


async def _access(connections: GitHubConnections, user_id: uuid.UUID, github_repo_id: int) -> tuple[str, str]:
    """The user's token and the repository's current ``owner/name``, read through that token."""

    try:
        token = await connections.access_token(user_id)
        repository = await connections.repository(user_id, github_repo_id)
    except GitHubError as error:
        raise _CheckFailedError(_clone_code(error.code)) from None
    if repository.too_large:
        raise _CheckFailedError(GitHubCode.REPO_TOO_LARGE)
    # ``repository`` may have refreshed the token after a 401: take the current one.
    with suppress(GitHubError):
        token = await connections.access_token(user_id)
    return token, repository.full_name


def _clone_code(code: GitHubCode) -> GitHubCode:
    """A code of the connection or the clone as a clone failure code (an internal code becomes a public one)."""

    if code is GitHubCode.GRANT_INVALID:
        return GitHubCode.RECONNECT_REQUIRED
    if code in (GitHubCode.REFUSED, GitHubCode.CODE_INVALID, GitHubCode.STATE_INVALID):
        return GitHubCode.AUTH_FAILED
    return code if code.value in CLONE_FAILURE_CODES else GitHubCode.CLONE_FAILED
