"""Screen 2: Home. The graph glyph on the left, the pipeline on the right, one state word per row."""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Final, cast

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical
from textual.screen import Screen
from textual.timer import Timer
from textual.widgets import Footer, Static
from textual.worker import get_current_worker

from graphico_cli import proc
from graphico_cli.tui import theme
from graphico_cli.tui.glyph import GraphGlyph
from graphico_cli.tui.services import RECOVERABLE

if TYPE_CHECKING:
    from graphico_cli.tui.app import GraphicoApp

POLL_SECONDS: Final = 2.0
AGENT_RECHECK_SECONDS: Final = 30.0
NARROW: Final = 100
GAPS_PROMPT: Final = "answer gaps"
BUILT: Final = ("succeeded", "partially_succeeded")
GRAPH_WORDS: Final = {"running": "BUILDING", "succeeded": "DONE", "partially_succeeded": "PARTIAL", "failed": "FAILED"}
ROW_NAMES: Final = ("Stack", "Sources", "Graph", "Gaps", "Plan", "Agent")


@dataclass(frozen=True, slots=True)
class Row:
    label: str
    word: str
    hint: str = ""


def _stack_word(report: dict[str, Any]) -> str:
    stack = report["stack"]
    if not report["setup"]:
        return "NEEDS SETUP"
    if stack["api"] and stack["mcp"]:
        return "RUNNING"
    return "PARTIAL" if stack["api"] or stack["mcp"] else "STOPPED"


def _gaps_row(report: dict[str, Any]) -> Row:
    gaps = int(report["gaps_open"])
    if report["graph"]["status"] not in BUILT:
        return Row("Gaps", "—")
    if not gaps:
        return Row("Gaps", "CLEAR")
    return Row("Gaps", f"{gaps} OPEN", f'→ ask your agent: "{GAPS_PROMPT}"   c copy')


def _plan_row(report: dict[str, Any]) -> Row:
    plan = report["plan"]
    if plan["status"] == "running":
        return Row("Plan", "PLANNING")
    if plan["has_plan"]:
        return Row("Plan", "DONE")
    if plan["status"] == "failed":
        return Row("Plan", "FAILED", "p retry")
    return Row("Plan", "READY", "p generate") if report["graph"]["status"] in BUILT else Row("Plan", "—")


def build_rows(report: dict[str, Any] | None, *, agent: bool) -> list[Row]:
    """The pipeline rows for a status report (None: not loaded yet)."""

    agent_row = Row("Agent", "CONNECTED" if agent else "—")
    if report is None:
        return [Row(name, "—") for name in ROW_NAMES[:-1]] + [agent_row]
    files = report["sources"]["files"]
    sources_word = "NO PROJECT" if report["project"] is None else f"{files} FILES" if files else "—"
    return [
        Row("Stack", _stack_word(report)),
        Row("Sources", sources_word),
        Row("Graph", GRAPH_WORDS.get(report["graph"]["status"] or "", "—")),
        _gaps_row(report),
        _plan_row(report),
        agent_row,
    ]


def render_row(row: Row) -> Text:
    text = Text()
    text.append(f"{row.label:<9}", style=theme.MUTED)
    text.append_text(theme.state_text(row.word))
    if row.hint:
        text.append("   " + row.hint, style=theme.MUTED)
    return text


def home_path(folder: Path) -> str:
    try:
        return "~/" + str(folder.relative_to(Path.home()))
    except ValueError:
        return str(folder)


class HomeScreen(Screen[None]):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("s", "open('stack')", "stack"),
        Binding("f", "open('sources')", "sources"),
        Binding("g", "open('graph')", "graph"),
        Binding("i", "open('integrations')", "integrations"),
        Binding("comma", "open('settings')", "settings", key_display=","),
        Binding("q", "quit", "quit"),
        Binding("p", "generate", "generate plan", show=False),
        Binding("c", "copy_gaps", "copy", show=False),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.report: dict[str, Any] | None = None
        self.agent = False
        self.rows: dict[str, str] = {}
        self._timer: Timer | None = None
        self._polling = False
        self.painted = False
        self._agent_checked = -AGENT_RECHECK_SECONDS
        self._last_error = ""

    @property
    def gapp(self) -> GraphicoApp:
        return cast("GraphicoApp", self.app)

    def compose(self) -> ComposeResult:
        with Vertical(id="frame", classes="panel"), Horizontal(id="home-body"):
            yield GraphGlyph(id="glyph")
            with Vertical(id="pipeline"):
                for name in ROW_NAMES:
                    yield Static(id=f"row-{name.lower()}")
        yield Footer()

    def on_mount(self) -> None:
        frame = self.query_one("#frame")
        frame.border_title = "graphico"
        frame.border_subtitle = home_path(self.gapp.services.folder)
        self.painted = True
        self.paint()
        self.gapp.apply_startup()

    def on_resize(self) -> None:
        self.set_class(self.size.width < NARROW, "-narrow")

    def on_screen_resume(self) -> None:
        self.query_one(GraphGlyph).resume()
        self.poll()
        self.check_agent()
        if self._timer is None:
            self._timer = self.set_interval(POLL_SECONDS, self.poll)

    def on_screen_suspend(self) -> None:
        self.query_one(GraphGlyph).pause()
        if self._timer is not None:
            self._timer.stop()
            self._timer = None

    # Data
    def poll(self) -> None:
        if not self._polling:
            self._polling = True
            self._fetch()

    @work(thread=True, group="home-poll")
    def _fetch(self) -> None:
        worker = get_current_worker()
        try:
            report: dict[str, Any] | None = self.gapp.services.status()
        except RECOVERABLE as error:
            report = None
            message = str(error)
        else:
            message = str(report.get("error", "")) if report else ""
        if not worker.is_cancelled:
            self.app.call_from_thread(self.apply_report, report, message)

    def apply_report(self, report: dict[str, Any] | None, error: str = "") -> None:
        self._polling = False
        if report is not None:
            self.report = report
        if error and error != self._last_error:
            self.notify(error, severity="warning", timeout=6)
        self._last_error = error
        self.paint()

    def check_agent(self) -> None:
        now = time.monotonic()
        if self.agent or now - self._agent_checked < AGENT_RECHECK_SECONDS:
            return
        self._agent_checked = now
        self._probe_agent()

    @work(thread=True, group="home-agent", exclusive=True)
    def _probe_agent(self) -> None:
        try:
            found = self.gapp.services.agent_connected()
        except RECOVERABLE:
            found = False
        self.app.call_from_thread(self.set_agent, connected=found)

    def set_agent(self, *, connected: bool) -> None:
        self.agent = connected
        self.paint()

    def paint(self) -> None:
        rows = build_rows(self.report, agent=self.agent)
        self.rows = {}
        for row in rows:
            self.query_one(f"#row-{row.label.lower()}", Static).update(render_row(row))
            self.rows[row.label] = f"{row.word} {row.hint}".strip()
        report = self.report
        frame = self.query_one("#frame")
        project = report["project"]["name"] if report and report["project"] else ""
        frame.border_title = f"graphico ─ {project}" if project else "graphico"
        if report:
            items = None
            if report["graph"]["status"] in (*BUILT, "failed"):
                items = int(report["sources"]["files"]) + sum(int(v) for v in report["graph"]["changes"].values())
            self.query_one(GraphGlyph).set_data(items, int(report["gaps_open"]))
        self.refresh_bindings()

    # Actions
    def action_open(self, name: str) -> None:
        self.gapp.open_screen(name)

    def action_quit(self) -> None:
        proc.terminate_all()  # a probe still running would hold the exit back
        self.app.exit()

    def action_copy_gaps(self) -> None:
        if self.report and self.report["gaps_open"]:
            self.app.copy_to_clipboard(GAPS_PROMPT)
            self.notify(f'copied "{GAPS_PROMPT}"', timeout=2)

    def action_generate(self) -> None:
        plan = self.rows.get("Plan", "")
        if not plan.startswith(("READY", "FAILED")):
            self.notify("the plan is not ready to start", timeout=3)
            return
        self.gapp.run_job("plan")
