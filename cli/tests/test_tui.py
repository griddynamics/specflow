"""Pilot tests of the terminal UI: every phase 1 call is behind ``FakeServices``."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from textual.pilot import Pilot
from textual.widgets import Input, OptionList, Static, Tree

from graphico_cli import doctor, integrations, status
from graphico_cli.api import ApiError
from graphico_cli.tui import glyph, splash, theme, wizard
from graphico_cli.tui import home as home_module
from graphico_cli.tui.agent_connect import AgentList
from graphico_cli.tui.agent_screen import STEPS, AgentScreen, StepList
from graphico_cli.tui.app import GraphicoApp, GraphicoCommands
from graphico_cli.tui.base import AppScreen
from graphico_cli.tui.graph_screen import GraphScreen
from graphico_cli.tui.home import HomeScreen
from graphico_cli.tui.integrations_screen import IntegrationDetail, IntegrationsScreen
from graphico_cli.tui.settings_screen import SettingsScreen
from graphico_cli.tui.sources_screen import SourcesScreen
from graphico_cli.tui.splash import SplashScreen
from graphico_cli.tui.stack_screen import LogScreen, StackScreen
from tui_fakes import CANARY, PID, FakeServices, report

SIZE = (120, 40)


async def settle(pilot: Pilot[None]) -> None:
    await pilot.pause()
    await pilot.app.workers.wait_for_complete()
    await pilot.pause()


def make(tmp_path: Path, **over: Any) -> tuple[GraphicoApp, FakeServices]:
    fake = FakeServices(tmp_path, **over)
    return GraphicoApp(fake, splash=False), fake


@pytest.mark.asyncio
async def test_splash_any_key_skips(tmp_path: Path) -> None:
    fake = FakeServices(tmp_path)
    app = GraphicoApp(fake, splash=True)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        assert isinstance(app.screen, SplashScreen)
        await pilot.press("x")
        await settle(pilot)
        assert isinstance(app.screen, HomeScreen)


@pytest.mark.asyncio
async def test_splash_runs_checks_and_ends_after_animation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(splash, "DURATION", 0.2)
    # BUG-09: hold the checks' "ready" so the splash stays however long start-up takes on this machine
    monkeypatch.setattr(splash.SplashScreen, "mark_ready", lambda _self: None)
    fake = FakeServices(tmp_path)
    app = GraphicoApp(fake, splash=True)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        assert isinstance(app.screen, SplashScreen)
        art = app.screen.query_one(splash.SplashArt)
        assert "loading" in str(art.render())
        art.ready = True
        await pilot.pause(0.6)
        await settle(pilot)
        assert isinstance(app.screen, HomeScreen)
        assert fake.status_calls >= 1


@pytest.mark.asyncio
async def test_first_run_opens_setup_then_esc_returns_home(tmp_path: Path) -> None:
    app, _ = make(tmp_path, first=True)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert isinstance(app.screen, wizard.SetupScreen)
        assert app.screen.index == 1  # every check passed during the splash: keys first
        await pilot.press("escape")
        await settle(pilot)
        assert app.screen.index == 0
        await pilot.press("escape")
        await settle(pilot)
        assert isinstance(app.screen, HomeScreen)


@pytest.mark.asyncio
async def test_no_setup_screen_when_configured(tmp_path: Path) -> None:
    app, _ = make(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert isinstance(app.screen, HomeScreen)


@pytest.mark.asyncio
async def test_wizard_walks_all_five_steps_and_esc_goes_back(tmp_path: Path) -> None:
    app, fake = make(tmp_path, first=True, env={})
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        setup = app.screen
        assert isinstance(setup, wizard.SetupScreen)
        assert setup.index == 1  # checks passed during the splash
        await pilot.press("escape")  # back to check, which shows them
        await settle(pilot)
        assert setup.index == 0
        await pilot.press("enter")  # check -> keys
        await settle(pilot)
        assert setup.index == 1
        await pilot.press("enter")  # nothing typed: stays, says what is missing
        await settle(pilot)
        assert setup.index == 1
        for key, value in {
            "LLM_GATEWAY_URL": "https://gw.example",
            "LLM_GATEWAY_API_KEY": CANARY,
            "GRAPH_LLM_MODEL": "m1",
            "GRAPH_SMALL_MODEL": "m2",
            "GRAPH_EMBEDDING_MODEL": "m3",
        }.items():
            setup.query_one(f"#k-{key}", Input).value = value
        setup.query_one("#k-GRAPH_EMBEDDING_DIM", Input).focus()  # optional: blank takes it from the model
        await pilot.press("enter")  # last field submits
        await settle(pilot)
        saved = next(v for name, v in fake.calls if name == "save_keys")
        assert saved["LLM_GATEWAY_API_KEY"] == CANARY
        assert "GRAPH_EMBEDDING_DIM" not in saved
        assert setup.index == 2  # start: the fake stack is already running
        assert not isinstance(app.focused, Input)  # BUG-14: the keys step's reload no longer takes focus back
        await pilot.press("enter")
        await settle(pilot)
        assert setup.index == 3
        await pilot.press("escape")  # back to start
        await settle(pilot)
        assert setup.index == 2
        await pilot.press("enter")
        await settle(pilot)
        await pilot.press("enter")  # agent: connect Claude Code (found)
        await settle(pilot)
        assert ("connect", "claude") in fake.calls
        assert setup.index == 4
        setup.query_one("#new-project", Input).value = "acme"
        await pilot.press("enter")
        await settle(pilot)
        assert ("bind", (None, "acme")) in fake.calls
        assert isinstance(app.screen, HomeScreen)


@pytest.mark.asyncio
async def test_check_step_blocks_on_failed_check(tmp_path: Path) -> None:
    failing = [doctor.Check("docker memory", doctor.FAIL, "4 GiB", "give Docker at least 8 GiB")]
    app, _ = make(tmp_path, first=True, checks=failing)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        setup = app.screen
        assert isinstance(setup, wizard.SetupScreen)
        await pilot.press("enter")
        await settle(pilot)
        assert setup.index == 0
        assert "give Docker at least 8 GiB" in str(setup.query_one("#lines", Static).content)


SCREENS = (
    "stack",
    "sources",
    "graph",
    "integrations",
    "settings",
    "setup",
    "doctor",
    "start",
    "agent",
    "project",
    "logs",
)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", SCREENS)
async def test_esc_goes_back_from_every_screen(tmp_path: Path, name: str) -> None:
    app, _ = make(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        app.open_screen(name)
        await settle(pilot)
        screen = app.screen
        assert isinstance(screen, AppScreen)
        binding = screen.active_bindings["escape"].binding
        assert binding.description == "back"
        await pilot.press("escape")
        await settle(pilot)
        assert isinstance(app.screen, HomeScreen)


@pytest.mark.asyncio
async def test_home_renders_state_words(tmp_path: Path) -> None:
    app, _ = make(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        rows = app.screen.rows  # type: ignore[attr-defined]
        assert rows["Stack"] == "RUNNING"
        assert rows["Sources"] == "12 FILES"
        assert rows["Graph"] == "DONE"
        assert rows["Gaps"].startswith('14 OPEN → ask your agent: "answer gaps"')
        assert rows["Plan"] == "READY p generate"
        assert rows["Agent"] == "CONNECTED"
        assert "14 OPEN" in str(app.screen.query_one("#row-gaps", Static).content)


@pytest.mark.asyncio
async def test_home_shows_a_stopped_stack(tmp_path: Path) -> None:
    stopped = report(stack={"api": False, "mcp": False}, graph={"status": None, "changes": {}}, gaps_open=0)
    app, _ = make(tmp_path, report=stopped)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        rows = app.screen.rows  # type: ignore[attr-defined]
        assert rows["Stack"] == "STOPPED"
        assert rows["Graph"] == "—"
        assert rows["Gaps"] == "—"
        assert rows["Plan"] == "—"


@pytest.mark.asyncio
async def test_home_gaps_copy_and_plan_start(tmp_path: Path) -> None:
    app, fake = make(tmp_path)
    copied: list[str] = []
    app.copy_to_clipboard = copied.append  # type: ignore[method-assign]
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("c")
        assert copied == ["answer gaps"]
        await pilot.press("p")
        await settle(pilot)
        assert ("plan", None) in fake.calls


@pytest.mark.asyncio
async def test_home_navigation_keys(tmp_path: Path) -> None:
    app, _ = make(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        for key, screen in (
            ("s", StackScreen),
            ("f", SourcesScreen),
            ("g", GraphScreen),
            ("i", IntegrationsScreen),
            ("comma", SettingsScreen),
        ):
            await pilot.press(key)
            await settle(pilot)
            assert isinstance(app.screen, screen)
            await pilot.press("escape")
            await settle(pilot)
        await pilot.press("q")
        await pilot.pause()
        assert not app.is_running or app._exit


@pytest.mark.asyncio
async def test_q_quits_only_on_home(tmp_path: Path) -> None:
    app, _ = make(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("g")
        await settle(pilot)
        await pilot.press("q")
        await pilot.pause()
        assert isinstance(app.screen, GraphScreen)


@pytest.mark.asyncio
async def test_home_polls_only_while_visible(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(home_module, "POLL_SECONDS", 0.05)
    app, fake = make(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.pause(0.3)
        assert fake.status_calls > 2
        await pilot.press("g")
        await settle(pilot)
        before = fake.status_calls
        await pilot.pause(0.3)
        # the graph screen polls on its own; Home does not
        assert isinstance(app.screen, GraphScreen)
        assert fake.status_calls - before <= 1  # the graph screen's own 2 s timer has not fired


@pytest.mark.asyncio
async def test_narrow_terminal_hides_the_glyph_and_80x24_works(tmp_path: Path) -> None:
    app, _ = make(tmp_path)
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(pilot)
        assert app.screen.has_class("-narrow")
        assert not app.screen.query_one("#glyph").display
        assert app.screen.rows["Stack"] == "RUNNING"  # type: ignore[attr-defined]
    wide, _ = make(tmp_path)
    async with wide.run_test(size=(140, 40)) as pilot:
        await settle(pilot)
        assert not wide.screen.has_class("-narrow")
        assert wide.screen.query_one("#glyph").display


@pytest.mark.asyncio
async def test_settings_masks_secrets_and_blank_keeps_the_value(tmp_path: Path) -> None:
    app, fake = make(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("comma")
        await settle(pilot)
        screen = app.screen
        assert isinstance(screen, SettingsScreen)
        tree = screen.query_one("#tree", Tree)
        shown = " ".join(str(n.label) for n in screen.leaves.values())
        assert CANARY not in shown
        assert "••••••••" in str(screen.leaves["LLM_GATEWAY_API_KEY"].label)
        assert "https://gateway.example" in str(screen.leaves["LLM_GATEWAY_URL"].label)
        tree.move_cursor(screen.leaves["LLM_GATEWAY_API_KEY"])
        await pilot.press("enter")
        await settle(pilot)
        await pilot.press("enter")  # blank: keeps the stored value
        await settle(pilot)
        assert not screen.pending
        await pilot.press("ctrl+s")
        await settle(pilot)
        assert not [c for c in fake.calls if c[0] == "write_env"]
        await pilot.press("enter")
        await settle(pilot)
        app.screen.query_one("#value", Input).value = "sk-new-999"
        await pilot.press("enter")
        await settle(pilot)
        assert screen.pending == {"LLM_GATEWAY_API_KEY": "sk-new-999"}
        assert "sk-new-999" not in str(screen.leaves["LLM_GATEWAY_API_KEY"].label)
        await pilot.press("ctrl+s")
        await settle(pilot)
        assert ("write_env", {"LLM_GATEWAY_API_KEY": "sk-new-999"}) in fake.calls
        assert not screen.pending


@pytest.mark.asyncio
async def test_settings_groups_are_folded_except_required(tmp_path: Path) -> None:
    env = {"LLM_GATEWAY_URL": "u", "LANGFUSE_BASE_URL": "https://lf", "UNLISTED_THING": "1"}
    app, _ = make(tmp_path, env=env)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("comma")
        await settle(pilot)
        groups = {str(n.label).split("  ")[0].strip(): n for n in app.screen.query_one("#tree", Tree).root.children}
        assert groups["Required"].is_expanded
        assert not groups["Langfuse"].is_expanded
        assert not groups["Advanced"].is_expanded
        assert "on" in str(groups["Langfuse"].label)


@pytest.mark.asyncio
async def test_integrations_detail_shows_prompt_or_install_command(tmp_path: Path) -> None:
    words = {t.key: integrations.NO_MCP for t in integrations.TOOLS}
    words["notion"] = integrations.READY
    app, fake = make(tmp_path, words=words)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("i")
        await settle(pilot)
        screen = app.screen
        assert isinstance(screen, IntegrationsScreen)
        options = screen.query_one("#tools", OptionList)
        assert "READY" in str(options.get_option("notion").prompt)
        assert "NO MCP" in str(options.get_option("google-drive").prompt)
        options.highlighted = options.get_option_index("notion")
        await pilot.press("enter")
        await settle(pilot)
        detail = app.screen
        assert isinstance(detail, IntegrationDetail)
        body = str(detail.query_one("#detail", Static).content)
        assert "Import the Notion page" in body
        assert "claude mcp add" not in body
        keys = detail.active_bindings
        assert keys["c"].binding.description == "copy prompt"
        assert "enter" not in keys
        await pilot.press("escape")
        await settle(pilot)
        options.highlighted = options.get_option_index("linear")
        await pilot.press("enter")
        await settle(pilot)
        detail = app.screen
        assert isinstance(detail, IntegrationDetail)
        body = str(detail.query_one("#detail", Static).content)
        assert "claude mcp add --transport http linear" in body
        assert "Import the" not in body
        assert detail.active_bindings["c"].binding.description == "copy"
        assert detail.active_bindings["enter"].binding.description == "run it"
        await pilot.press("enter")
        await settle(pilot)
        assert ("run_add_line", "linear") in fake.calls


@pytest.mark.asyncio
async def test_export_detail_uses_the_export_prompt(tmp_path: Path) -> None:
    words = {t.key: integrations.READY for t in integrations.TOOLS}
    app, _ = make(tmp_path, words=words)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("i")
        await settle(pilot)
        options = app.screen.query_one("#tools", OptionList)
        options.highlighted = options.get_option_index("jira")
        await pilot.press("enter")
        await settle(pilot)
        assert "Export the Graphico plan to Jira project" in str(app.screen.query_one("#detail", Static).content)


@pytest.mark.asyncio
async def test_palette_lists_every_command(tmp_path: Path) -> None:
    app, _ = make(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        provider = GraphicoCommands(app.screen, None)
        names = {hit.text async for hit in provider.discover()}
        assert {
            "Setup",
            "Doctor",
            "Start stack",
            "Stop stack",
            "Update images",
            "Agent",
            "Add files",
            "Switch project",
            "Copy MCP snippet",
            "Open logs",
            "Build graph",
            "Rebuild graph",
            "Generate plan",
        } <= names
        await pilot.press("ctrl+p")
        await pilot.pause()
        assert type(app.screen).__name__ == "CommandPalette"
        await pilot.press(*"bui")
        await pilot.pause(0.3)
        palette = app.screen
        options = palette.query_one("CommandList", OptionList)
        shown = " ".join(str(options.get_option_at_index(i).prompt) for i in range(options.option_count))
        assert "Build graph" in shown
        assert "Doctor" not in shown


@pytest.mark.asyncio
async def test_palette_build_command_starts_a_build(tmp_path: Path) -> None:
    app, fake = make(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        callback = next(c for n, _, c in app.palette_commands() if n == "Build graph")
        callback()
        await settle(pilot)
        assert ("build", None) in fake.calls


@pytest.mark.asyncio
async def test_stack_screen_actions(tmp_path: Path) -> None:
    app, fake = make(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("s")
        await settle(pilot)
        screen = app.screen
        assert isinstance(screen, StackScreen)
        assert screen.words == dict.fromkeys(("postgres", "issuer", "api", "mcp"), "RUNNING")
        await pilot.press("r")
        await settle(pilot)
        assert ("restart", None) in fake.calls
        await pilot.press("x")
        await pilot.pause()
        await pilot.press("y")
        await settle(pilot)
        assert ("stop", None) in fake.calls
        await pilot.press("enter")  # service detail
        await settle(pilot)
        assert app.screen.__class__.__name__ == "LogScreen"
        assert "8100" in str(app.screen.query_one("#info", Static).content)


@pytest.mark.asyncio
async def test_graph_screen_stages(tmp_path: Path) -> None:
    app, fake = make(tmp_path, report=report(graph={"status": "running", "changes": {}}, gaps_open=0))
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("g")
        await settle(pilot)
        assert app.screen.lines[:2] == ["✔ parse", "● build"]  # type: ignore[attr-defined]
        await pilot.press("b")
        await settle(pilot)
        assert ("build", None) in fake.calls


def test_state_words_are_coloured_by_meaning() -> None:
    assert theme.word_style("RUNNING") == theme.OK
    assert theme.word_style("BUILDING") == theme.WORKING
    assert theme.word_style("FAILED") == theme.FAILED
    assert theme.word_style("—") == theme.MUTED
    assert theme.word_style("14 OPEN") == theme.WORKING
    assert theme.gradient(0) == theme.GRADIENT_FROM
    assert theme.gradient(1) == theme.GRADIENT_TO


def test_glyph_density_follows_the_count_and_gaps_blink() -> None:
    assert glyph.node_count(None) == glyph.AMBIENT_NODES
    assert glyph.node_count(0) < glyph.node_count(40) <= glyph.MAX_NODES
    drawn = glyph.draw(40, 12, nodes=20, gap_nodes=frozenset({19}), blink_on=True)
    assert "◉" in drawn.plain
    assert "◉" not in glyph.draw(40, 12, nodes=20, gap_nodes=frozenset({19}), blink_on=False).plain


@pytest.mark.asyncio
async def test_agent_step_shows_and_copies_the_highlighted_command(tmp_path: Path) -> None:
    app, _ = make(tmp_path, first=True)
    copied: list[str] = []
    app.copy_to_clipboard = copied.append  # type: ignore[method-assign]
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        setup = app.screen
        assert isinstance(setup, wizard.SetupScreen)
        setup.go(3)
        await settle(pilot)
        command = setup.query_one("#snippet", Static)
        assert "claude mcp add-json" in str(command.render())
        await pilot.press("c")
        await pilot.press("down")
        await settle(pilot)
        assert "[mcp_servers.graphico]" in str(command.render())
        await pilot.click("#snippet")
        await settle(pilot)
    assert copied == ["claude mcp add-json graphico '{}'", "[mcp_servers.graphico]"]


@pytest.mark.asyncio
async def test_first_run_waits_for_the_splash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(splash, "DURATION", 60.0)  # longer than any start-up: no race with the clock (BUG-09)
    fake = FakeServices(tmp_path, first=True)
    app = GraphicoApp(fake, splash=True)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause(0.2)
        assert isinstance(app.screen, SplashScreen)  # checks are done, the splash still plays
        monkeypatch.setattr(splash, "DURATION", 0.01)  # the animation ends at the next tick
        await pilot.pause(0.3)
        await settle(pilot)
        assert isinstance(app.screen, wizard.SetupScreen)


@pytest.mark.parametrize("step", ["project", "start"])
@pytest.mark.asyncio
async def test_unbound_folder_opens_the_step_it_needs(tmp_path: Path, step: str) -> None:
    stack_up = step == "project"
    fake_report = report(project=None, stack={"api": stack_up, "mcp": stack_up})
    app, _ = make(tmp_path, report=fake_report)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert isinstance(app.screen, wizard.SetupScreen)
        assert wizard.STEPS[app.screen.index] == step


NEXT_CASES: list[tuple[dict[str, Any], bool, str, str]] = [
    ({"stack": {"api": False, "mcp": False}}, True, "Stack", "start"),
    ({"project": None}, True, "Sources", "project"),
    ({"sources": {"files": 0, "processed": 0}, "graph": {"status": None, "changes": {}}}, True, "Sources", "sources"),
    ({"sources": {"files": 5, "processed": 2}, "graph": {"status": None, "changes": {}}}, True, "Sources", "sources"),
    ({"graph": {"status": None, "changes": {}}}, True, "Graph", "build"),
    ({"graph": {"status": "failed", "changes": {}}}, True, "Graph", "build"),
    ({"graph": {"status": "running", "changes": {}}}, True, "Graph", "graph"),
    ({}, False, "Agent", "agent"),
    ({}, True, "Gaps", "copy"),
    ({"gaps_open": 0, "plan": {"status": "running", "has_plan": False}}, True, "Plan", "none"),
    ({"gaps_open": 0}, True, "Plan", "plan"),
    ({"gaps_open": 0, "plan": {"status": "idle", "has_plan": True}}, True, "Plan", "integrations"),
]


@pytest.mark.parametrize(("over", "agent", "row", "action"), NEXT_CASES)
def test_next_step_covers_every_state(over: dict[str, Any], *, agent: bool, row: str, action: str) -> None:
    step = home_module.next_step(report(**over), agent=agent)
    assert step is not None
    assert (step.row, step.action) == (row, action)
    assert step.sentence


def test_next_step_texts_and_stale_binding() -> None:
    assert home_module.next_step(None, agent=True) is None
    parsing = home_module.next_step(report(sources={"files": 5, "processed": 2}, graph={"status": None}), agent=True)
    assert parsing is not None
    assert parsing.sentence == "Reading your files: 2 of 5."
    stale = home_module.next_step(report(project=None, project_stale=True), agent=True)
    assert stale is not None
    assert stale.sentence == "This folder's project no longer exists. Link it to a project."


@pytest.mark.asyncio
async def test_fresh_project_home_shows_next_row_and_sentence(tmp_path: Path) -> None:
    fresh = report(sources={"files": 0, "processed": 0}, graph={"status": None, "changes": {}}, gaps_open=0)
    app, _ = make(tmp_path, report=fresh)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert str(app.screen.query_one("#row-sources", Static).content).strip() == "▸ Sources  NEXT"
        assert str(app.screen.query_one("#next", Static).content).startswith("Add the documents Graphico should read")
        assert str(app.screen.query_one("#next", Static).content).endswith("f")
        assert app.screen.rows["Graph"] == "—"  # type: ignore[attr-defined]
        await pilot.press("enter")
        await settle(pilot)
        assert isinstance(app.screen, SourcesScreen)


@pytest.mark.asyncio
async def test_selection_starts_on_the_recommended_row_and_moves(tmp_path: Path) -> None:
    app, _ = make(tmp_path)  # gaps open: recommended row is Gaps
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        home = app.screen
        assert home.selected == "Gaps"  # type: ignore[attr-defined]
        assert str(home.query_one("#row-gaps", Static).content).startswith("▸ ")
        await pilot.press("down")
        assert home.selected == "Plan"  # type: ignore[attr-defined]
        await pilot.press("k", "k", "k")
        assert home.selected == "Sources"  # type: ignore[attr-defined]
        assert str(home.query_one("#row-sources", Static).content).startswith("▸ ")
        assert str(home.query_one("#row-gaps", Static).content).startswith("  ")
        await pilot.press("j")
        await settle(pilot)  # a poll does not snap the selection back
        assert home.selected == "Graph"  # type: ignore[attr-defined]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("steps", "screen"),
    [(0, StackScreen), (1, SourcesScreen), (2, GraphScreen), (5, AgentScreen)],
)
async def test_enter_opens_the_selected_row(tmp_path: Path, steps: int, screen: type) -> None:
    app, fake = make(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("k", "k", "k")  # Gaps -> Stack
        await pilot.press(*["down"] * steps)
        await pilot.press("enter")
        await settle(pilot)
        assert isinstance(app.screen, screen)
    assert not [call for call in fake.calls if call[0] in ("build", "plan")]


@pytest.mark.asyncio
@pytest.mark.parametrize(("row_downs", "step"), [(0, 2), (1, 3)])
async def test_gaps_and_plan_rows_open_the_agent_screen_on_their_step(
    tmp_path: Path, row_downs: int, step: int
) -> None:
    app, _ = make(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press(*["down"] * row_downs)
        await pilot.press("enter")
        await settle(pilot)
        assert isinstance(app.screen, AgentScreen)
        assert app.screen.query_one(StepList).highlighted == step
        assert isinstance(app.focused, StepList)


@pytest.mark.asyncio
async def test_clicking_a_row_opens_it(tmp_path: Path) -> None:
    app, _ = make(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.click("#row-graph")
        await settle(pilot)
        assert isinstance(app.screen, GraphScreen)


@pytest.mark.asyncio
async def test_enter_never_starts_work_but_b_builds(tmp_path: Path) -> None:
    app, fake = make(tmp_path, report=report(graph={"status": None, "changes": {}}, gaps_open=0))
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        home = app.screen
        assert home.selected == "Graph"  # type: ignore[attr-defined]
        assert str(home.query_one("#next", Static).content).endswith("b")
        assert home.active_bindings["b"].binding.show
        await pilot.press("enter")
        await settle(pilot)
        assert isinstance(app.screen, GraphScreen)
        assert not [call for call in fake.calls if call[0] == "build"]
        await pilot.press("escape")
        await pilot.press("b")
        await settle(pilot)
        assert ("build", None) in fake.calls


@pytest.mark.asyncio
async def test_action_keys_show_in_the_footer_only_when_recommended(tmp_path: Path) -> None:
    app, fake = make(tmp_path)  # gaps open: neither b nor p is the recommended step
    copied: list[str] = []
    app.copy_to_clipboard = copied.append  # type: ignore[method-assign]
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        shown = {key for key, active in app.screen.active_bindings.items() if active.binding.show}
        assert "enter" in shown
        assert not shown & {"b", "p", "u"}
        await pilot.press("c")
        assert copied == ["answer gaps"]
        await pilot.press("p")  # still works while hidden
        await settle(pilot)
        assert ("plan", None) in fake.calls


@pytest.mark.asyncio
async def test_agent_row_opens_the_agent_screen_when_not_connected(tmp_path: Path) -> None:
    app, _ = make(tmp_path, agent=False)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert app.screen.rows["Agent"] == "NOT CONNECTED"  # type: ignore[attr-defined]
        assert app.screen.selected == "Agent"  # type: ignore[attr-defined]
        await pilot.press("enter")
        await settle(pilot)
        assert isinstance(app.screen, AgentScreen)


def agent_words(screen: Any) -> list[str]:
    return [str(o.prompt) for o in screen.query_one("#agents", OptionList).options]


def step_lines(screen: Any) -> list[str]:
    return [str(o.prompt).rstrip() for o in screen.query_one(StepList).options]


@pytest.mark.asyncio
async def test_m_opens_the_agent_screen_and_connects(tmp_path: Path) -> None:
    app, fake = make(tmp_path, agent=False)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("m")
        await settle(pilot)
        assert isinstance(app.screen, AgentScreen)
        assert app.screen.query_one("#frame").border_title == "agent"
        assert [w.split()[-1] for w in agent_words(app.screen)] == ["FOUND", "MISSING", "snippet", "INSTALLED"]
        snippet = app.screen.query_one("#snippet", Static)
        assert snippet.display
        assert "claude mcp add-json" in str(snippet.render())
        assert not app.screen.query_one("#restart", Static).display
        await pilot.press("enter")  # Claude Code
        await settle(pilot)
        assert ("connect", "claude") in fake.calls
        restart = app.screen.query_one("#restart", Static)
        assert str(restart.content) == "Restart your agent session so it loads the server."
        assert restart.display
        assert "CONNECTED" in agent_words(app.screen)[0]
        assert not snippet.display  # a connected agent needs no command
        await pilot.press("escape")
        await settle(pilot)
        assert isinstance(app.screen, HomeScreen)


@pytest.mark.asyncio
async def test_agent_screen_shows_the_command_only_for_agents_not_connected(tmp_path: Path) -> None:
    app, _ = make(tmp_path)  # Claude Code connected, Codex missing
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        app.open_screen("agent")
        await settle(pilot)
        snippet = app.screen.query_one("#snippet", Static)
        assert "CONNECTED" in agent_words(app.screen)[0]
        assert not snippet.display
        await pilot.press("down")
        await settle(pilot)
        assert snippet.display
        assert "[mcp_servers.graphico]" in str(snippet.render())
        await pilot.press("down", "down")  # Other, Skills
        await settle(pilot)
        assert not snippet.display


@pytest.mark.asyncio
async def test_agent_screen_skills_row(tmp_path: Path) -> None:
    app, fake = make(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        app.open_screen("agent")
        await settle(pilot)
        assert agent_words(app.screen)[3].split()[-1] == "INSTALLED"
        await pilot.press("s")
        await settle(pilot)
        assert fake.calls.count(("skills", None)) == 1
        await pilot.press("down", "down", "down", "enter")
        await settle(pilot)
        assert fake.calls.count(("skills", None)) == 2


STEP_CASES = [
    (
        "fresh",
        {"sources": {"files": 0, "processed": 0}, "graph": {"status": None, "changes": {}}},
        ["next", "", "", ""],
    ),
    ("files", {"graph": {"status": None, "changes": {}}}, ["done", "next", "", ""]),
    ("built with gaps", {}, ["done", "done", "next", ""]),
    ("gaps answered", {"gaps_open": 0}, ["done", "done", "done", "next"]),
    ("plan done", {"gaps_open": 0, "plan": {"status": "idle", "has_plan": True}}, ["done", "done", "done", "done"]),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "over", "states"), STEP_CASES)
async def test_agent_screen_steps_follow_the_status_report(
    tmp_path: Path, name: str, over: dict[str, Any], states: list[str]
) -> None:
    del name
    app, _ = make(tmp_path, report=report(**over))
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        app.open_screen("agent")
        await settle(pilot)
        lines = step_lines(app.screen)
        for number, (line, state) in enumerate(zip(lines, states, strict=True), 1):
            assert (f"✔ {number}" in line) == (state == "done")
            assert (f"▸ {number}" in line and line.endswith("NEXT")) == (state == "next")
        assert [name for name, _, _ in STEPS] == [
            "Add your materials",
            "Build the knowledge graph",
            "Answer the gaps with your agent",
            "Generate the plan and export it",
        ]
        if "next" in states:  # the highlight starts on the step to do
            assert app.screen.query_one(StepList).highlighted == states.index("next")


@pytest.mark.asyncio
async def test_agent_screen_detail_line_copy_and_local_keys(tmp_path: Path) -> None:
    app, fake = make(tmp_path)
    copied: list[str] = []
    app.copy_to_clipboard = copied.append  # type: ignore[method-assign]
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        app.open_screen("agent")
        await settle(pilot)
        detail = app.screen.query_one("#detail", Static)
        assert str(detail.render()) == 'Say to your agent  "Answer the open Graphico gaps"'  # step 3: no key
        await pilot.press("down", "down", "down", "down")  # Codex, Other, Skills, then onto the steps
        await settle(pilot)
        assert isinstance(app.focused, StepList)
        assert app.screen.query_one(StepList).highlighted == 0
        assert str(detail.render()) == 'Say to your agent  "Add materials/ to Graphico"    or  f'
        await pilot.press("down", "c")
        await settle(pilot)
        assert str(detail.render()) == 'Say to your agent  "Build the Graphico graph"    or  b'
        await pilot.press("enter")  # nothing special on a step row
        await pilot.press("b")
        await settle(pilot)
        assert ("build", None) in fake.calls
        await pilot.press("down", "down")
        await settle(pilot)
        assert str(detail.render()).endswith('Jira"    or  p')
        await pilot.press("p")
        await settle(pilot)
        assert ("plan", None) in fake.calls
        await pilot.press("up", "up", "up", "up")  # back over the edge to the agent rows
        await settle(pilot)
        assert isinstance(app.focused, AgentList)
        await pilot.press("f")
        await settle(pilot)
        assert type(app.screen).__name__ == "SourcesScreen"
    assert copied == ["Build the Graphico graph"]


@pytest.mark.asyncio
async def test_agent_screen_footer_lists_only_the_live_keys(tmp_path: Path) -> None:
    app, _ = make(tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        app.open_screen("agent")
        await settle(pilot)

        def shown() -> list[str]:
            bindings = app.screen.active_bindings.values()
            return [b.binding.description for b in bindings if b.binding.show and b.enabled]

        assert shown() == ["select", "connect", "copy", "back"]
        await pilot.press("down", "down", "down")  # Skills row: enter is not "connect"
        await settle(pilot)
        assert shown() == ["select", "copy", "back"]


@pytest.mark.asyncio
async def test_stale_binding_opens_the_wizard_on_project(tmp_path: Path) -> None:
    app, _ = make(tmp_path, report=report(project=None, project_stale=True))
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert isinstance(app.screen, wizard.SetupScreen)
        assert wizard.STEPS[app.screen.index] == "project"
        home = app.screen_stack[1]
        assert "no longer exists" in str(home.query_one("#next", Static).content)
        assert "─" not in str(home.query_one("#frame").border_title)


def test_status_reports_a_deleted_project_as_missing(tmp_path: Path) -> None:
    class Gone:
        def sources_status(self, _id: str) -> dict[str, Any]:
            raise ApiError(404, "project_not_found", "The project does not exist.")

    data: dict[str, Any] = {"project": {"id": "x", "name": "old"}, "sources": {}, "graph": {}, "plan": {}}
    status._fill(data, Gone(), "x")  # type: ignore[arg-type]
    assert data["project"] is None
    assert data["project_stale"] is True
    assert "error" not in data


FAILED_BUILD_LOG = [
    json.dumps(row)
    for row in (
        {
            "asctime": "2026-12-14T19:13:26.760Z",
            "levelname": "INFO",
            "event": "api.graph_build.requested",
            "request_id": "r1",
            "project_id": PID,
            "documents": 2,
        },
        {
            "asctime": "2026-12-14T19:13:31.730Z",
            "levelname": "INFO",
            "event": "graph.llm.retry",
            "request_id": "r1",
            "call_class": "embedding",
            "attempt": 3,
            "reason": "connection",
            "delay_ms": 5184,
        },
        {
            "asctime": "2026-12-14T19:13:37.042Z",
            "levelname": "WARNING",
            "event": "api.graph_build.failed",
            "request_id": "r1",
            "project_id": PID,
            "error_code": "llm_unreachable",
            "error_type": "InfrastructureUnavailableError",
            "error_fields": {"call_class": "embedding", "model": "openai/text-embedding-3-large", "attempts": 4},
        },
        {
            "asctime": "2026-12-14T19:13:38.000Z",
            "levelname": "INFO",
            "event": "api.graph_build.requested",
            "request_id": "r2",
            "project_id": "other",
            "documents": 9,
        },
    )
]


@pytest.mark.asyncio
async def test_graph_screen_explains_a_failed_build_and_lists_activity(tmp_path: Path) -> None:
    failed = report(graph={"status": "failed", "changes": {}, "error_code": "llm_unreachable"}, gaps_open=0)
    app, _ = make(tmp_path, report=failed, api_lines=FAILED_BUILD_LOG)
    copied: list[str] = []
    app.copy_to_clipboard = copied.append  # type: ignore[method-assign]
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("g")
        await settle(pilot)
        screen = app.screen
        assert isinstance(screen, GraphScreen)
        shown = str(screen.query_one("#error", Static).render())
        assert "The LLM gateway did not answer (embedding, openai/text-embedding-3-large, 4 attempts)." in shown
        assert "LLM_GATEWAY_URL" in shown
        assert screen.shown[0].endswith("  Build requested, 2 documents")
        assert screen.shown[1].endswith("  LLM call retried (embedding, attempt 3, connection), next in 5.2s")
        assert len(screen.shown) == 3  # the other project's line is not here
        assert all(line[2] == ":" for line in screen.shown)
        await pilot.press("c")
        assert len(copied) == 1
        assert "llm_unreachable" in copied[0]
        await pilot.press("l")
        await settle(pilot)
        assert isinstance(app.screen, LogScreen)
        await pilot.press("escape")
        await settle(pilot)
        assert isinstance(app.screen, GraphScreen)


@pytest.mark.asyncio
async def test_graph_screen_has_no_error_panel_after_a_good_build(tmp_path: Path) -> None:
    app, _ = make(tmp_path, api_lines=FAILED_BUILD_LOG)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("g")
        await settle(pilot)
        assert not app.screen.query_one("#error").display
