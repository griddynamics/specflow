"""Screen 4: the stack (services and a log tail), and the full log / service detail."""

from __future__ import annotations

from collections.abc import Callable
from typing import ClassVar, Final

from rich.markup import escape
from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical
from textual.timer import Timer
from textual.widgets import Footer, Input, OptionList, RichLog, Static
from textual.widgets.option_list import Option

from graphico_cli import stack
from graphico_cli.tui import theme
from graphico_cli.tui.base import Answer, AppScreen, ConfirmScreen, live
from graphico_cli.tui.services import RECOVERABLE

POLL_SECONDS: Final = 2.0
TAIL: Final = 200


class FilterInput(Input):
    BINDINGS: ClassVar[list[BindingType]] = [Binding("escape", "close", "back", key_display="esc")]

    def action_close(self) -> None:
        self.value = ""
        self.remove_class("-show")
        self.screen.query_one("#services", OptionList).focus()


class Polling(AppScreen):
    """A screen that refreshes every ``POLL_SECONDS`` only while it is the visible one."""

    _timer: Timer | None = None

    def refresh_data(self) -> None:
        raise NotImplementedError

    def on_screen_resume(self) -> None:
        self.refresh_data()
        if self._timer is None:
            self._timer = self.set_interval(POLL_SECONDS, self.refresh_data)

    def on_screen_suspend(self) -> None:
        if self._timer is not None:
            self._timer.stop()
            self._timer = None


class StackScreen(Polling):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("r", "restart", "restart"),
        Binding("x", "stop_all", "stop all"),
        Binding("u", "update", "update (pull, rebuild)"),
        Binding("slash", "filter", "filter log", key_display="/"),
        *AppScreen.BINDINGS,
    ]

    def __init__(self) -> None:
        super().__init__()
        self.states: dict[str, stack.ServiceState] = {}
        self.lines: list[str] = []
        self.shown: tuple[str, ...] = ()
        self.words: dict[str, str] = {}

    def compose(self) -> ComposeResult:
        with Vertical(id="frame", classes="panel"):
            yield OptionList(id="services")
            yield RichLog(id="log", classes="step-log", max_lines=TAIL, wrap=False, markup=False)
            yield FilterInput(placeholder="filter log (esc clears)", id="filter")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#frame").border_title = "stack"
        self.query_one("#services", OptionList).styles.height = len(stack.SERVICES)
        self.paint_services()

    @work(thread=True, exclusive=True, group="stack-poll")
    def _fetch(self) -> None:
        services = self.gapp.services
        try:
            states, lines = services.service_states(), services.log_tail(None)
        except RECOVERABLE:
            return
        self.app.call_from_thread(self.apply, states, lines)

    def refresh_data(self) -> None:
        self._fetch()

    @live
    def apply(self, states: list[stack.ServiceState], lines: list[str]) -> None:
        self.states = {s.name: s for s in states}
        self.lines = lines
        self.paint_services()
        self.paint_log()

    def paint_services(self) -> None:
        options = self.query_one("#services", OptionList)
        index = options.highlighted or 0
        options.clear_options()
        self.words = {}
        for name in stack.SERVICES:
            word = stack.state_word(self.states.get(name))
            self.words[name] = word
            line = Text(f"{name:<10}", style=theme.INK)
            line.append_text(theme.state_text(word))
            options.add_option(Option(line, id=name))
        options.highlighted = index

    def paint_log(self) -> None:
        needle = self.query_one("#filter", Input).value.lower()
        title = f"stack · filter: {escape(needle)}" if needle else "stack"
        self.query_one("#frame").border_title = title
        wanted = tuple(line for line in self.lines if needle in line.lower())
        if wanted == self.shown:
            return
        self.shown = wanted
        log = self.query_one("#log", RichLog)
        log.clear()
        for line in wanted:
            log.write(line)

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "filter":
            self.paint_log()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "filter":
            event.stop()
            self.query_one("#services", OptionList).focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self.gapp.open_log(event.option_id, push=True)

    def action_filter(self) -> None:
        box = self.query_one("#filter", Input)
        box.add_class("-show")
        box.focus()

    def action_restart(self) -> None:
        self.gapp.stack_action("restart")

    def action_stop_all(self) -> None:
        self.app.push_screen(ConfirmScreen("Stop all services?"), self._confirmed("stop"))

    def action_update(self) -> None:
        self.app.push_screen(
            ConfirmScreen("Pull newer images, rebuild api and mcp, and restart?"), self._confirmed("update")
        )

    def _confirmed(self, kind: str) -> Callable[[Answer | None], None]:
        def done(answer: Answer | None) -> None:
            if answer is Answer.YES:
                self.gapp.stack_action(kind)

        return done


class LogScreen(Polling):
    """The full log of one service (with its port, image and uptime) or of all of them."""

    def __init__(self, service: str | None) -> None:
        super().__init__()
        self.service = service
        self.lines: list[str] = []

    def compose(self) -> ComposeResult:
        with Vertical(id="frame", classes="panel"):
            yield Static(id="info")
            yield RichLog(id="log", max_lines=TAIL, wrap=False, markup=False)
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#frame").border_title = f"stack ▸ {self.service}" if self.service else "logs"
        self.query_one("#info").display = self.service is not None

    @work(thread=True, exclusive=True, group="log-poll")
    def _fetch(self) -> None:
        services = self.gapp.services
        try:
            lines = services.log_tail(self.service)
            states = {s.name: s for s in services.service_states()} if self.service else {}
        except RECOVERABLE:
            return
        self.app.call_from_thread(self.apply, lines, states)

    def refresh_data(self) -> None:
        self._fetch()

    @live
    def apply(self, lines: list[str], states: dict[str, stack.ServiceState]) -> None:
        if self.service:
            item = states.get(self.service)
            text = Text()
            for label, value in (
                ("Port", item.ports if item else ""),
                ("Image", item.image if item else ""),
                ("Uptime", item.uptime if item else ""),
            ):
                text.append(f"{label:<8}", style=theme.MUTED)
                text.append(f"{value or '—'}\n")
            self.query_one("#info", Static).update(text)
        if lines != self.lines:
            self.lines = lines
            log = self.query_one("#log", RichLog)
            log.clear()
            for line in lines:
                log.write(line)
