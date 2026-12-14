"""The connect list shared by the wizard's agent step and the Agent screen: one state word per agent, the
highlighted row's full command below. ``enter`` connects, ``c`` or a click copies the command."""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar, cast

from rich.text import Text
from textual import events, work
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical
from textual.message import Message
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

from graphico_cli.tui import theme
from graphico_cli.tui.services import RECOVERABLE

if TYPE_CHECKING:
    from graphico_cli.tui.app import GraphicoApp

ROWS = (("claude", "Claude Code"), ("codex", "Codex"), ("other", "Other"))
RESTART = "Restart your agent session so it loads the server."


class AgentList(OptionList):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("enter", "select", "connect"),
        Binding("c", "copy", "copy"),
    ]

    def action_copy(self) -> None:
        cast("AgentConnect", self.parent).action_copy()


class AgentConnect(Vertical):
    class Connected(Message):
        """An agent was connected (``key``: claude or codex)."""

        def __init__(self, key: str) -> None:
            super().__init__()
            self.key = key

    DEFAULT_CSS = "AgentConnect { height: auto; } AgentConnect #agents { height: 3; }"

    def __init__(self) -> None:
        super().__init__()
        self.words: dict[str, str] = {}
        self.commands: dict[str, str] = {}

    @property
    def gapp(self) -> GraphicoApp:
        return cast("GraphicoApp", self.app)

    def compose(self) -> ComposeResult:
        yield AgentList(id="agents")
        yield Static(id="snippet", classes="status-line")

    def on_mount(self) -> None:
        self.paint()

    def activate(self) -> None:
        self.query_one(AgentList).focus()
        self._detect()

    @work(thread=True, exclusive=True, group="agent-detect")
    def _detect(self) -> None:
        services = self.gapp.services
        try:
            found = services.clients()
            commands = services.agent_commands()
            connected = services.connected_clients()
        except RECOVERABLE:
            return
        self.app.call_from_thread(self.fill, found, commands, connected)

    def fill(self, found: dict[str, bool], commands: dict[str, str], connected: frozenset[str] = frozenset()) -> None:
        self.commands = commands
        for key, _ in ROWS[:2]:
            self.words[key] = "CONNECTED" if key in connected else "FOUND" if found.get(key) else "MISSING"
        self.words["other"] = "snippet"
        self.paint()
        self.show_command()

    def paint(self) -> None:
        options = self.query_one(AgentList)
        highlighted = options.highlighted or 0
        options.clear_options()
        for key, name in ROWS:
            line = Text(f"{name:<14}")
            word = self.words.get(key, "—")
            line.append_text(Text(word, style=theme.MUTED) if key == "other" else theme.state_text(word))
            options.add_option(Option(line, id=key))
        options.highlighted = highlighted

    def highlighted_key(self) -> str:
        index = self.query_one(AgentList).highlighted or 0
        return ROWS[index][0] if index < len(ROWS) else "other"

    def show_command(self) -> None:
        text = self.commands.get(self.highlighted_key(), "")
        self.query_one("#snippet", Static).update(Text(text, style=theme.MUTED))

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        event.stop()
        self.show_command()

    def on_click(self, event: events.Click) -> None:
        if event.widget is not None and event.widget.id == "snippet":
            self.action_copy()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        key = event.option_id or ""
        if key == "other":
            self.action_copy()
        elif self.words.get(key) not in ("FOUND", "CONNECTED"):
            self.notify(f"{key} is not on PATH: copy the command (c) and run it where it is", severity="warning")
        else:
            self._connect(key)

    @work(thread=True, exclusive=True, group="agent-connect")
    def _connect(self, key: str) -> None:
        try:
            ok, message = self.gapp.services.connect_agent(key)
        except RECOVERABLE as error:
            ok, message = False, str(error)
        self.app.call_from_thread(self.connected, key, message, ok=ok)

    def connected(self, key: str, message: str, *, ok: bool) -> None:
        self.notify(message, severity="information" if ok else "error", timeout=4)
        if ok:
            self.words[key] = "CONNECTED"
            self.paint()
            self.post_message(self.Connected(key))

    def action_copy(self) -> None:
        text = self.commands.get(self.highlighted_key(), "")
        if text:
            self.app.copy_to_clipboard(text)
            self.notify("copied", timeout=2)
