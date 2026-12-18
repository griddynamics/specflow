from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from graphico_cli import doctor, issuer, main, paths, pipeline, project, setup, stack, state, status
from graphico_cli.api import Api

PID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def test_status_without_tty_prints_status_and_next_step(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(stack, "health", lambda client=None: stack.Health(api=False, mcp=False))
    monkeypatch.setattr(status, "health", stack.health)
    assert main.main([]) == 0  # pytest has no TTY
    text = capsys.readouterr().out
    assert "Setup     NEEDED" in text
    assert "Next      graphico setup" in text


def test_status_json_with_project_and_running_stack(
    home: Path, configured: state.LauncherConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issuer.ensure_keys()
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    (root / "backend").mkdir()
    (root / "docker-compose.yml").write_text("")
    (root / "scripts" / "env-local.sh").write_text("")
    (root / ".env.local").write_text("POSTGRES_ADMIN_PASSWORD=a\nDATABASE_PASSWORD=b\n")
    config = state.load()
    config.repo_root = str(root)
    state.save(config)
    folder = tmp_path / "work"
    folder.mkdir()
    monkeypatch.chdir(folder)
    project.write(folder, PID, "demo")

    def handler(request: httpx.Request) -> httpx.Response:
        tail = request.url.path.split(PID)[-1]
        body = {
            "/sources": {"sources": [{"total": 3}], "processed_documents": 2},
            "/graph_build": {"status": "succeeded", "spec_changes": {"added": 5}},
            "/gaps": {"gaps": [{}, {}]},
            "/gap/runs/latest": {"status": "completed"},
            "/plan": {"status": "idle", "has_plan": False},
        }[tail]
        return httpx.Response(200, json=body)

    api = Api(token=lambda: "t", transport=httpx.MockTransport(handler))
    report = status.collect(folder, api=api, stack=stack.Health(api=True, mcp=True))
    assert report["sources"] == {"files": 3, "processed": 2}
    assert report["graph"]["changes"] == {"added": 5}
    assert report["gaps_open"] == 2
    assert report["gaps_running"] is False
    assert report["next"] == 'ask your agent: "answer gaps"'
    assert json.loads(json.dumps(report))["project"]["name"] == "demo"
    assert "Gaps      2 open" in status.render(report)


def test_token_headers_command(
    home: Path, configured: state.LauncherConfig, capsys: pytest.CaptureFixture[str]
) -> None:
    issuer.ensure_keys()
    assert main.main(["token", "--audience", "mcp", "--headers"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["Authorization"].startswith("Bearer ey")


def test_token_without_setup_fails(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main.main(["token"]) == 1
    assert "graphico setup" in capsys.readouterr().err


def test_project_binding_matches_the_workspace_schema(tmp_path: Path) -> None:
    path = project.write(tmp_path, PID, "  my   demo ")
    data = json.loads(path.read_text())
    assert data == {"version": 1, "server": "http://localhost:8102/mcp", "project_id": PID, "project_name": "my demo"}
    assert project.read(tmp_path) == project.Binding(PID, "my demo", "http://localhost:8102/mcp")
    with pytest.raises(ValueError, match="UUID"):
        project.write(tmp_path, "nope", "x")
    with pytest.raises(ValueError, match="1 to 200"):
        project.clean_name("   ")


def test_pipeline_follow_emits_changes_until_not_running() -> None:
    states = iter([{"status": "running"}, {"status": "running"}, {"status": "succeeded", "spec_changes": {"added": 2}}])
    lines: list[str] = []
    waits: list[float] = []
    final = pipeline.follow(lambda: next(states), pipeline.describe_build, lines.append, wait_seconds=waits.append)
    assert final["status"] == "succeeded"
    assert lines == ["building graph", "graph succeeded: 2 added"]
    assert len(waits) == 2


def test_apply_settings_fills_missing_only_from_flags_and_env(tmp_path: Path) -> None:
    env = tmp_path / ".env.local"
    env.write_text("LLM_GATEWAY_URL=https://gw\n")
    missing = setup.apply_settings(
        env,
        {"GRAPH_LLM_MODEL": "big", "LLM_GATEWAY_URL": "https://other"},
        interactive=False,
        environ={"GRAPHICO_LLM_GATEWAY_API_KEY": "k", "GRAPHICO_GRAPH_SMALL_MODEL": "small"},
    )
    assert missing == ["GRAPH_EMBEDDING_MODEL"]
    text = env.read_text()
    assert "LLM_GATEWAY_URL=https://gw" in text  # an existing value is kept
    assert "GRAPH_LLM_MODEL=big" in text


def test_apply_settings_prompts_only_when_interactive(tmp_path: Path) -> None:
    env = tmp_path / ".env.local"
    asked: list[str] = []

    def ask(name: str, *, secret: bool) -> str:
        asked.append(f"{name}:{secret}")
        return "v"

    missing = setup.apply_settings(env, {}, interactive=True, environ={}, ask=ask)
    assert missing == []
    assert "LLM_GATEWAY_API_KEY:True" in asked
    assert "GRAPH_LLM_MODEL:False" in asked


def test_pick_email_prefers_existing_then_flag_then_git() -> None:
    assert setup.pick_email("A@Corp.com", "b@x.io", "c@y.io") == "a@corp.com"
    assert setup.pick_email("", "bad", "c@y.io") == "c@y.io"
    assert setup.pick_email("", "", "") == "dev@example.com"


def test_doctor_gateway_check_calls_embeddings_like_the_engine(tmp_path: Path) -> None:
    (tmp_path / ".env.local").write_text(
        "LLM_GATEWAY_URL=https://gw.test/\nLLM_GATEWAY_API_KEY=k\nGRAPH_EMBEDDING_MODEL=openai/text-embedding-3-small\n"
    )
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(401)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        (check,) = doctor.check_gateway(tmp_path, client)
    assert (seen[0].method, str(seen[0].url)) == ("POST", "https://gw.test/embeddings")
    assert seen[0].headers["authorization"] == "Bearer k"
    assert (check.status, check.detail, check.fix) == (doctor.FAIL, "HTTP 401", "check LLM_GATEWAY_API_KEY")


def test_doctor_version_parse_and_key_mode(home: Path) -> None:
    assert doctor.parse_version("2.24.0") >= doctor.MIN_COMPOSE
    assert doctor.parse_version("v2.23.3-desktop") < doctor.MIN_COMPOSE
    assert doctor.check_keys()[0].status == doctor.FAIL
    issuer.ensure_keys()
    assert doctor.check_keys()[0].status == doctor.OK
    paths.private_key_path().chmod(0o644)
    assert doctor.check_keys()[0].status == doctor.WARN
