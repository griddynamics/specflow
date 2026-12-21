"""Screen 9: agent. Connect it, install the skills, and what to say at each step of the pipeline."""

from __future__ import annotations

from typing import Any, ClassVar, Final

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical
from textual.widgets import Footer, OptionList, Static
from textual.widgets.option_list import Option

from graphico_cli.tui import theme
from graphico_cli.tui.agent_connect import RESTART, AgentConnect
from graphico_cli.tui.base import AppScreen, live
from graphico_cli.tui.home import how_it_works
from graphico_cli.tui.services import RECOVERABLE

# Step name, the sentence to say, the local key doing the same (None: only the agent can).
STEPS: Final = (
    ("Add your materials", "Add materials/ to Graphico", "f"),
    ("Build the knowledge graph", "Build the Graphico graph", "b"),
    ("Answer the gaps with your agent", "Answer the open Graphico gaps", None),
    ("Generate the plan and export it", "Generate the Graphico plan, then export it to Jira", "p"),
)
NAME_WIDTH: Final = 44


class StepList(OptionList):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("up", "cursor_up", "select", key_display="↑↓"),
        Binding("down", "cursor_down", show=False),
        Binding("c", "copy", "copy"),
    ]

    def action_cursor_up(self) -> None:
        if self.highlighted == 0:
            self.screen.query_one(AgentConnect).focus_list()
        else:
            super().action_cursor_up()

    def action_copy(self) -> None:
        self.screen.copy_step()  # type: ignore[attr-defined]


class AgentScreen(AppScreen):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("s", "skills", show=False),
        Binding("f", "sources", show=False),
        Binding("b", "job('build')", show=False),
        Binding("p", "job('plan')", show=False),
        *AppScreen.BINDINGS,
    ]

    def __init__(self, step: int | None = None) -> None:
        super().__init__()
        self.step = step
        self.report: dict[str, Any] | None = None

    def compose(self) -> ComposeResult:
        with Vertical(id="frame", classes="panel"):
            yield AgentConnect(compact=True)
            yield Static(id="restart")
            yield Static(Text("How Graphico works", style=theme.MUTED), id="how")
            yield StepList(id="steps")
            yield Static(id="detail", classes="status-line")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#frame").border_title = "agent"
        self.query_one("#restart").display = False
        self.query_one("#steps").styles.height = len(STEPS)
        self.paint()
        steps = self.query_one(StepList)
        steps.highlighted = self.step or 0
        connect = self.query_one(AgentConnect)
        connect.activate(focus=self.step is None)
        if self.step is not None:
            steps.focus()
        self.show_detail()
        self._detect()
        self._fetch()

    def paint(self) -> None:
        steps = self.query_one(StepList)
        highlighted = steps.highlighted
        steps.clear_options()
        for number, (state, (name, _, _)) in enumerate(zip(how_it_works(self.report), STEPS, strict=True), 1):
            line = Text(" ")
            line.append(
                "✔" if state == "done" else "▸" if state == "next" else " ",
                style=theme.OK if state == "done" else theme.WORKING,
            )
            line.append(f" {number}  {name:<{NAME_WIDTH}}")
            if state == "next":
                line.append_text(theme.state_text("NEXT"))
            steps.add_option(Option(line))
        steps.highlighted = highlighted

    def show_detail(self) -> None:
        index = self.query_one(StepList).highlighted or 0
        _, prompt, key = STEPS[index]
        line = Text.assemble(("Say to your agent  ", theme.MUTED), f'"{prompt}"')
        if key:
            line.append("    or  ", style=theme.MUTED)
            line.append(key)
        self.query_one("#detail", Static).update(line)

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_list.id == "steps":
            event.stop()
            self.show_detail()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()  # a step row has nothing to run: the agent does it

    def on_agent_connect_edge(self, event: AgentConnect.Edge) -> None:
        event.stop()
        steps = self.query_one(StepList)
        steps.highlighted = 0
        steps.focus()

    @work(thread=True, exclusive=True, group="agent-status")
    def _fetch(self) -> None:
        try:
            report: dict[str, Any] | None = self.gapp.services.status()
        except RECOVERABLE:
            return
        self.app.call_from_thread(self.apply_report, report)

    @live
    def apply_report(self, report: dict[str, Any] | None) -> None:
        self.report = report
        states = how_it_works(report)
        if self.step is None and "next" in states:
            self.query_one(StepList).highlighted = states.index("next")
        self.paint()
        self.show_detail()

    @work(thread=True, exclusive=True, group="agent-skills-detect")
    def _detect(self) -> None:
        try:
            skills = "INSTALLED" if self.gapp.services.skills_installed() else "MISSING"
        except RECOVERABLE:
            return
        self.app.call_from_thread(self.skills_word, skills)

    def on_agent_connect_connected(self, event: AgentConnect.Connected) -> None:
        event.stop()
        restart = self.query_one("#restart", Static)
        restart.update(Text(RESTART, style=theme.WORKING))
        restart.display = True

    def on_agent_connect_skills_requested(self, event: AgentConnect.SkillsRequested) -> None:
        event.stop()
        self.action_skills()

    def action_skills(self) -> None:
        self._install()

    @work(thread=True, exclusive=True, group="agent-skills")
    def _install(self) -> None:
        try:
            count = self.gapp.services.install_skills()
        except RECOVERABLE as error:
            self.app.call_from_thread(self.notify, str(error), severity="error")
            return
        self.app.call_from_thread(self.skills_done, count)

    @live
    def skills_word(self, word: str) -> None:
        self.query_one(AgentConnect).set_word("skills", word)

    @live
    def skills_done(self, count: int) -> None:
        self.notify(f"installed {count} skill files", timeout=3)
        self.query_one(AgentConnect).set_word("skills", "INSTALLED")

    def action_sources(self) -> None:
        self.gapp.open_screen("sources")

    def action_job(self, kind: str) -> None:
        self.gapp.run_job(kind)

    def copy_step(self) -> None:
        index = self.query_one(StepList).highlighted or 0
        self.copy(STEPS[index][1], "prompt copied")
