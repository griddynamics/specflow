"""Screen 9: agent. Connect it, check the skills, and the sentences to say once it is connected."""

from __future__ import annotations

from typing import ClassVar, Final

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical
from textual.widgets import Footer, OptionList, Static
from textual.widgets.option_list import Option

from graphico_cli.tui import theme
from graphico_cli.tui.agent_connect import RESTART, AgentConnect
from graphico_cli.tui.base import AppScreen
from graphico_cli.tui.services import RECOVERABLE

# What to say and what happens: each sentence matches a skill description or an MCP prompt, so the agent picks it up.
PROMPTS: Final = (
    ("Add materials/ to Graphico", "runs graphico add"),
    ("Import the Notion page <link> into Graphico", "graphico-import skill; files land in materials/notion/"),
    ("Build the Graphico graph", "runs graphico build --wait"),
    ("Answer the open Graphico gaps", "MCP answer_gaps; it asks you for every answer"),
    ("Generate the Graphico plan", "runs graphico plan --wait"),
    ("What should I build first?", "MCP list_tasks and get_task_brief"),
    ("Export the Graphico plan to Jira project <KEY>", "graphico-export-plan skill"),
)


class PromptList(OptionList):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("enter", "select", "copy", show=False),
        Binding("c", "copy", "copy"),
    ]

    def action_copy(self) -> None:
        if self.highlighted is not None:
            self.action_select()


class AgentScreen(AppScreen):
    BINDINGS: ClassVar[list[BindingType]] = [Binding("s", "skills", "skills"), *AppScreen.BINDINGS]

    def __init__(self, prompt: str | None = None) -> None:
        super().__init__()
        self.skills = "—"
        self.prompt = prompt

    def compose(self) -> ComposeResult:
        with Vertical(id="frame", classes="panel"):
            yield AgentConnect()
            yield Static(id="restart")
            yield Static(id="skills-line", classes="status-line")
            yield Static(Text("Say to your agent", style=theme.MUTED), classes="status-line")
            yield PromptList(id="prompts")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#frame").border_title = "agent"
        options = self.query_one(PromptList)
        for number, (prompt, note) in enumerate(PROMPTS):
            line = Text(prompt)
            line.append("\n" + note, style=theme.MUTED)
            options.add_option(Option(line, id=str(number)))
        options.highlighted = next((n for n, (text, _) in enumerate(PROMPTS) if text == self.prompt), 0)
        self.query_one(AgentConnect).activate()
        self.paint()
        self._detect()

    def paint(self) -> None:
        self.query_one("#skills-line", Static).update(
            Text.assemble(("Skills  ", theme.MUTED), theme.state_text(self.skills))
        )

    @work(thread=True, exclusive=True, group="agent-skills-detect")
    def _detect(self) -> None:
        try:
            skills = "INSTALLED" if self.gapp.services.skills_installed() else "MISSING"
        except RECOVERABLE:
            return
        self.app.call_from_thread(self.set_skills, skills)

    def set_skills(self, skills: str) -> None:
        self.skills = skills
        self.paint()

    def on_agent_connect_connected(self, event: AgentConnect.Connected) -> None:
        event.stop()
        self.query_one("#restart", Static).update(Text(RESTART, style=theme.WORKING))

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

    def skills_done(self, count: int) -> None:
        self.notify(f"installed {count} skill files", timeout=3)
        self.set_skills("INSTALLED")

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_list.id != "prompts":
            return
        event.stop()
        self.copy(PROMPTS[int(event.option_id or 0)][0], "prompt copied")
