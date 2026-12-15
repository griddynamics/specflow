"""QA fixes: duplicate batches, `up` preflight, skipped file report, scope, json output, exit codes, setup text."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from graphico_cli import (
    clipboard,
    connect,
    doctor,
    issuer,
    main,
    paths,
    pipeline,
    proc,
    project,
    setup,
    sources,
    stack,
    state,
    status,
)
from graphico_cli.api import Api

PID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def test_duplicate_only_batch_is_removed_again(tmp_path: Path) -> None:
    file = tmp_path / "a.md"
    file.write_text("x")
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path.rsplit("/", 1)[-1]))
        if request.url.path.endswith("/sources/uploads"):
            return httpx.Response(201, json={"source": {"id": "s2"}})
        if request.url.path.endswith("/files"):
            return httpx.Response(201, json={"outcome": "already_in_project"})
        return httpx.Response(204)

    api = Api(token=lambda: "t", transport=httpx.MockTransport(handler))
    result = sources.upload(api, PID, [file])
    assert (result.added, result.already, result.source_id) == (0, 1, "")
    assert calls[-1] == ("DELETE", "s2")


def test_status_counts_unique_files() -> None:
    assert status.unique_files({"total": 10, "counts": {"already_in_project": 5}}) == 5
    assert status.unique_files({"total": 3}) == 3


def test_collect_counts_unsupported_files_by_extension(tmp_path: Path) -> None:
    (tmp_path / "a.md").write_text("x")
    for name in ("p.png", "q.PNG", "l.svg", "z.zip"):
        (tmp_path / name).write_bytes(b"x")
    found = sources.collect([tmp_path])
    assert found.unsupported == {"png": 2, "svg": 1, "zip": 1}


def test_add_reports_unsupported_kinds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "a.md").write_text("x")
    (tmp_path / "p.png").write_bytes(b"x")
    project.write(tmp_path, PID, "demo")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "Api", lambda: None)
    monkeypatch.setattr(sources, "upload", lambda *a, **k: sources.AddResult(added=1))
    assert main.main(["add", str(tmp_path)]) == 0
    assert "skipped 1 unsupported (png)" in capsys.readouterr().err
    assert main.main(["add", "--json", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out)["unsupported"] == {"png": 1}


def _ready_up(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, running: bool) -> list[str]:
    seen: list[str] = []
    monkeypatch.setattr(main, "_root", lambda: tmp_path)
    monkeypatch.setattr(paths, "private_key_path", lambda: tmp_path / "key")
    (tmp_path / "key").write_text("k")
    (tmp_path / ".env.local").write_text("POSTGRES_ADMIN_PASSWORD=a\nDATABASE_PASSWORD=b\n")
    monkeypatch.setattr(stack, "health", lambda client=None: stack.Health(api=running, mcp=running))
    monkeypatch.setattr(stack, "down", lambda root: seen.append("down") or 0)
    monkeypatch.setattr(stack, "prepare", lambda root: "")
    return seen


def test_up_stops_on_a_taken_port_with_the_fix_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = _ready_up(monkeypatch, tmp_path, running=False)
    busy = doctor.Check("port 8100", doctor.FAIL, "in use", "stop what listens on 8100 (lsof -i :8100)")
    monkeypatch.setattr(doctor, "check_ports", lambda: [busy])
    monkeypatch.setattr(stack, "up_quiet", lambda *a, **k: seen.append("up") or (0, []))
    assert main.main(["up"]) == 1
    assert "lsof -i :8100" in capsys.readouterr().err
    assert seen == []  # nothing was started


def test_failed_up_shows_the_tail_and_stops_what_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = _ready_up(monkeypatch, tmp_path, running=False)
    monkeypatch.setattr(doctor, "check_ports", list)
    monkeypatch.setattr(stack, "up_quiet", lambda *a, **k: (1, ["api exited (1)"]))
    assert main.main(["up"]) == 1
    err = capsys.readouterr().err
    assert "api exited (1)" in err
    assert "stack failed to start" in err
    assert seen == ["down"]


def test_up_quiet_keeps_the_last_meaningful_lines(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    lines = ["Container x Waiting", "Container y Healthy", "Error response from daemon: port is already allocated"]
    monkeypatch.setattr(proc, "stream", lambda argv, on_line, **k: [on_line(item) for item in lines] and 1)
    monkeypatch.setattr(stack.issuer, "write_public", lambda: None)
    code, tail = stack.up_quiet(tmp_path)
    assert code == 1
    assert tail == [lines[2]]


def test_connect_passes_the_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    monkeypatch.setattr(connect, "connect_claude", lambda scope="user": seen.append(scope) or (True, "ok"))
    monkeypatch.setattr(connect, "path_warning", lambda: "")
    assert main.main(["connect", "claude", "--scope", "project"]) == 0
    assert main.main(["connect", "claude"]) == 0
    assert seen == ["project", "user"]


def test_path_warning_when_graphico_is_not_on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connect.shutil, "which", lambda name: None)
    assert "make cli-install" in connect.path_warning()
    monkeypatch.setattr(connect.shutil, "which", lambda name: "/bin/graphico")
    assert connect.path_warning() == ""


def test_build_json_and_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project.write(tmp_path, PID, "demo")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "Api", lambda: None)
    final = {"status": "failed", "error_code": "x"}
    monkeypatch.setattr(pipeline, "build", lambda api, pid, emit, wait, tick=None: final)
    monkeypatch.setattr(main.state, "load", lambda: SimpleNamespace(root=lambda: tmp_path))
    monkeypatch.setattr(main.stack, "log_tail", lambda root, service, lines: [])
    assert main.main(["build", "--wait", "--json"]) == 1
    assert json.loads(capsys.readouterr().out) == final
    monkeypatch.setattr(pipeline, "plan", lambda api, pid, emit, wait: {"status": "succeeded"})
    assert main.main(["plan", "--wait"]) == 0


def test_token_json(home: Path, configured: state.LauncherConfig, capsys: pytest.CaptureFixture[str]) -> None:
    issuer.ensure_keys()
    assert main.main(["token", "--json"]) == 0
    assert "token" in json.loads(capsys.readouterr().out)


def test_email_source_is_named() -> None:
    assert setup.pick_email_with_source("a@b.co", "", "") == ("a@b.co", "kept from .env.local")
    assert setup.pick_email_with_source("", "", "g@h.io")[1] == "git config user.email"
    assert setup.pick_email_with_source("", "bad", "")[0] == setup.DEFAULT_EMAIL


def test_clipboard_uses_the_first_tool_that_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(clipboard.shutil, "which", lambda name: "/usr/bin/xclip" if name == "xclip" else None)
    seen: list[tuple[list[str], str | None]] = []

    def fake_run(argv: Any, **kwargs: Any) -> Any:
        seen.append((list(argv), kwargs.get("stdin_text")))
        return subprocess.CompletedProcess(list(argv), 0, "", "")

    monkeypatch.setattr(proc, "run", fake_run)
    assert clipboard.copy("hello")
    assert seen == [(["xclip", "-selection", "clipboard"], "hello")]


def test_up_stops_when_the_database_has_other_passwords(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _ready_up(monkeypatch, tmp_path, running=False)
    monkeypatch.setattr(doctor, "check_ports", list)
    monkeypatch.setattr(stack, "prepare", lambda root: stack.MISMATCH)
    started: list[bool] = []
    monkeypatch.setattr(stack, "up_quiet", lambda *a, **k: started.append(True) or (0, []))
    assert main.main(["up"]) == 1
    assert "graphico reset" in capsys.readouterr().err
    assert not started


def test_prepare_recreates_the_issuer_and_checks_the_password(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / ".env.local").write_text("DATABASE_PASSWORD=new\n")
    monkeypatch.setattr(stack.issuer, "write_public", lambda: None)
    monkeypatch.setattr(paths, "env_file", lambda root: root / ".env.local")
    calls: list[list[str]] = []

    def fake_run(argv: Any, **kwargs: Any) -> Any:
        calls.append(list(argv))
        login = any("psql" in part for part in argv)
        code = 1 if login else 0  # volume exists, postgres starts, login fails
        if login:
            assert kwargs["env"]["PGPASSWORD"] == "new"
            assert "new" not in argv
        return subprocess.CompletedProcess(list(argv), code, "", "")

    monkeypatch.setattr(proc, "run", fake_run)
    assert stack.prepare(tmp_path) == stack.MISMATCH
    assert any(argv[-4:] == ["rm", "--stop", "--force", "issuer"] for argv in calls)


def test_reset_removes_only_graphico_volumes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(proc, "run", lambda argv, **k: calls.append(list(argv)) or subprocess.CompletedProcess(argv, 0))
    assert stack.reset(tmp_path) == 0
    assert "-v" not in calls[0]
    assert "down" in calls[0]
    assert calls[-1] == ["docker", "volume", "rm", *stack.VOLUMES]


def test_own_ports_reads_the_graphico_containers(monkeypatch: pytest.MonkeyPatch) -> None:
    ports = "127.0.0.1:8102->8102/tcp\n127.0.0.1:8100->8000/tcp\n"
    monkeypatch.setattr(proc, "run", lambda argv, **k: subprocess.CompletedProcess(argv, 0, ports, ""))
    assert stack.own_ports() == {8100, 8102}


def test_build_wait_prints_activity_and_why_it_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project.write(tmp_path, PID, "demo")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "Api", lambda: None)
    monkeypatch.setattr(main.state, "load", lambda: SimpleNamespace(root=lambda: tmp_path))
    log: list[str] = []
    monkeypatch.setattr(main.stack, "log_tail", lambda root, service, lines: list(log))

    def build(
        api: object, pid: str, emit: Callable[[str], None], *, wait: bool, tick: Callable[[], None] | None
    ) -> dict[str, Any]:
        emit("building graph")
        log.append(
            json.dumps(
                {
                    "asctime": "2026-12-14T19:13:37.042Z",
                    "levelname": "WARNING",
                    "event": "api.graph_build.failed",
                    "request_id": "r1",
                    "project_id": pid,
                    "error_code": "llm_unreachable",
                    "error_type": "InfrastructureUnavailableError",
                    "error_fields": {"call_class": "embedding", "model": "m", "attempts": 4},
                }
            )
        )
        assert tick is not None
        tick()
        return {"status": "failed", "error_code": "llm_unreachable"}

    monkeypatch.setattr(pipeline, "build", build)
    assert main.main(["build", "--wait"]) == 1
    lines = capsys.readouterr().out.splitlines()
    assert lines[1].endswith("  Build failed: llm_unreachable")
    assert lines[-2] == "The LLM gateway did not answer (embedding, m, 4 attempts)."
    assert lines[-1].startswith("Fix: Check LLM_GATEWAY_URL")


@pytest.mark.parametrize("scope", ["user", "local", "project", "none"])
def test_claude_configured_reads_every_scope(tmp_path: Path, scope: str) -> None:
    folder = tmp_path / "work"
    folder.mkdir()
    server = {"graphico": {"type": "http"}}
    config: dict[str, Any] = {"mcpServers": server if scope == "user" else {}}
    if scope == "local":
        config["projects"] = {str(folder.resolve()): {"mcpServers": server}}
    if scope == "project":
        (folder / ".mcp.json").write_text(json.dumps({"mcpServers": server}))
    (tmp_path / "claude.json").write_text(json.dumps(config))
    assert connect.claude_configured(folder, tmp_path / "claude.json") is (scope != "none")
