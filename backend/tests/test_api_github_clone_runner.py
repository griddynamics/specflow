"""Tier 1: ``CloneCheckRunner`` (docs/github/clone.md "Where it runs"): one task per repository, one more try after an
unexpected error, a time limit per attempt, recovery of the checks a stopped process left, and the stop."""

from __future__ import annotations

import asyncio
import base64
import tempfile
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

import pytest

from api import runtime as runtime_module
from api.github_clone import runner as runner_module
from api.github_clone.runner import ATTEMPT_TIMEOUT_SECONDS, MAX_ATTEMPTS, RETRY_DELAY_SECONDS, CloneCheckRunner
from github.clone_check import CLONE_PREFIX, CloneCheck, CloneCheckError
from github_support import CLIENT_CANARY
from settings import load_settings
from test_specflow_api_rfix import stub_runtime_services

PID, RID = uuid.uuid4(), uuid.uuid4()
FAILED = "github_clone_failed"


class FakeStates:
    """The clone state of some repositories, changed by the ``db.github`` functions the runner calls."""

    def __init__(self, states: dict[uuid.UUID, str] | None = None) -> None:
        self.states = states or {}
        self.codes: dict[uuid.UUID, str] = {}
        self.broken = False

    @asynccontextmanager
    async def transaction(self):
        if self.broken:
            raise OSError("database is down")
        yield self

    async def fail_clone(self, _session, _project_id, repository_id, code, *, now):
        assert isinstance(now, datetime)
        self.states[repository_id], self.codes[repository_id] = "failed", code
        return True

    async def fail_open_clones(self, _session, *, now):
        assert isinstance(now, datetime)
        open_ones = [rid for rid, state in self.states.items() if state in ("pending", "cloning")]
        for rid in open_ones:
            self.states[rid], self.codes[rid] = "failed", FAILED
        return len(open_ones)


@pytest.fixture(autouse=True)
def own_temp_dir(tmp_path, monkeypatch) -> None:
    """The recovery removes the clone directories under the temporary directory: never the host's."""

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))


@pytest.fixture
def rows(monkeypatch) -> FakeStates:
    fake = FakeStates({RID: "pending"})
    monkeypatch.setattr(runner_module.github_db, "fail_clone", fake.fail_clone)
    monkeypatch.setattr(runner_module.github_db, "fail_open_clones", fake.fail_open_clones)
    return fake


class FakeCheck:
    """A ``CloneCheck``: records its calls; ``behaviour`` is run for each call (a list is used in order)."""

    def __init__(self, *behaviour: Any) -> None:
        self.behaviour = list(behaviour)
        self.calls: list[tuple[uuid.UUID, uuid.UUID, bool]] = []
        self.started = asyncio.Event()
        self.cancelled = False

    async def run(self, project_id, repository_id, *, last_attempt):
        self.calls.append((project_id, repository_id, last_attempt))
        self.started.set()
        step = self.behaviour.pop(0) if self.behaviour else None
        try:
            if isinstance(step, BaseException):
                raise step
            if isinstance(step, asyncio.Event):
                await step.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


class Sleeps:
    def __init__(self) -> None:
        self.waited: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.waited.append(seconds)


def _runner(check, rows, **options) -> CloneCheckRunner:
    return CloneCheckRunner(check, transaction=rows.transaction, **options)


async def _finish(runner: CloneCheckRunner) -> None:
    await asyncio.gather(*runner._tasks.values())


def test_the_limits_of_a_check():
    assert (MAX_ATTEMPTS, RETRY_DELAY_SECONDS, ATTEMPT_TIMEOUT_SECONDS) == (2, 10.0, 20 * 60)


async def test_a_second_start_of_a_running_check_does_nothing(rows):
    release = asyncio.Event()
    check = FakeCheck(release)
    runner = _runner(check, rows)

    runner.start(PID, RID)
    await check.started.wait()
    runner.start(PID, RID)
    release.set()
    await _finish(runner)

    assert check.calls == [(PID, RID, False)]
    assert runner._tasks == {}  # a finished check leaves no task; the repository can be checked again
    runner.start(PID, RID)
    await _finish(runner)
    assert len(check.calls) == 2


async def test_an_error_is_tried_once_more_and_then_recorded(rows):
    check = FakeCheck(RuntimeError("secret text"), CloneCheckError("again"))
    sleeps = Sleeps()
    runner = _runner(check, rows, sleep=sleeps)

    runner.start(PID, RID)
    await _finish(runner)

    assert [last for *_, last in check.calls] == [False, True]
    assert sleeps.waited == [RETRY_DELAY_SECONDS]
    assert (rows.states[RID], rows.codes[RID]) == ("failed", FAILED)


async def test_an_error_followed_by_a_good_attempt_leaves_the_row_to_the_check(rows):
    check = FakeCheck(CloneCheckError("first"), None)
    runner = _runner(check, rows, sleep=Sleeps())

    runner.start(PID, RID)
    await _finish(runner)

    assert [last for *_, last in check.calls] == [False, True]
    assert rows.states[RID] == "pending"  # a good check writes its own row; the runner wrote nothing


async def test_an_attempt_over_the_time_limit_ends_the_repository_failed(rows):
    check = FakeCheck(asyncio.Event())  # never set: the attempt hangs
    runner = _runner(check, rows, attempt_timeout=0.01)

    runner.start(PID, RID)
    await _finish(runner)

    assert len(check.calls) == 1  # a timeout is not tried again
    assert check.cancelled
    assert (rows.states[RID], rows.codes[RID]) == ("failed", FAILED)


async def test_a_database_that_is_down_at_the_end_does_not_break_the_task(rows):
    check = FakeCheck(CloneCheckError("a"), CloneCheckError("b"))
    rows.broken = True
    runner = _runner(check, rows, sleep=Sleeps())

    runner.start(PID, RID)
    await _finish(runner)  # no exception leaves the task

    assert rows.states[RID] == "pending"


async def test_recovery_fails_the_checks_a_stopped_process_left(monkeypatch):
    first, second, third = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    fake = FakeStates({first: "cloning", second: "pending", third: "cloned"})
    monkeypatch.setattr(runner_module.github_db, "fail_open_clones", fake.fail_open_clones)
    runner = _runner(FakeCheck(), fake)

    await runner.start_recovery()

    assert fake.states == {first: "failed", second: "failed", third: "cloned"}
    assert fake.codes == {first: FAILED, second: FAILED}


async def test_a_recovery_that_cannot_reach_the_database_does_not_stop_the_start(rows):
    rows.broken = True
    await _runner(FakeCheck(), rows).start_recovery()  # logged, never raised


async def test_recovery_removes_the_clone_directories_a_stopped_process_left(rows, tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    left = tmp_path / f"{CLONE_PREFIX}abc"
    (left / "repo").mkdir(parents=True)
    kept = tmp_path / "unrelated"
    kept.mkdir()

    await _runner(FakeCheck(), rows).start_recovery()

    assert not left.exists() and kept.exists()


async def test_a_failed_clone_directory_removal_does_not_stop_the_start(rows, tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "missing"))

    await _runner(FakeCheck(), rows).start_recovery()  # logged, never raised

    assert rows.states[RID] == "failed"  # the rows' recovery ran too


async def test_aclose_cancels_the_running_checks_and_refuses_new_ones(rows):
    check = FakeCheck(asyncio.Event())
    runner = _runner(check, rows)
    runner.start(PID, RID)
    await check.started.wait()

    await runner.aclose()

    assert check.cancelled
    assert runner._tasks == {}
    with pytest.raises(runner_module.CloneRunnerClosedError):
        runner.start(PID, RID)


GITHUB_ENV = {
    "GITHUB_APP_CLIENT_ID": "Iv23-client-1",
    "GITHUB_APP_CLIENT_SECRET": CLIENT_CANARY,
    "GITHUB_APP_SLUG": "specflow-local",
    "GITHUB_TOKEN_KEY": base64.urlsafe_b64encode(bytes(range(1, 33))).decode(),
    "PUBLIC_URL": "http://localhost:3001/",
}


async def test_the_runtime_builds_the_runner_only_when_github_is_configured(monkeypatch, valid_env):
    stub_runtime_services(monkeypatch)

    off = await runtime_module.build_runtime(load_settings("api", valid_env))
    on = await runtime_module.build_runtime(load_settings("api", {**valid_env, **GITHUB_ENV}))
    runner = on.github_clones
    await off.aclose()
    await on.aclose()

    assert off.github_clones is None
    assert isinstance(runner, CloneCheckRunner) and isinstance(runner._check, CloneCheck)
    assert runner._closed  # closed with the runtime: the stack stops the running checks
    with pytest.raises(runner_module.CloneRunnerClosedError):
        runner.start(PID, RID)
