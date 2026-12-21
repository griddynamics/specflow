"""The connect list shared by the wizard's agent step and the Agent screen: one state word per agent, the
highlighted row's full command below. ``enter`` connects, ``c`` or a click copies the command.

``compact`` (the Agent screen) adds a Skills row and shows the command only while the highlighted agent is not
connected; the wizard has no other list, so it always shows the command."""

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
from graphico_cli.tui.base import live
from graphico_cli.tui.services import RECOVERABLE

if TYPE_CHECKING:
    from graphico_cli.tui.app import GraphicoApp

ROWS = (("claude", "Claude Code"), ("codex", "Codex"), ("other", "Other"))
RESTART = "Restart your agent session so it loads the server."


class AgentList(OptionList):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("up", "cursor_up", "select", key_display="↑↓"),
        Binding("down", "cursor_down", show=False),
        Binding("enter", "select", "connect"),
        Binding("enter", "select_quiet", show=False),
        Binding("c", "copy", "copy"),
    ]

    @property
    def connect(self) -> AgentConnect:
        return cast("AgentConnect", self.parent)

    def check_action(self, action: str, _parameters: tuple[object, ...]) -> bool | None:
        # ``enter`` is advertised as "connect" only on an agent row; the hidden twin keeps it working on Skills.
        if action == "select" and self.connect.compact:
            return self.connect.highlighted_key() != "skills"
        return True

    def action_select_quiet(self) -> None:
        self.action_select()

    def action_cursor_down(self) -> None:
        if self.connect.compact and self.highlighted == self.option_count - 1:
            self.post_message(AgentConnect.Edge())
        else:
            super().action_cursor_down()

    def action_copy(self) -> None:
        self.connect.action_copy()


class AgentConnect(Vertical):
    class Connected(Message):
        """An agent was connected (``key``: claude or codex)."""

        def __init__(self, key: str) -> None:
            super().__init__()
            self.key = key

    class Edge(Message):
        """``down`` on the last row: the screen moves on to its next list."""

    class SkillsRequested(Message):
        """``enter`` on the Skills row."""

    DEFAULT_CSS = "AgentConnect { height: auto; } AgentConnect #agents { height: 3; }"

    def __init__(self, *, compact: bool = False) -> None:
        super().__init__()
        self.compact = compact
        self.rows = (*ROWS, ("skills", "Skills")) if compact else ROWS
        self.words: dict[str, str] = {}
        self.commands: dict[str, str] = {}

    @property
    def gapp(self) -> GraphicoApp:
        return cast("GraphicoApp", self.app)

    def compose(self) -> ComposeResult:
        yield AgentList(id="agents")
        yield Static(id="snippet", classes="status-line")

    def on_mount(self) -> None:
        if self.compact:
            self.query_one("#agents").styles.height = len(self.rows)
        self.paint()
        self.show_command()

    def activate(self, *, focus: bool = True) -> None:
        if focus:
            self.focus_list()
        self._detect()

    def focus_list(self) -> None:
        self.query_one(AgentList).focus()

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

    @live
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
        for key, name in self.rows:
            line = Text(f"{name:<14}")
            word = self.words.get(key, "—")
            line.append_text(Text(word, style=theme.MUTED) if key == "other" else theme.state_text(word))
            options.add_option(Option(line, id=key))
        options.highlighted = highlighted

    def set_word(self, key: str, word: str) -> None:
        self.words[key] = word
        self.paint()

    def highlighted_key(self) -> str:
        index = self.query_one(AgentList).highlighted or 0
        return self.rows[index][0] if index < len(self.rows) else "other"

    def show_command(self) -> None:
        key = self.highlighted_key()
        text = self.commands.get(key, "")
        snippet = self.query_one("#snippet", Static)
        snippet.update(Text(text, style=theme.MUTED))
        snippet.display = not self.compact or (bool(text) and self.words.get(key) != "CONNECTED")

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        event.stop()
        self.show_command()
        self.screen.refresh_bindings()

    def on_click(self, event: events.Click) -> None:
        if event.widget is not None and event.widget.id == "snippet":
            self.action_copy()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        key = event.option_id or ""
        if key == "skills":
            self.post_message(self.SkillsRequested())
        elif key == "other":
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

    @live
    def connected(self, key: str, message: str, *, ok: bool) -> None:
        self.notify(message, severity="information" if ok else "error", timeout=4)
        if ok:
            self.words[key] = "CONNECTED"
            self.paint()
            self.show_command()
            self.gapp.agent_connected()
            self.post_message(self.Connected(key))

    def action_copy(self) -> None:
        text = self.commands.get(self.highlighted_key(), "")
        if text:
            self.app.copy_to_clipboard(text)
            self.notify("copied", timeout=2)
