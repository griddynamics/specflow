"""Regression tests for the issues found in the end-to-end QA of the launcher (BUG-01 to BUG-21)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from textual.widgets import Footer, Input, Tree

from graphico_cli import activity, doctor, envfile, gateway, integrations, manifest, proc, setup, sources, stack
from graphico_cli.api import NOT_RUNNING, Api, StackUnreachableError
from graphico_cli.sources import ProjectFile, State
from graphico_cli.tui import home as home_module
from graphico_cli.tui import splash, wizard
from graphico_cli.tui.app import GraphicoApp
from graphico_cli.tui.base import EditValueScreen
from graphico_cli.tui.home import HomeScreen
from graphico_cli.tui.settings_screen import grouped, problems
from graphico_cli.tui.sources_screen import SourcesScreen
from graphico_cli.tui.stack_screen import LogScreen, StackScreen
from tui_fakes import PID, FakeServices, report

SIZE = (120, 40)
EMBED_SMALL = "openai/text-embedding-3-small"
EMBED_LARGE = "openai/text-embedding-3-large"


async def settle(pilot: Any) -> None:
    await pilot.pause()
    await pilot.app.workers.wait_for_complete()
    await pilot.pause()


def env_file(folder: Path, **values: str) -> Path:
    path = folder / ".env.local"
    path.write_text("".join(f"{key}={value}\n" for key, value in values.items()))
    return path


def embeddings(dimension: int, seen: list[httpx.Request] | None = None) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1] * dimension}]})

    return httpx.Client(transport=httpx.MockTransport(handler))


# BUG-01: the embedding dimension is set before the first build
def test_known_models_have_their_dimension() -> None:
    assert gateway.known_dimension(EMBED_LARGE) == 3072
    assert gateway.known_dimension("text-embedding-3-small") == 1536
    assert gateway.known_dimension("acme/embed-v9") is None
    assert gateway.parse_dimension(" 3072 ") == 3072
    assert gateway.parse_dimension("0") is gateway.parse_dimension("x") is None


def test_setup_sets_the_dimension_of_a_known_model_and_refreshes_it_when_the_model_changes(tmp_path: Path) -> None:
    path = env_file(tmp_path, GRAPH_EMBEDDING_MODEL=EMBED_LARGE)
    assert setup.fill_dimension(path) == 3072
    assert envfile.read(path)["GRAPH_EMBEDDING_DIM"] == "3072"
    assert setup.fill_dimension(path) is None  # already set: kept
    envfile.update(path, {"GRAPH_EMBEDDING_MODEL": EMBED_SMALL})
    assert setup.fill_dimension(path, refresh=True) == 1536
    assert envfile.read(path)["GRAPH_EMBEDDING_DIM"] == "1536"


def test_an_unknown_model_gets_the_dimension_the_gateway_returns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gateway, "probe", lambda *_args: gateway.Probe(200, 1024))
    values = {"GRAPH_EMBEDDING_MODEL": "acme/embed", "LLM_GATEWAY_URL": "https://gw", "LLM_GATEWAY_API_KEY": "k"}
    assert gateway.embedding_dimension(values) == 1024
    assert gateway.embedding_dimension({"GRAPH_EMBEDDING_MODEL": "acme/embed"}) is None  # no gateway: unknown


def test_settings_lists_the_dimension_and_refuses_a_non_number() -> None:
    assert "GRAPH_EMBEDDING_DIM" in dict(grouped({}))["Required"]
    assert problems({"GRAPH_EMBEDDING_DIM": "lots"}) == [
        "Embedding dimension must be a whole number, for example 1536 or 3072"
    ]
    assert problems({"GRAPH_EMBEDDING_DIM": "3072"}) == []


# BUG-02: the gateway check calls what the engine calls
def _gateway_env(folder: Path, **extra: str) -> None:
    env_file(
        folder,
        LLM_GATEWAY_URL="https://gw.test/api/v1",
        LLM_GATEWAY_API_KEY="k",
        GRAPH_EMBEDDING_MODEL=EMBED_LARGE,
        **extra,
    )


def test_gateway_check_passes_when_the_engine_url_works(tmp_path: Path) -> None:
    _gateway_env(tmp_path, GRAPH_EMBEDDING_DIM="3072")
    seen: list[httpx.Request] = []
    with embeddings(3072, seen) as client:
        (check,) = doctor.check_gateway(tmp_path, client)
    assert str(seen[0].url) == "https://gw.test/api/v1/embeddings"
    assert json.loads(seen[0].content)["model"] == EMBED_LARGE
    assert (check.status, check.detail) == (doctor.OK, "reachable (3072-dimension embeddings)")


def test_gateway_check_blames_the_url_for_404_and_reports_a_dimension_mismatch(tmp_path: Path) -> None:
    _gateway_env(tmp_path)
    with httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(404))) as client:
        (check,) = doctor.check_gateway(tmp_path, client)
    assert check.detail == "HTTP 404"
    assert check.fix.startswith("check LLM_GATEWAY_URL: the engine calls https://gw.test/api/v1/embeddings")
    with embeddings(3072) as client:
        (check,) = doctor.check_gateway(tmp_path, client)  # GRAPH_EMBEDDING_DIM unset: the engine uses 1536
    assert check.status == doctor.FAIL
    assert check.detail == f"{EMBED_LARGE} returns 3072 dimensions, GRAPH_EMBEDDING_DIM is 1536"
    assert "GRAPH_EMBEDDING_DIM=3072" in check.fix


def test_the_wizard_suggests_a_url_with_v1() -> None:
    assert wizard.KEY_HINTS["LLM_GATEWAY_URL"].endswith("/v1")


# BUG-03 and BUG-08: the upload manifest
def _api(outcomes: dict[str, str]) -> Api:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/sources/uploads"):
            return httpx.Response(201, json={"source": {"id": "s1"}})
        if request.url.path.endswith("/files"):
            return httpx.Response(201, json={"outcome": outcomes[request.url.params["filename"]]})
        return httpx.Response(204)

    return Api(token=lambda: "t", transport=httpx.MockTransport(handler))


def test_same_named_files_keep_their_own_state(tmp_path: Path) -> None:
    for folder in ("a", "b"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "README.md").write_text(f"readme {folder}")
    sources.upload(_api({"README.md": "added"}), PID, [tmp_path / "a" / "README.md"], folder=tmp_path)
    uploaded = manifest.current(tmp_path, PID)
    assert set(uploaded) == {Path("a/README.md")}
    local: dict[Path, str | None] = {Path("a/README.md"): None, Path("b/README.md"): None}
    merged = sources.merge(local, [ProjectFile("README.md", "PARSED", "s1", "batch")], uploaded)
    assert merged[Path("a/README.md")].state is State.PARSED
    assert merged[Path("b/README.md")].state is State.ADDABLE  # was "parsed" and unselectable


def test_a_copy_of_project_content_is_shown_as_duplicate(tmp_path: Path) -> None:
    (tmp_path / "spec.md").write_text("same")
    (tmp_path / "dup-copy.md").write_text("same")
    files = [tmp_path / "spec.md", tmp_path / "dup-copy.md"]
    sources.upload(_api({"spec.md": "added", "dup-copy.md": "already_in_project"}), PID, files, folder=tmp_path)
    local: dict[Path, str | None] = {Path("spec.md"): None, Path("dup-copy.md"): None}
    merged = sources.merge(local, [ProjectFile("spec.md", "PARSED", "s1", "b")], manifest.current(tmp_path, PID))
    assert merged[Path("dup-copy.md")].state is State.DUPLICATE  # was "to add" forever
    assert merged[Path("spec.md")].state is State.PARSED


def test_adding_the_same_folder_again_keeps_the_files_added(tmp_path: Path) -> None:
    (tmp_path / "spec.md").write_text("spec")
    files = [tmp_path / "spec.md"]
    sources.upload(_api({"spec.md": "added"}), PID, files, folder=tmp_path)
    # `graphico add` again: the api finds the file's own earlier upload and answers "already in project"
    sources.upload(_api({"spec.md": "already_in_project"}), PID, files, folder=tmp_path)
    merged = sources.merge(
        {Path("spec.md"): None}, [ProjectFile("spec.md", "PARSED", "s1", "b")], manifest.current(tmp_path, PID)
    )
    assert merged[Path("spec.md")].state is State.PARSED  # was DUPLICATE: the second answer replaced the record
    (tmp_path / "spec.md").write_text("spec, edited")
    sources.upload(_api({"spec.md": "already_in_project"}), PID, files, folder=tmp_path)
    assert manifest.current(tmp_path, PID)[Path("spec.md")].outcome == manifest.DUPLICATE  # a changed file is new


def test_a_changed_file_or_another_project_drops_the_record(tmp_path: Path) -> None:
    file = tmp_path / "a.md"
    file.write_text("v1")
    manifest.record(tmp_path, PID, {file: ("s1", manifest.ADDED)})
    assert manifest.load(tmp_path, "other-project") == {}
    os.utime(file, ns=(1, 1))
    assert manifest.current(tmp_path, PID) == {}
    assert Path("a.md") in manifest.load(tmp_path, PID)
    manifest.forget_source(tmp_path, PID, "s1")
    assert manifest.load(tmp_path, PID) == {}


# BUG-04 and BUG-07: restart recreates, update rebuilds the local images
def _record_compose(monkeypatch: pytest.MonkeyPatch, code: int = 0, stderr: str = "") -> list[list[str]]:
    seen: list[list[str]] = []

    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(list(argv))
        return subprocess.CompletedProcess(argv, code, "", stderr)

    monkeypatch.setattr(stack.proc, "run", run)
    monkeypatch.setattr(stack, "prepare", lambda _root: "")
    return seen


def test_restart_recreates_the_services(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _record_compose(monkeypatch)
    assert stack.restart(tmp_path) == (0, "")
    assert "--force-recreate" in seen[-1]
    assert "restart" not in seen[-1]


def test_update_skips_local_builds_when_pulling_then_rebuilds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _record_compose(monkeypatch)
    assert stack.pull(tmp_path) == (0, "")
    assert "--ignore-buildable" in seen[0]
    assert "--build" in seen[1]


def test_a_failed_stack_action_says_why(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _record_compose(monkeypatch, code=1, stderr="pulling api\nError: pull access denied for graphico-api\n")
    assert stack.pull(tmp_path) == (1, "Error: pull access denied for graphico-api")


def test_a_failed_restart_says_why_the_service_stopped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    refused = {"levelname": "ERROR", "message": "config.validation.failed", "variables": ["ATLASSIAN_API_TOKEN"]}

    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "ps" in argv:
            rows = [{"Service": "api", "State": "exited"}, {"Service": "postgres", "State": "running"}]
            return subprocess.CompletedProcess(argv, 0, "\n".join(json.dumps(r) for r in rows), "")
        if "logs" in argv:
            return subprocess.CompletedProcess(argv, 0, f"graphico-api  | {json.dumps(refused)}\n", "")
        return subprocess.CompletedProcess(argv, 1, "", "dependency failed to start: container graphico-api exited (2)")

    monkeypatch.setattr(stack.proc, "run", run)
    monkeypatch.setattr(stack, "prepare", lambda _root: "")
    # was only compose's "container graphico-api exited (2)": the reason was in `docker logs` alone
    assert stack.restart(tmp_path) == (1, "api stopped: config.validation.failed: ATLASSIAN_API_TOKEN")


# BUG-05: esc on the step the wizard opened on goes back to Home and never starts the stack
@pytest.mark.asyncio
async def test_esc_from_a_later_step_returns_home_without_starting(tmp_path: Path) -> None:
    fake = FakeServices(tmp_path, report=report(project=None), agent=False)
    app = GraphicoApp(fake, splash=False)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert isinstance(app.screen, wizard.SetupScreen)
        assert wizard.STEPS[app.screen.index] == "agent"
        await pilot.press("escape")
        await settle(pilot)
        assert isinstance(app.screen, HomeScreen)
        assert ("start_stack", None) not in fake.calls


# BUG-06: a stopped stack is a sentence, not a traceback
def test_unreachable_api_says_the_stack_is_not_running() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("[Errno 61] Connection refused", request=request)

    api = Api(token=lambda: "t", transport=httpx.MockTransport(refuse))
    with pytest.raises(StackUnreachableError, match="the stack is not running") as caught:
        api.list_projects()
    assert str(caught.value) == NOT_RUNNING


# BUG-10: the splash is short
def test_the_splash_lasts_at_most_a_second() -> None:
    assert splash.DURATION <= 1.0


# BUG-11: configuration failures say what to change
def test_dimension_failures_name_the_values_to_set() -> None:
    sentence, fix = activity.explain("embedding_dim_mismatch", {"model": EMBED_LARGE, "expected": 1536, "actual": 3072})
    assert sentence == f"The embedding model {EMBED_LARGE} returns 3072 dimensions, but GRAPH_EMBEDDING_DIM is 1536."
    assert fix.startswith("Set GRAPH_EMBEDDING_DIM=3072")
    sentence, fix = activity.explain("vector_index_mismatch", {"found_dimension": 1536, "expected_dimension": 3072})
    assert "created for 1536-dimension embeddings" in sentence
    assert "graphico reset" in fix
    assert "Read the api log" not in activity.explain("vector_index_mismatch", {})[1]  # values missing: still useful


# BUG-12: PULLING / BUILDING ends when the container exists
@pytest.mark.asyncio
async def test_start_step_drops_building_once_the_container_exists(tmp_path: Path) -> None:
    app = GraphicoApp(FakeServices(tmp_path), splash=False)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        app.open_screen("start")
        await settle(pilot)
        step = app.screen.query_one(wizard.StartStep)
        step.deactivate()  # no polling: the test sets the container states itself
        step.running, step.states = True, {}
        step.on_line("api  Building")
        assert step.word("api") == "BUILDING"
        step.on_line("api  Built")
        assert "api" not in step.activity
        step.on_line("api  Building")
        step.apply_states([stack.ServiceState("api", "created", "")])
        assert "api" not in step.activity


# BUG-14: `l` on the start step shows the full log over the wizard, and esc comes back to the step
@pytest.mark.asyncio
async def test_the_full_log_of_the_start_step_keeps_the_wizard(tmp_path: Path) -> None:
    app = GraphicoApp(FakeServices(tmp_path), splash=False)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        app.open_screen("start")
        await settle(pilot)
        setup_screen = app.screen
        setup_screen.query_one(wizard.StartStep).action_full_log()
        await settle(pilot)
        assert isinstance(app.screen, LogScreen)
        await pilot.press("escape")
        await settle(pilot)
        assert app.screen is setup_screen  # was Home: the log closed every screen above it, the wizard too


# BUG-13: a worker finishing after its screen closed is ignored
@pytest.mark.asyncio
async def test_a_late_refresh_of_a_closed_screen_does_not_crash(tmp_path: Path) -> None:
    app = GraphicoApp(FakeServices(tmp_path), splash=False)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("s")
        await settle(pilot)
        closed = app.screen
        assert isinstance(closed, StackScreen)
        await pilot.press("escape")
        await settle(pilot)
        closed.apply([stack.ServiceState("api", "running", "healthy")], ["late line"])  # used to raise NoMatches
        await settle(pilot)
        assert isinstance(app.screen, HomeScreen)


# BUG-15: a partly filled group is refused before it can stop the stack, and the reason is shown
def test_partly_filled_groups_are_refused() -> None:
    found = problems({"ATLASSIAN_EMAIL": "me@example.com"})
    assert found == [
        "Jira sync needs all of its values or none: set ATLASSIAN_SITE_URL, ATLASSIAN_API_TOKEN, or clear the others"
    ]
    assert problems({"LINEAR_OAUTH_CLIENT_ID": "id"}) == [
        "LINEAR_OAUTH_CLIENT_SECRET is needed when LINEAR_OAUTH_CLIENT_ID is set"
    ]
    full = {"ATLASSIAN_SITE_URL": "https://x.atlassian.net", "ATLASSIAN_EMAIL": "me@x.io", "ATLASSIAN_API_TOKEN": "t"}
    assert problems(full) == []
    assert problems({"LANGFUSE_PUBLIC_KEY": "pk"}) == []  # Langfuse is simply off until both keys are set


def test_a_value_can_be_removed_from_the_env_file(tmp_path: Path) -> None:
    path = env_file(tmp_path, ATLASSIAN_EMAIL="me@example.com", KEEP="1")
    envfile.remove(path, ["ATLASSIAN_EMAIL"])
    assert envfile.read(path) == {"KEEP": "1"}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["secret", "plain"])
async def test_ctrl_d_in_the_edit_dialog_clears_the_value(tmp_path: Path, kind: str) -> None:
    app = GraphicoApp(FakeServices(tmp_path), splash=False)
    answers: list[str | None] = []
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        app.push_screen(EditValueScreen("Jira", secret=kind == "secret", current="me@example.com"), answers.append)
        await settle(pilot)
        assert isinstance(app.focused, Input)  # the focused Input binds ctrl+d (delete right) itself
        await pilot.press("ctrl+d")
        await settle(pilot)
    assert answers == [""]


def test_the_reason_a_service_stopped_comes_from_its_log() -> None:
    record = {"levelname": "ERROR", "message": "config.validation.failed", "variables": ["ATLASSIAN_API_TOKEN"]}
    lines = ["graphico-api  | starting", f"graphico-api  | {json.dumps(record)}", "graphico-api  | exited"]
    assert stack.failure_reason(lines) == "config.validation.failed: ATLASSIAN_API_TOKEN"
    assert stack.failure_reason(["plain line", "Error: port in use"]) == "Error: port in use"
    assert stack.failure_reason(["all good"]) == ""


def test_a_captured_program_never_reads_the_terminal() -> None:
    # Found in the end-to-end rerun: `claude mcp list` (Integrations) kept the terminal as stdin and took keys
    # meant for the UI, so esc was sometimes lost. A captured run reads nothing.
    done = proc.run([sys.executable, "-c", "import sys; print(repr(sys.stdin.read()))"], capture=True)
    assert done.stdout.strip() == "''"


# BUG-16: space works on a freshly opened Sources screen
@pytest.mark.asyncio
async def test_space_selects_right_after_opening_sources(tmp_path: Path) -> None:
    (tmp_path / "materials").mkdir()
    (tmp_path / "materials" / "notes.md").write_text("x")
    app = GraphicoApp(FakeServices(tmp_path, files=[ProjectFile("other.md", "PARSED", "s1", "b")]), splash=False)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("f")
        await settle(pilot)
        screen = app.screen
        assert isinstance(screen, SourcesScreen)
        assert screen.query_one("#tree", Tree).cursor_node is not None
        await pilot.press("space")
        assert screen.selected == {Path("materials/notes.md")}


# BUG-17: no "CLEAR" while the gap run still looks
def test_gaps_row_says_checking_while_a_gap_run_runs() -> None:
    built = report()
    built["graph"]["status"] = "succeeded"
    built["gaps_open"], built["gaps_running"] = 0, True
    assert home_module._gaps_row(built).word == "CHECKING"
    built["gaps_open"] = 2
    assert home_module._gaps_row(built).word == "2 OPEN"
    built["gaps_open"], built["gaps_running"] = 0, False
    assert home_module._gaps_row(built).word == "CLEAR"


# BUG-18: a poll that answers late cannot paint an older state
@pytest.mark.asyncio
async def test_home_drops_the_answer_of_an_older_poll(tmp_path: Path) -> None:
    app = GraphicoApp(FakeServices(tmp_path), splash=False)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        home = app.screen
        assert isinstance(home, HomeScreen)
        fresh = home.report
        stale = report(project=None)
        home.apply_report(stale, "", home._generation - 1)
        assert home.report is fresh


# BUG-19: the log filter is visible above the footer
@pytest.mark.asyncio
async def test_the_log_filter_is_not_hidden_by_the_footer(tmp_path: Path) -> None:
    app = GraphicoApp(FakeServices(tmp_path), splash=False)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("s")
        await settle(pilot)
        await pilot.press("slash")
        await pilot.press("a", "p", "i")
        await pilot.pause()
        screen = app.screen
        box = screen.query_one("#filter", Input)
        footer = screen.query_one(Footer)
        assert box.region.height >= 1
        assert box.region.bottom <= footer.region.y
        assert box.value == "api"
        assert "filter: api" in str(screen.query_one("#frame").border_title)


# BUG-20: a configured MCP that needs sign-in is not READY
def test_mcp_health_decides_the_state() -> None:
    listing = (
        "notion: https://mcp.notion.com/mcp (HTTP) - ! Needs authentication\n"
        "linear: https://mcp.linear.app/mcp (HTTP) - ✗ Failed to connect\n"
        "dropbox: https://mcp.dropbox.com/mcp (HTTP) - ✔ Connected\n"
    )
    found = integrations.detect(integrations.parse_claude_list(listing), None)
    assert found["notion"] == integrations.SIGN_IN
    assert found["linear"] == integrations.ERROR
    assert found["dropbox"] == integrations.READY


# BUG-21: Home shows a connected agent at once
@pytest.mark.asyncio
async def test_home_shows_an_agent_connected_from_the_agent_screen(tmp_path: Path) -> None:
    app = GraphicoApp(FakeServices(tmp_path, agent=False), splash=False)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        home = app.screen
        assert isinstance(home, HomeScreen)
        assert not home.agent
        app.agent_connected()
        assert home.agent
