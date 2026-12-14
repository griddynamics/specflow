"""Screen 3: the setup wizard (check, keys, start, agent, project) and the step widgets other screens reuse."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any, ClassVar, Final, cast

from rich.text import Text
from textual import events, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.timer import Timer
from textual.widgets import ContentSwitcher, Footer, Input, Label, OptionList, RichLog, Static
from textual.widgets.option_list import Option

from graphico_cli import doctor, stack
from graphico_cli.tui import theme
from graphico_cli.tui.base import AppScreen
from graphico_cli.tui.services import KEY_FIELDS, RECOVERABLE

if TYPE_CHECKING:
    from graphico_cli.tui.app import GraphicoApp

STEPS: Final = ("check", "keys", "start", "agent", "project")
KEY_LABELS: Final = {
    "LLM_GATEWAY_URL": "LLM gateway URL",
    "LLM_GATEWAY_API_KEY": "API key",
    "GRAPH_LLM_MODEL": "Model",
    "GRAPH_SMALL_MODEL": "Small model",
    "GRAPH_EMBEDDING_MODEL": "Embedding model",
}
KEY_HINTS: Final = {
    "LLM_GATEWAY_URL": "https://openrouter.ai/api",
    "GRAPH_LLM_MODEL": "anthropic/claude-sonnet-4.5",
    "GRAPH_SMALL_MODEL": "anthropic/claude-haiku-4.5",
    "GRAPH_EMBEDDING_MODEL": "openai/text-embedding-3-small",
}
SECRET_KEYS: Final = frozenset({"LLM_GATEWAY_API_KEY"})
POLL_SECONDS: Final = 2.0
LOG_LINES: Final = 200
OPTIONAL_TOOLS: Final = frozenset({"claude", "codex"})


class Step(Vertical):
    """One wizard step; ``activate`` runs each time it is shown (a step re-checks when you come back)."""

    can_focus = True
    BINDINGS: ClassVar = [Binding("enter", "next", "next")]

    class Done(Message):
        """The step is finished: the host moves on."""

    DEFAULT_CLASSES = "step"

    @property
    def gapp(self) -> GraphicoApp:
        return cast("GraphicoApp", self.app)

    def activate(self) -> None:
        self.focus()

    def deactivate(self) -> None:
        return None

    def can_advance(self) -> bool:
        return True

    def action_next(self) -> None:
        if self.can_advance():
            self.post_message(self.Done())


def _mark(check: doctor.Check) -> tuple[str, str]:
    if check.status == doctor.OK:
        return "✔", theme.OK
    if check.status == doctor.FAIL:
        return "✘", theme.FAILED
    return "○", theme.WORKING


class CheckStep(Step):
    """Doctor lines. The wizard runs the environment checks; the doctor screen runs all of them."""

    BINDINGS: ClassVar = [Binding("r", "recheck", "recheck"), Binding("enter", "next", "next")]

    def __init__(self, *, full: bool = False) -> None:
        super().__init__()
        self.full = full
        self.checks: list[doctor.Check] | None = None

    def compose(self) -> ComposeResult:
        yield Static(id="lines")

    def activate(self) -> None:
        super().activate()
        if self.checks is None:
            self.action_recheck()

    def action_recheck(self) -> None:
        self.checks = None
        self.query_one("#lines", Static).update(theme.state_text("CHECKING"))
        self._run()

    @work(thread=True, exclusive=True, group="checks")
    def _run(self) -> None:
        services = self.gapp.services
        found = services.all_checks() if self.full else services.environment_checks()
        self.app.call_from_thread(self.show, found)

    def show(self, found: list[doctor.Check]) -> None:
        self.checks = found
        text = Text()
        for check in found:
            mark, style = _mark(check)
            text.append(f"{mark} ", style=style)
            text.append(f"{check.name}  ", style=theme.INK if check.status != doctor.WARN else theme.MUTED)
            text.append(check.detail, style=theme.MUTED)
            if check.fix and check.status != doctor.OK:
                text.append(f"   → {check.fix}", style=theme.WORKING if check.status == doctor.WARN else theme.FAILED)
            text.append("\n")
        self.query_one("#lines", Static).update(text)

    def can_advance(self) -> bool:
        if self.checks is None:
            return False
        if any(c.status == doctor.FAIL for c in self.checks):
            self.notify("fix the failed checks, then r", severity="warning", timeout=3)
            return False
        return True


class KeysStep(Step):
    """The LLM gateway settings the graph build needs. Generated secrets are made silently."""

    BINDINGS: ClassVar = [
        Binding("ctrl+t", "test", "test"),
        Binding("enter", "next", "next"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.stored: dict[str, str] = {}
        self.busy = False

    def compose(self) -> ComposeResult:
        for key in KEY_FIELDS:
            with Horizontal(classes="field"):
                yield Label(KEY_LABELS[key], classes="field-label")
                yield Input(
                    password=key in SECRET_KEYS,
                    placeholder=KEY_HINTS.get(key, ""),
                    id=f"k-{key}",
                )
        yield Static(id="keys-status", classes="status-line")

    def activate(self) -> None:
        self._load()

    @work(thread=True, exclusive=True, group="keys-load")
    def _load(self) -> None:
        try:
            values = self.gapp.services.read_env()
        except RECOVERABLE:
            values = {}
        self.app.call_from_thread(self.fill, values)

    def fill(self, values: dict[str, str]) -> None:
        self.stored = values
        for key in KEY_FIELDS:
            box = self.query_one(f"#k-{key}", Input)
            if key in SECRET_KEYS:
                box.placeholder = "•••••••• (blank keeps)" if values.get(key) else ""
            elif values.get(key) and not box.value:
                box.value = values[key]
        self.query_one(f"#k-{KEY_FIELDS[0]}", Input).focus()

    def typed(self) -> dict[str, str]:
        found = {key: self.query_one(f"#k-{key}", Input).value.strip() for key in KEY_FIELDS}
        return {key: value for key, value in found.items() if value and value != self.stored.get(key)}

    def missing(self) -> list[str]:
        return [k for k in KEY_FIELDS if not (self.typed().get(k) or self.stored.get(k, "")).strip()]

    def status(self, text: Text | str) -> None:
        self.query_one("#keys-status", Static).update(text)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        fields = [f"k-{key}" for key in KEY_FIELDS]
        index = fields.index(event.input.id or "")
        if index + 1 < len(fields):
            self.query_one(f"#{fields[index + 1]}", Input).focus()
        else:
            self.action_next()

    def action_next(self) -> None:
        if self.busy:
            return
        absent = [KEY_LABELS[k] for k in self.missing()]
        if absent:
            self.status(Text("✘ missing: " + ", ".join(absent), style=theme.FAILED))
            return
        self._save(test=False)

    def action_test(self) -> None:
        if not self.busy:
            self._save(test=True)

    @work(thread=True, exclusive=True, group="keys-save")
    def _save(self, *, test: bool) -> None:
        self.busy = True
        self.app.call_from_thread(self.status, Text("saving…", style=theme.MUTED))
        services = self.gapp.services
        try:
            still = services.save_keys(self.typed())
            check = services.gateway_check() if test else None
        except RECOVERABLE as error:
            self.app.call_from_thread(self.finish, Text(f"✘ {error}", style=theme.FAILED), advance=False)
            return
        if still:
            self.app.call_from_thread(
                self.finish, Text("✘ missing: " + ", ".join(still), style=theme.FAILED), advance=False
            )
        elif check is not None:
            ok = check.status == doctor.OK
            line = Text(f"{'✔' if ok else '✘'} gateway {check.detail}", style=theme.OK if ok else theme.FAILED)
            self.app.call_from_thread(self.finish, line, advance=False)
        else:
            self.app.call_from_thread(self.finish, Text("✔ saved", style=theme.OK), advance=True)

    def finish(self, line: Text, *, advance: bool) -> None:
        self.busy = False
        self.status(line)
        self._load()
        if advance:
            self.post_message(self.Done())


class StartStep(Step):
    """Start the stack: a state word per service, then the tail of the output."""

    BINDINGS: ClassVar = [
        Binding("l", "full_log", "full log"),
        Binding("r", "retry", "retry"),
        Binding("enter", "next", "next"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.states: dict[str, stack.ServiceState] = {}
        self.activity: dict[str, str] = {}
        self.code: int | None = None
        self.running = False
        self.words: dict[str, str] = {}
        self._timer: Timer | None = None

    def compose(self) -> ComposeResult:
        yield Static(id="svc-rows")
        yield RichLog(id="start-log", classes="step-log", max_lines=LOG_LINES, wrap=False, markup=False)

    def activate(self) -> None:
        super().activate()
        self.paint()
        if self._timer is None:
            self._timer = self.set_interval(POLL_SECONDS, self._poll)
        if not self.running and self.code != 0:
            self.action_retry()

    def deactivate(self) -> None:
        if self._timer is not None:
            self._timer.stop()
            self._timer = None

    def action_retry(self) -> None:
        if not self.running:
            self.code = None
            self.running = True
            self._start()

    @work(thread=True, exclusive=True, group="start")
    def _start(self) -> None:
        services = self.gapp.services
        try:
            current = services.service_states()
            if len(current) == len(stack.SERVICES) and all(stack.state_word(s) == "RUNNING" for s in current):
                code = 0
            else:
                code = services.start_stack(lambda line: self.app.call_from_thread(self.on_line, line))
        except RECOVERABLE as error:
            self.app.call_from_thread(self.on_line, f"error: {error}")
            code = 1
        try:
            found = services.service_states()
        except RECOVERABLE:
            found = []
        self.app.call_from_thread(self.finish, code, found)

    def on_line(self, line: str) -> None:
        self.query_one("#start-log", RichLog).write(line)
        lowered = line.lower()
        for name in stack.SERVICES:
            if name in lowered:
                for key, word in (("pull", "PULLING"), ("build", "BUILDING")):
                    if key in lowered:
                        self.activity[name] = word
        self.paint()

    def finish(self, code: int, found: list[stack.ServiceState]) -> None:
        self.running = False
        self.code = code
        self.activity.clear()
        self.apply_states(found)

    @work(thread=True, exclusive=True, group="start-poll")
    def _poll(self) -> None:
        try:
            found = self.gapp.services.service_states()
        except RECOVERABLE:
            return
        self.app.call_from_thread(self.apply_states, found)

    def apply_states(self, found: list[stack.ServiceState]) -> None:
        self.states = {item.name: item for item in found}
        self.paint()

    def word(self, name: str) -> str:
        item = self.states.get(name)
        word = stack.state_word(item)
        if word == "RUNNING":
            return word
        if self.running:
            return self.activity.get(name) or ("STARTING" if item and item.state != "exited" else "WAITING")
        return "FAILED" if self.code else word

    def paint(self) -> None:
        text = Text()
        self.words = {name: self.word(name) for name in stack.SERVICES}
        for name in stack.SERVICES:
            text.append(f"{name:<10}", style=theme.INK)
            text.append_text(theme.state_text(self.words[name]))
            text.append("\n")
        self.query_one("#svc-rows", Static).update(text)

    def can_advance(self) -> bool:
        ready = self.code == 0 and all(w == "RUNNING" for w in self.words.values())
        if not ready:
            self.notify("the stack is not up yet", timeout=2)
        return ready

    def action_full_log(self) -> None:
        self.gapp.open_log(None)


class AgentStep(Step):
    """Detected agents are listed; ``enter`` connects one. Below, the highlighted row's command in full:
    ``c`` or a click copies it."""

    BINDINGS: ClassVar = [Binding("c", "copy", "copy"), Binding("s", "skip", "skip")]
    ROWS: ClassVar = (("claude", "Claude Code"), ("codex", "Codex"), ("other", "Other"))

    def __init__(self) -> None:
        super().__init__()
        self.words: dict[str, str] = {}
        self.commands: dict[str, str] = {}

    def compose(self) -> ComposeResult:
        yield OptionList(id="agents")
        yield Static(id="snippet", classes="status-line")

    def activate(self) -> None:
        self.query_one(OptionList).focus()
        self._detect()

    @work(thread=True, exclusive=True, group="agent-detect")
    def _detect(self) -> None:
        services = self.gapp.services
        found = services.clients()
        commands = services.agent_commands()
        self.app.call_from_thread(self.fill, found, commands)

    def fill(self, found: dict[str, bool], commands: dict[str, str]) -> None:
        self.commands = commands
        for key, _ in self.ROWS:
            if key != "other" and self.words.get(key) != "CONNECTED":
                self.words[key] = "FOUND" if found.get(key) else "MISSING"
        self.words["other"] = "snippet"
        self.paint()
        self.show_command()

    def paint(self) -> None:
        options = self.query_one(OptionList)
        highlighted = options.highlighted or 0
        options.clear_options()
        for key, name in self.ROWS:
            line = Text(f"{name:<14}")
            word = self.words.get(key, "—")
            line.append_text(Text(word, style=theme.MUTED) if key == "other" else theme.state_text(word))
            options.add_option(Option(line, id=key))
        options.highlighted = highlighted

    def highlighted_key(self) -> str:
        options = self.query_one(OptionList)
        index = options.highlighted or 0
        return self.ROWS[index][0] if index < len(self.ROWS) else "other"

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
        elif self.words.get(key) != "FOUND" and self.words.get(key) != "CONNECTED":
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
            self.post_message(self.Done())

    def action_copy(self) -> None:
        text = self.commands.get(self.highlighted_key(), "")
        if text:
            self.app.copy_to_clipboard(text)
            self.notify("copied", timeout=2)

    def action_skip(self) -> None:
        self.post_message(self.Done())


class ProjectStep(Step):
    """Bind the current folder to a project (writes ``.specflow/config.json``)."""

    BINDINGS: ClassVar = [Binding("enter", "next", "done", show=False)]

    def __init__(self) -> None:
        super().__init__()
        self.projects: list[dict[str, Any]] = []

    def compose(self) -> ComposeResult:
        yield Static(id="folder-line")
        with Horizontal(classes="field"):
            yield Label("New project", classes="field-label")
            yield Input(id="new-project")
        yield OptionList(id="existing")
        yield Static(id="project-status", classes="status-line")

    def activate(self) -> None:
        folder = self.gapp.services.folder
        self.query_one("#folder-line", Static).update(Text.assemble(("Folder   ", theme.MUTED), str(folder)))
        box = self.query_one("#new-project", Input)
        box.value = box.value or folder.name
        box.focus()
        self._load()

    @work(thread=True, exclusive=True, group="projects")
    def _load(self) -> None:
        try:
            found = self.gapp.services.projects()
        except RECOVERABLE as error:
            self.app.call_from_thread(self.fill, [], str(error))
            return
        self.app.call_from_thread(self.fill, found, "")

    def fill(self, found: list[dict[str, Any]], error: str) -> None:
        self.projects = found
        options = self.query_one("#existing", OptionList)
        options.clear_options()
        for item in found:
            options.add_option(Option(str(item["name"]), id=str(item["id"])))
        self.query_one("#project-status", Static).update(Text(f"✘ {error}", style=theme.FAILED) if error else Text(""))

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self._bind(None, event.value)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self._bind(event.option_id, str(event.option.prompt))

    def action_next(self) -> None:
        return None

    @work(thread=True, exclusive=True, group="project-bind")
    def _bind(self, project_id: str | None, name: str) -> None:
        try:
            chosen = self.gapp.services.bind_project(project_id, name)
        except RECOVERABLE as error:
            self.app.call_from_thread(
                self.query_one("#project-status", Static).update, Text(f"✘ {error}", style=theme.FAILED)
            )
            return
        self.app.call_from_thread(self.bound, chosen)

    def bound(self, name: str) -> None:
        self.notify(f"project {name}", timeout=3)
        self.post_message(self.Done())


STEP_FACTORIES: Final[dict[str, Callable[[], Step]]] = {
    "check": CheckStep,
    "keys": KeysStep,
    "start": StartStep,
    "agent": AgentStep,
    "project": ProjectStep,
}


class SetupScreen(AppScreen):
    """The wizard. ``esc`` is one step back; on the first step it leaves.

    ``checks`` are environment checks already run (during the splash): the check step shows them, and when none
    failed the wizard opens on the keys step. ``start`` opens a later step: a configured machine in a folder that is
    not bound to a project yet goes to start, agent or project.
    """

    def __init__(self, checks: list[doctor.Check] | None = None, *, start: str = "check") -> None:
        super().__init__()
        self.index = 0
        self.checks = checks
        self.start = STEPS.index(start)

    def compose(self) -> ComposeResult:
        yield Static(id="stepbar")
        with ContentSwitcher(initial=STEPS[0], id="steps"):
            for name in STEPS:
                step = STEP_FACTORIES[name]()
                step.id = name
                yield step
        yield Footer()

    def on_mount(self) -> None:
        if self.start:
            self.go(self.start)  # a later step: setup is done, this folder still needs the rest
            return
        if self.checks is None:
            self.go(0)
            return
        check = self.query_one(f"#{STEPS[0]}", CheckStep)
        check.show(self.checks)
        self.go(0 if any(c.status == doctor.FAIL for c in self.checks) else 1)

    @property
    def step(self) -> Step:
        return self.query_one(f"#{STEPS[self.index]}", Step)

    def go(self, index: int) -> None:
        self.step.deactivate()
        self.index = index
        self.query_one(ContentSwitcher).current = STEPS[index]
        self.paint_bar()
        self.call_after_refresh(self.step.activate)  # focus only works once the step is displayed
        self.refresh_bindings()

    def paint_bar(self) -> None:
        bar = Text("setup", style=theme.MUTED)
        for number, name in enumerate(STEPS):
            bar.append(" ─ ", style=theme.RULE)
            if number < self.index:
                bar.append("✔ ", style=theme.OK)
                bar.append(name, style=theme.MUTED)
            elif number == self.index:
                bar.append("● ", style=theme.gradient(0.5))
                bar.append(name, style=f"bold {theme.INK}")
            else:
                bar.append(f"○ {name}", style=theme.MUTED)
        self.query_one("#stepbar", Static).update(bar)

    def on_step_done(self, event: Step.Done) -> None:
        event.stop()
        if self.index + 1 < len(STEPS):
            self.go(self.index + 1)
        else:
            self.step.deactivate()
            self.app.pop_screen()
            self.notify("ready", timeout=2)

    def action_back(self) -> None:
        if self.index > 0:
            self.go(self.index - 1)
        else:
            self.step.deactivate()
            self.app.pop_screen()


class StepScreen(AppScreen):
    """One step on its own (palette: Doctor, Start stack, Connect agent, Switch project)."""

    def __init__(self, factory: Callable[[], Step], title: str) -> None:
        super().__init__()
        self.factory = factory
        self.title_text = title

    def compose(self) -> ComposeResult:
        yield Static(Text(self.title_text, style=theme.MUTED), id="stepbar")
        step = self.factory()
        step.id = "only"
        yield step
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#only", Step).activate()

    def on_step_done(self, event: Step.Done) -> None:
        event.stop()
        self.query_one("#only", Step).deactivate()
        self.app.pop_screen()

    def action_back(self) -> None:
        self.query_one("#only", Step).deactivate()
        self.app.pop_screen()


def doctor_screen() -> StepScreen:
    return StepScreen(lambda: CheckStep(full=True), "doctor")


def start_screen() -> StepScreen:
    return StepScreen(StartStep, "start stack")


def agent_screen() -> StepScreen:
    return StepScreen(AgentStep, "connect agent")


def project_screen() -> StepScreen:
    return StepScreen(ProjectStep, "project")
