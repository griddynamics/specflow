"""Screen 8: integrations. Other tools reached through the user's agent and its MCPs; one word per row."""

from __future__ import annotations

from typing import Any, ClassVar, Final

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical
from textual.widgets import Footer, OptionList, Static
from textual.widgets.option_list import Option

from graphico_cli import integrations
from graphico_cli.tui import theme
from graphico_cli.tui.base import AppScreen, live
from graphico_cli.tui.services import RECOVERABLE

CHECKING: Final = "—"
IMPORT: Final = "Import"
EXPORT: Final = "Export plan"


def groups() -> list[tuple[str, list[integrations.Tool]]]:
    return [
        (IMPORT, [t for t in integrations.TOOLS if t.kinds[0] == "import"]),
        (EXPORT, [t for t in integrations.TOOLS if t.kinds[0] == "export"]),
    ]


class IntegrationsScreen(AppScreen):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("r", "recheck", "recheck"),
        Binding("s", "skills", "reinstall skills"),
        *AppScreen.BINDINGS,
    ]

    def __init__(self) -> None:
        super().__init__()
        self.words: dict[str, str] = {}
        self.skills = "—"

    def compose(self) -> ComposeResult:
        with Vertical(id="frame", classes="panel"):
            yield OptionList(id="tools")
            yield Static(id="skills-line", classes="status-line")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#frame").border_title = "integrations"
        self.query_one("#tools", OptionList).focus()
        self.paint()
        self.action_recheck()

    def on_screen_resume(self) -> None:
        self.paint()

    def paint(self) -> None:
        options = self.query_one("#tools", OptionList)
        index = options.highlighted
        options.clear_options()
        for title, tools in groups():
            options.add_option(Option(Text(title, style=theme.MUTED), disabled=True))
            for tool in tools:
                line = Text(f"  {tool.name:<14}")
                line.append_text(theme.state_text(self.words.get(tool.key, CHECKING)))
                options.add_option(Option(line, id=tool.key))
        options.highlighted = index if index is not None else 1
        self.query_one("#skills-line", Static).update(
            Text.assemble(("Skills  ", theme.MUTED), theme.state_text(self.skills))
        )

    @live
    def action_recheck(self) -> None:
        self._detect()

    @work(thread=True, exclusive=True, group="integrations-detect")
    def _detect(self) -> None:
        services = self.gapp.services
        try:
            found = services.integrations()
            skills = "INSTALLED" if services.skills_installed() else "MISSING"
        except RECOVERABLE:
            return
        self.app.call_from_thread(self.apply, found, skills)

    @live
    def apply(self, found: dict[str, str], skills: str) -> None:
        self.words.update(found)
        self.skills = skills
        self.paint()

    def action_skills(self) -> None:
        self._install()

    @work(thread=True, exclusive=True, group="integrations-skills")
    def _install(self) -> None:
        try:
            count = self.gapp.services.install_skills()
        except RECOVERABLE as error:
            self.app.call_from_thread(self.notify, str(error), severity="error")
            return
        self.app.call_from_thread(self.skills_done, count)

    @live
    def skills_done(self, count: int) -> None:
        self.skills = "INSTALLED"
        self.notify(f"installed {count} skill files", timeout=3)
        self.paint()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        tool = next((t for t in integrations.TOOLS if t.key == event.option_id), None)
        if tool is not None:
            self.app.push_screen(IntegrationDetail(tool, self.words))


class IntegrationDetail(AppScreen):
    """READY: the prompt to give the agent. Otherwise: the line that adds the MCP."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("enter", "run", "run it"),
        Binding("c", "copy_command", "copy"),
        Binding("c", "copy_prompt", "copy prompt"),
        Binding("r", "recheck", "recheck"),
        *AppScreen.BINDINGS,
    ]

    def __init__(self, tool: integrations.Tool, words: dict[str, str]) -> None:
        super().__init__()
        self.tool = tool
        self.words = words

    @property
    def word(self) -> str:
        return self.words.get(self.tool.key, integrations.UNKNOWN)

    @property
    def ready(self) -> bool:
        return self.word == integrations.READY

    @property
    def added(self) -> bool:
        """The MCP is in the agent's config but not usable yet (sign-in needed, or it fails to connect)."""

        return self.word in (integrations.SIGN_IN, integrations.ERROR)

    def compose(self) -> ComposeResult:
        with Vertical(id="frame", classes="panel"):
            yield Static(id="detail", classes="pad")
        yield Footer()

    def on_mount(self) -> None:
        self.paint()

    def check_action(self, action: str, _parameters: tuple[object, ...]) -> bool | None:
        if action == "copy_prompt":
            return self.ready
        if action in ("run", "copy_command"):
            return not self.ready and not self.added
        if action == "recheck":
            return not self.ready
        return True

    def paint(self) -> None:
        tool = self.tool
        self.query_one("#frame").border_title = f"integrations ▸ {tool.name}"
        text = Text()
        if self.ready:
            text.append("Ask your agent:\n", style=theme.MUTED)
            text.append(f'"{integrations.prompt_for(tool)}"\n\n')
            if tool.kinds[0] == "import":
                text.append(f"Files land in materials/{tool.key}/ and are added to the project.\n", style=theme.MUTED)
            else:
                text.append("One issue per task; running it again updates, never duplicates.\n", style=theme.MUTED)
        elif self.word == integrations.SIGN_IN:
            text.append("The MCP is added, but your agent is not signed in to it yet.\n\n", style=theme.MUTED)
            text.append(f"Open Claude Code, run /mcp and sign in to {tool.name}. Then press r to check again.\n")
        elif self.word == integrations.ERROR:
            text.append("The MCP is added, but your agent could not connect to it.\n\n", style=theme.MUTED)
            text.append("Run `claude mcp list` to see why, fix it, then press r to check again.\n")
        else:
            text.append("Add the MCP, then restart your agent session:\n", style=theme.MUTED)
            text.append(f"{tool.add_line}\n\n")
            text.append("Docs  ", style=theme.MUTED)
            text.append(f"{tool.docs_url}\n")
            if tool.note:
                text.append(f"\n{tool.note}\n", style=theme.MUTED)
        self.query_one("#detail", Static).update(text)
        self.refresh_bindings()

    def action_copy_prompt(self) -> None:
        self.copy(integrations.prompt_for(self.tool), "prompt copied")

    def action_copy_command(self) -> None:
        self.copy(self.tool.add_line or self.tool.docs_url, "command copied")

    def action_run(self) -> None:
        if not integrations.runnable(self.tool):
            self.notify("fill in the <placeholders> first: copy the command and edit it", severity="warning", timeout=5)
            return
        self._run()

    @work(thread=True, exclusive=True, group="integration-run")
    def _run(self) -> None:
        try:
            ok, message = self.gapp.services.run_add_line(self.tool)
        except RECOVERABLE as error:
            ok, message = False, str(error)
        self.app.call_from_thread(
            self.notify, message or ("added" if ok else "failed"), severity="information" if ok else "error"
        )
        if ok:
            self.app.call_from_thread(self.action_recheck)

    @live
    def action_recheck(self) -> None:
        self._detect()

    @work(thread=True, exclusive=True, group="integration-detect")
    def _detect(self) -> None:
        try:
            found: dict[str, Any] = self.gapp.services.integrations()
        except RECOVERABLE:
            return
        self.app.call_from_thread(self.rechecked, found)

    @live
    def rechecked(self, found: dict[str, str]) -> None:
        self.words.update(found)
        self.paint()
