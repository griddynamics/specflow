"""The launcher functions the screens call (added for the TUI): they return data, they never print."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest

from graphico_cli import connect, doctor, integrations, issuer, paths, proc, setup, skills, sources, stack, state
from graphico_cli.api import Api
from graphico_cli.tui.services import Services

PID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def test_parse_ps_reads_json_lines_in_service_order() -> None:
    rows = [
        {"Service": "mcp", "State": "running", "Health": "healthy", "Image": "i/mcp", "RunningFor": "2 minutes ago"},
        {
            "Service": "api",
            "State": "running",
            "Health": "",
            "Image": "i/api",
            "Publishers": [{"PublishedPort": 8100}, {"PublishedPort": 8100}, {"PublishedPort": 0}],
        },
        {"Service": "postgres", "State": "exited"},
    ]
    found = stack.parse_ps("\n".join(json.dumps(row) for row in rows))
    assert [s.name for s in found] == ["postgres", "api", "mcp"]
    assert found[1].ports == "8100"
    assert [stack.state_word(s) for s in found] == ["STOPPED", "RUNNING", "RUNNING"]
    assert stack.state_word(None) == "STOPPED"
    assert stack.state_word(stack.ServiceState("api", "running", "unhealthy")) == "UNHEALTHY"
    assert stack.state_word(stack.ServiceState("api", "created", "")) == "STARTING"


def test_parse_ps_accepts_an_array_and_ignores_garbage() -> None:
    assert stack.parse_ps(json.dumps([{"Service": "api", "State": "running"}]))[0].name == "api"
    assert stack.parse_ps("not json") == []
    assert stack.parse_ps("") == []


def test_prompts_and_runnable_add_lines() -> None:
    by_key = {t.key: t for t in integrations.TOOLS}
    assert integrations.prompt_for(by_key["notion"]).startswith("Import the Notion page")
    assert integrations.prompt_for(by_key["jira"]) == "Export the Graphico plan to Jira project <KEY>"
    assert integrations.runnable(by_key["linear"])
    assert not integrations.runnable(by_key["google-drive"])  # has an <OAUTH_CLIENT_ID> placeholder
    assert all(integrations.prompt_for(t) for t in integrations.TOOLS)


def test_skills_installed_follows_the_folder(tmp_path: Path) -> None:
    assert not skills.installed(tmp_path)
    skills.install(tmp_path)
    assert skills.installed(tmp_path)


def test_is_connected_matches_the_server_name() -> None:
    mine = integrations.Server("graphico", "http://127.0.0.1:8102/mcp")
    other = integrations.Server("notion", "https://mcp.notion.com/mcp")
    assert connect.is_connected([other, mine], None)
    assert connect.is_connected(None, [mine])
    assert not connect.is_connected([other], [])
    assert not connect.is_connected(None, None)


def test_detached_run_closes_stdin_and_captures() -> None:
    done = proc.run([sys.executable, "-c", "import sys; print(repr(sys.stdin.read()))"], detached=True)
    assert done.stdout.strip() == "''"


def test_stream_hands_over_lines_and_returns_the_exit_code() -> None:
    lines: list[str] = []
    code = proc.stream([sys.executable, "-c", "print('a'); print('b', flush=True); raise SystemExit(3)"], lines.append)
    assert lines == ["a", "b"]
    assert code == 3


def test_non_interactive_env_script_never_asks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, bool] = {}

    def fake_run(argv: list[str], **kwargs: bool) -> object:
        seen.update(kwargs)
        return type("Done", (), {"returncode": 0})()

    monkeypatch.setattr(proc, "run", fake_run)
    assert setup.run_env_script(tmp_path, tmp_path / ".env.local", interactive=False) == 0
    assert seen == {"detached": True}
    assert setup.run_env_script(tmp_path, tmp_path / ".env.local") == 0
    assert seen == {"detached": False}


def test_environment_checks_skip_the_env_file_and_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor, "check_docker", lambda: [doctor.Check("docker", doctor.OK)])
    monkeypatch.setattr(doctor, "check_ports", lambda: [doctor.Check("port 1", doctor.OK)])
    monkeypatch.setattr(doctor, "check_disk", lambda root: [doctor.Check("disk", doctor.OK)])
    monkeypatch.setattr(doctor, "check_tools", lambda: [doctor.Check("claude", doctor.WARN)])
    names = [c.name for c in doctor.run_environment_checks()]
    assert names == ["docker", "port 1", "disk", "claude"]


def test_first_run_is_decided_by_env_keys_and_the_issuer_key(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    (root / "backend").mkdir()
    (root / "docker-compose.yml").write_text("")
    (root / "scripts" / "env-local.sh").write_text("")
    monkeypatch.chdir(root)
    state.save(state.LauncherConfig(repo_root=str(root), user_id="u", email="a@b.co"))
    services = Services(tmp_path)
    assert services.first_run()  # no env file
    env = "\n".join(f"{name}=x" for name in doctor.REQUIRED_ENV) + "\n"
    (root / ".env.local").write_text(env)
    assert services.first_run()  # no issuer key yet
    issuer.ensure_keys()
    assert paths.private_key_path().is_file()
    assert not services.first_run()
    (root / ".env.local").write_text(env.replace("LLM_GATEWAY_API_KEY=x", "LLM_GATEWAY_API_KEY="))
    assert services.first_run()  # a required key went blank


def test_project_files_map_states_to_words() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/sources"):
            return httpx.Response(200, json={"sources": [{"id": "s1", "name": "upload"}]})
        assert request.url.path.endswith("/sources/s1/files")
        if request.url.params.get("cursor") == "c2":
            return httpx.Response(200, json={"items": [{"name": "b.md", "state": "processing"}], "next_cursor": None})
        return httpx.Response(
            200,
            json={
                "items": [{"name": "a.pdf", "state": "done"}, {"name": "x.md", "state": "mystery"}],
                "next_cursor": "c2",
            },
        )

    api = Api(token=lambda: "t", transport=httpx.MockTransport(handler))
    found = sources.project_files(api, PID)
    assert [(f.name, f.word) for f in found] == [("a.pdf", "PARSED"), ("x.md", "UNKNOWN"), ("b.md", "PARSING")]
    assert found[0].source_id == "s1"


def test_remove_source_calls_delete() -> None:
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        return httpx.Response(204)

    Api(token=lambda: "t", transport=httpx.MockTransport(handler)).remove_source(PID, "s1")
    assert seen == [("DELETE", f"/api/v1/projects/{PID}/sources/s1")]


def test_is_supported_needs_a_known_non_empty_file(tmp_path: Path) -> None:
    good, empty, odd = tmp_path / "a.md", tmp_path / "b.md", tmp_path / "c.svg"
    good.write_text("x")
    empty.write_text("")
    odd.write_text("x")
    assert sources.is_supported(good)
    assert not sources.is_supported(empty)
    assert not sources.is_supported(odd)
    assert not sources.is_supported(tmp_path)
