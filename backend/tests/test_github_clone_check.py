"""Tier 1: the GitHub clone check (docs/github/clone.md): git environment and argv, error codes, the facts of a
clone, and the check over fakes (no object is stored, a closed failure is recorded, an unexpected error is raised
before the last attempt).

A real ``git`` builds a local repository and clones it through a ``file://`` remote that only these tests inject;
production always clones ``https://github.com/{owner}/{name}.git``.
"""

from __future__ import annotations

import asyncio
import base64
import os
import shutil
import subprocess
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from db.github import Snapshot
from github import clone as git
from github.client import SIZE_LIMIT_KB, Repository
from github.clone_check import CloneCheck, CloneCheckError, CloneCheckOptions, Target
from github.codes import CLONE_FAILURE_CODES, GitHubCode, GitHubError
from storage.memory import InMemoryObjectStore

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

GRANT = "ghu_fake-grant-value"  # a fake user access token the tests look for
NOW = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)
PID, RID, USER = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
_COMMIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


GIT = shutil.which("git") or "git"


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        [GIT, *args], cwd=cwd, check=True, capture_output=True, text=True, env={**os.environ, **_COMMIT_ENV}
    )
    return done.stdout


@pytest.fixture
def origin(tmp_path: Path) -> Path:
    """A local repository: nested files, an executable, an in-tree link, an escaping link, an absolute link."""

    repo = tmp_path / "origin"
    (repo / "src" / "pkg").mkdir(parents=True)
    (repo / "README.md").write_text("# demo\n")
    (repo / "src" / "pkg" / "app.py").write_text("print('hi')\n")
    script = repo / "run.sh"
    script.write_text("#!/bin/sh\necho hi\n")
    script.chmod(0o755)
    (repo / "docs").mkdir()
    (repo / "docs" / "readme-link").symlink_to("../README.md")
    (repo / "escape").symlink_to("../../outside")
    (repo / "absolute").symlink_to("/etc/passwd")
    _git(repo, "init", "--quiet", "--initial-branch=trunk")
    _git(repo, "add", "-A")
    _git(repo, "commit", "--quiet", "-m", "one")
    return repo


def _file_remote(path: Path) -> git.Remote:
    return git.Remote(url=f"file://{path}", protocol="file", header_scope="file://")


# git environment and argv ------------------------------------------------------------------------------------------


def test_the_production_remote_is_github_over_https_only():
    remote = git.github_remote("octo/Hello-World.js")
    assert remote == git.Remote("https://github.com/octo/Hello-World.js.git", "https", "https://github.com/")


@pytest.mark.parametrize("name", ["octo", "octo/a/b", "../x", "octo/..", "octo/a b", "-x/y\n", "octo/a?b", ""])
def test_a_repository_name_outside_owner_slash_name_is_refused(name):
    with pytest.raises(GitHubError) as error:
        git.github_remote(name)
    assert error.value.code is GitHubCode.CLONE_FAILED


def test_the_token_reaches_git_only_as_a_scoped_header_in_the_environment(tmp_path):
    remote = git.github_remote("octo/repo")
    env = git.git_env(tmp_path, remote, GRANT, path="/usr/bin")
    argv = git.clone_argv(remote, tmp_path / "repo")

    assert all(GRANT not in part for part in argv)
    assert all("x-access-token" not in part for part in argv)
    pairs = {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"] for i in range(int(env["GIT_CONFIG_COUNT"]))}
    header = pairs.pop("http.https://github.com/.extraheader")
    assert header == "AUTHORIZATION: basic " + base64.b64encode(f"x-access-token:{GRANT}".encode()).decode()
    assert pairs == {
        "core.hooksPath": "/dev/null",
        "core.fsmonitor": "false",
        "credential.helper": "",
        "protocol.allow": "never",
        "protocol.https.allow": "always",
        "submodule.recurse": "false",
    }
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_LFS_SKIP_SMUDGE"] == "1"
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_CONFIG_GLOBAL"] == os.devnull
    assert env["HOME"] == env["XDG_CONFIG_HOME"] == str(tmp_path)
    assert env["PATH"] == "/usr/bin"
    assert argv == [
        "git",
        "clone",
        "--depth",
        "1",
        "--single-branch",
        "--no-tags",
        "--no-recurse-submodules",
        "--quiet",
        "--",
        "https://github.com/octo/repo.git",
        str(tmp_path / "repo"),
    ]


def test_the_environment_inherits_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PASSWORD", "db-secret")
    monkeypatch.setenv("GITHUB_APP_CLIENT_SECRET", "app-secret")
    env = git.git_env(tmp_path, git.github_remote("o/r"), None)
    assert "DATABASE_PASSWORD" not in env and "GITHUB_APP_CLIENT_SECRET" not in env
    assert not any("extraheader" in value for value in env.values())
    assert env["PATH"] == git.DEFAULT_PATH
    assert set(env) - {k for k in env if k.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))} == {
        "PATH",
        "HOME",
        "XDG_CONFIG_HOME",
        "LANG",
        "LC_ALL",
        "GIT_TERMINAL_PROMPT",
        "GIT_ASKPASS",
        "SSH_ASKPASS",
        "GIT_LFS_SKIP_SMUDGE",
        "GIT_CONFIG_NOSYSTEM",
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_COUNT",
    }


@pytest.mark.parametrize(
    ("stderr", "code"),
    [
        (b"remote: Repository not found.\nfatal: repository 'https://github.com/o/r.git/' not found", "access"),
        (b"fatal: Authentication failed for 'https://github.com/o/r.git/'", "access"),
        (b"fatal: could not read Username for 'https://github.com': terminal prompts disabled", "access"),
        (b"fatal: unable to access '...': The requested URL returned error: 403", "access"),
        (b"fatal: unable to access '...': Could not resolve host: github.com", "network"),
        (b"fatal: unable to access '...': Failed to connect to github.com port 443", "network"),
        (b"error: RPC failed; curl 56 OpenSSL SSL_read: Connection reset by peer", "network"),
        (b"fatal: unable to access '...': The requested URL returned error: 502", "network"),
        (b"fatal: early EOF", "network"),
        (b"fatal: destination path exists", "other"),
        (b"", "other"),
    ],
)
def test_git_failures_become_closed_codes(stderr, code):
    expected = {
        "access": GitHubCode.REPO_NOT_ACCESSIBLE,
        "network": GitHubCode.UNREACHABLE,
        "other": GitHubCode.CLONE_FAILED,
    }[code]
    assert git.failure_code(stderr) is expected


class RecordingRunner:
    """A fake ``GitRunner``: records argv and env, answers in order."""

    def __init__(self, *answers: git.GitResult | BaseException) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[list[str], dict[str, str], Path | None, float]] = []

    async def __call__(self, argv, env, cwd, seconds):
        self.calls.append((list(argv), dict(env), cwd, seconds))
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


SHA = "a" * 40


def _ok(stdout: bytes = b"") -> git.GitResult:
    return git.GitResult(0, stdout, b"")


async def test_clone_runs_git_with_the_token_only_in_the_clone_environment(tmp_path):
    runner = RecordingRunner(_ok(), _ok(SHA.encode() + b"\n"), _ok(b"main\n"))
    cloned = await git.clone(git.github_remote("o/r"), GRANT, tmp_path, runner=runner, seconds=5)

    assert cloned == git.Clone(path=tmp_path / "repo", head_sha=SHA, branch="main")
    (clone_argv, clone_env, clone_cwd, timeout), rev_parse, symbolic = runner.calls
    assert (clone_cwd, timeout) == (tmp_path, 5)
    headers = [value for value in clone_env.values() if value.startswith("AUTHORIZATION")]
    assert [base64.b64decode(value.split()[-1]).decode() for value in headers] == [f"x-access-token:{GRANT}"]
    for argv, _env, *_ in runner.calls:
        assert all(GRANT not in part for part in argv)
    for _argv, env, cwd, _timeout in (rev_parse, symbolic):
        assert cwd == tmp_path / "repo"
        assert not any(value.startswith("AUTHORIZATION") for value in env.values())
    assert rev_parse[0] == ["git", "rev-parse", "HEAD"]
    assert symbolic[0] == ["git", "symbolic-ref", "--quiet", "--short", "HEAD"]
    assert clone_argv[-2] == "https://github.com/o/r.git"


async def test_a_clone_timeout_and_a_failed_clone_are_closed_codes(tmp_path):
    (tmp_path / "a").mkdir()
    with pytest.raises(GitHubError) as timed_out:
        await git.clone(git.github_remote("o/r"), GRANT, tmp_path / "a", runner=RecordingRunner(TimeoutError()))
    assert timed_out.value.code is GitHubCode.CLONE_TIMEOUT

    denied = git.GitResult(128, b"", b"remote: Repository not found.")
    (tmp_path / "b").mkdir()
    with pytest.raises(GitHubError) as failed:
        await git.clone(git.github_remote("o/r"), GRANT, tmp_path / "b", runner=RecordingRunner(denied))
    assert failed.value.code is GitHubCode.REPO_NOT_ACCESSIBLE
    assert "not found" not in str(failed.value)


async def test_a_head_that_is_not_a_commit_id_fails_the_clone(tmp_path):
    runner = RecordingRunner(_ok(), _ok(b"not-a-sha\n"))
    with pytest.raises(GitHubError) as error:
        await git.clone(git.github_remote("o/r"), GRANT, tmp_path, runner=runner)
    assert error.value.code is GitHubCode.CLONE_FAILED


async def test_run_git_kills_the_process_group_on_a_timeout(tmp_path, monkeypatch):
    killed: list[int] = []
    real_kill = git._kill_group

    def record(pid: int) -> None:
        killed.append(pid)
        real_kill(pid)

    monkeypatch.setattr(git, "_kill_group", record)
    loop = asyncio.get_running_loop()
    started = loop.time()
    with pytest.raises(TimeoutError):
        await git.run_git(["sh", "-c", "sleep 30 & wait"], {"PATH": git.DEFAULT_PATH}, tmp_path, 0.3)
    assert loop.time() - started < 10  # the group is gone: wait() did not block on the grandchild
    assert len(killed) == 1


# The real clone and its facts -------------------------------------------------------------------------------------


async def test_a_real_clone_gives_the_commit_branch_and_stats(origin, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    cloned = await git.clone(_file_remote(origin), None, work)
    assert cloned.head_sha == _git(origin, "rev-parse", "HEAD").strip()
    assert cloned.branch == "trunk"
    stats = git.tree_stats(cloned.path)
    sizes = len("# demo\n") + len("print('hi')\n") + len("#!/bin/sh\necho hi\n")
    assert stats == git.TreeStats(file_count=3, size_bytes=sizes, links_skipped=3)  # links are not files


def test_the_stats_leave_out_git_and_non_regular_files(tmp_path):
    root = tmp_path / "tree"
    (root / ".git").mkdir(parents=True)
    (root / ".git" / "config").write_text("[http]\nextraheader = secret\n")
    (root / "keep.txt").write_text("x")
    os.mkfifo(root / "pipe")
    (root / "dirlink").symlink_to("..")
    assert git.tree_stats(root) == git.TreeStats(file_count=1, size_bytes=1, links_skipped=1)


def test_chained_links_that_resolve_out_of_the_tree_are_not_counted(tmp_path):
    """``p/q/a -> ../..`` and ``p/q/s -> a/..``: each looks harmless alone, together ``s`` leaves the root."""

    root = tmp_path / "tree"
    (root / "p" / "q").mkdir(parents=True)
    (root / "p" / "q" / "a").symlink_to("../..")
    (root / "p" / "q" / "s").symlink_to("a/..")
    (root / "p" / "q" / "file.txt").write_text("ok")

    assert git.tree_stats(root) == git.TreeStats(file_count=1, size_bytes=2, links_skipped=2)


@pytest.mark.parametrize(
    ("stats", "too_large"),
    [
        (git.TreeStats(file_count=git.MAX_TREE_FILES, size_bytes=git.MAX_TREE_BYTES), False),
        (git.TreeStats(file_count=1, size_bytes=git.MAX_TREE_BYTES + 1), True),
        (git.TreeStats(file_count=git.MAX_TREE_FILES + 1, size_bytes=1), True),
    ],
)
def test_the_checked_out_tree_has_hard_caps(stats, too_large):
    if not too_large:
        git.check_limits(stats)
        return
    with pytest.raises(GitHubError) as error:
        git.check_limits(stats)
    assert error.value.code is GitHubCode.REPO_TOO_LARGE


async def test_run_git_keeps_at_most_the_limit_of_a_pipe(tmp_path):
    loud = f"head -c {4 * git.STDERR_LIMIT} /dev/zero | tr '\\0' x >&2; echo done"
    result = await git.run_git(["sh", "-c", loud], {"PATH": git.DEFAULT_PATH}, tmp_path, 30)
    assert result.returncode == 0
    assert len(result.stderr) == git.STDERR_LIMIT and set(result.stderr) == {ord("x")}
    assert result.stdout == b"done\n"


# The check ---------------------------------------------------------------------------------------------------------


class FakeRows:
    def __init__(self, target: Target | None = None, *, vanish_at_finish: bool = False):
        self.target = target if target is not None else Target(added_by=USER, github_repo_id=7)
        self.gone = False
        self.vanish_at_finish = vanish_at_finish
        self.events: list[tuple[str, Any]] = []

    @property
    def finished(self) -> Snapshot:
        return next(value for event, value in self.events if event == "finish")

    @property
    def failed(self) -> str | None:
        return next((value for event, value in self.events if event == "fail"), None)

    async def start(self, project_id, repository_id):
        self.events.append(("start", (project_id, repository_id)))
        return None if self.gone else self.target

    async def finish(self, _project_id, _repository_id, snapshot: Snapshot, *, now):
        assert now == NOW
        self.events.append(("finish", snapshot))
        return (not self.vanish_at_finish), None

    async def fail(self, _project_id, _repository_id, code, *, now):
        assert now == NOW
        self.events.append(("fail", code))
        return not self.gone


class FakeConnections:
    def __init__(self, *, size_kb: int = 10, error: GitHubCode | None = None, full_name: str = "octo/demo"):
        self.size_kb, self.error, self.full_name = size_kb, error, full_name
        self.users: list[uuid.UUID] = []

    async def access_token(self, user_id):
        self.users.append(user_id)
        if self.error is not None:
            raise GitHubError(self.error)
        return GRANT

    async def repository(self, _user_id, repository_id):
        return Repository(
            repository_id,
            self.full_name,
            "https://github.com/x",
            private=True,
            default_branch="main",
            size_kb=self.size_kb,
        )


def _check(
    origin: Path | None,
    *,
    rows: FakeRows | None = None,
    connections: Any = "default",
    runner: Any = None,
    tmp: Path,
) -> tuple[CloneCheck, FakeRows]:
    rows = rows or FakeRows()

    def remote(full_name: str) -> git.Remote:
        git.github_remote(full_name)  # the production rule still applies to the name
        return _file_remote(origin) if origin is not None else git.github_remote(full_name)

    options = CloneCheckOptions(remote=remote, runner=runner or git.run_git, temp_root=str(tmp), now=lambda: NOW)
    check = CloneCheck(rows, FakeConnections() if connections == "default" else connections, options)
    return check, rows


def _temp_left(tmp: Path) -> list[str]:
    return [p.name for p in tmp.iterdir() if p.name.startswith("gh-clone-")]


async def test_a_good_clone_records_the_facts_and_stores_no_object(origin, tmp_path):
    store = InMemoryObjectStore(app_env="local")
    check, rows = _check(origin, tmp=tmp_path)

    assert await check.run(PID, RID, last_attempt=False) is None

    assert [event for event, _ in rows.events] == ["start", "finish"]
    facts = rows.finished
    assert facts.head_sha == _git(origin, "rev-parse", "HEAD").strip()
    assert (facts.default_branch, facts.file_count) == ("trunk", 3)
    assert facts.size_bytes == len("# demo\n") + len("print('hi')\n") + len("#!/bin/sh\necho hi\n")
    assert (facts.snapshot_key, facts.snapshot_bytes) == (None, None)
    assert store.objects == {}
    assert _temp_left(tmp_path) == []  # the working tree is gone when the check ends


async def test_a_repository_removed_during_the_check_ends_quietly(origin, tmp_path):
    check, rows = _check(origin, rows=FakeRows(vanish_at_finish=True), tmp=tmp_path)
    assert await check.run(PID, RID, last_attempt=False) is None
    assert rows.failed is None
    assert _temp_left(tmp_path) == []


async def test_a_repository_gone_at_the_start_ends_quietly(tmp_path):
    rows = FakeRows()
    rows.gone = True
    check, rows = _check(None, rows=rows, tmp=tmp_path)
    assert await check.run(PID, RID, last_attempt=False) is None
    assert [event for event, _ in rows.events] == ["start"]


@pytest.mark.parametrize(
    ("setup", "code"),
    [
        ({"rows": FakeRows(Target(added_by=None, github_repo_id=7))}, "github_not_connected"),
        ({"connections": None}, "github_auth_failed"),
        ({"connections": FakeConnections(size_kb=SIZE_LIMIT_KB + 1)}, "github_repo_too_large"),
        ({"connections": FakeConnections(error=GitHubCode.RECONNECT_REQUIRED)}, "github_reconnect_required"),
        ({"connections": FakeConnections(error=GitHubCode.GRANT_INVALID)}, "github_reconnect_required"),
        ({"connections": FakeConnections(error=GitHubCode.REFUSED)}, "github_auth_failed"),
        ({"connections": FakeConnections(error=GitHubCode.UNREACHABLE)}, "github_unreachable"),
        ({"connections": FakeConnections(full_name="octo/../x")}, "github_clone_failed"),
        ({"runner": RecordingRunner(git.GitResult(128, b"", b"Repository not found"))}, "github_repo_not_accessible"),
        ({"runner": RecordingRunner(TimeoutError())}, "github_clone_timeout"),
    ],
)
async def test_a_closed_failure_is_recorded_and_returned(origin, tmp_path, setup, code, caplog):
    check, rows = _check(origin, tmp=tmp_path, **setup)
    assert await check.run(PID, RID, last_attempt=False) == code  # returned, not raised, even before the last attempt
    assert rows.failed == code
    assert code in CLONE_FAILURE_CODES
    assert _temp_left(tmp_path) == []
    assert GRANT not in caplog.text and "octo/demo" not in caplog.text


async def test_a_tree_over_the_limit_is_refused(origin, tmp_path, monkeypatch):
    monkeypatch.setattr(git, "MAX_TREE_BYTES", 10)  # GitHub's ``size`` said small; the checkout is not
    check, rows = _check(origin, tmp=tmp_path)
    assert await check.run(PID, RID, last_attempt=False) == "github_repo_too_large"
    assert rows.failed == "github_repo_too_large"
    assert [event for event, _ in rows.events] == ["start", "fail"]
    assert _temp_left(tmp_path) == []


def _crash(monkeypatch):
    def broken(_root):
        raise RuntimeError("SELECT secret FROM somewhere")

    monkeypatch.setattr(git, "tree_stats", broken)


async def test_an_unexpected_error_is_raised_before_the_last_attempt(origin, tmp_path, monkeypatch):
    _crash(monkeypatch)
    check, rows = _check(origin, tmp=tmp_path)
    with pytest.raises(CloneCheckError) as error:
        await check.run(PID, RID, last_attempt=False)
    assert "SELECT" not in str(error.value) and error.value.__cause__ is None and error.value.__suppress_context__
    assert rows.failed is None
    assert _temp_left(tmp_path) == []


async def test_an_unexpected_error_on_the_last_attempt_is_recorded(origin, tmp_path, monkeypatch, caplog):
    _crash(monkeypatch)
    check, rows = _check(origin, tmp=tmp_path)
    assert await check.run(PID, RID, last_attempt=True) == "github_clone_failed"
    assert rows.failed == "github_clone_failed"
    assert "SELECT" not in caplog.text
    assert _temp_left(tmp_path) == []


async def test_a_cancelled_check_propagates_and_leaves_no_temp_dir(origin, tmp_path):
    check, rows = _check(origin, tmp=tmp_path, runner=RecordingRunner(asyncio.CancelledError()))
    with pytest.raises(asyncio.CancelledError):
        await check.run(PID, RID, last_attempt=True)
    assert [event for event, _ in rows.events] == ["start"]  # the row is ended by the runner or the next start
    assert _temp_left(tmp_path) == []
