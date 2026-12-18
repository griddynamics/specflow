"""Screen 2: Home. The graph glyph on the left, the pipeline on the right, one state word per row."""

from __future__ import annotations

import time
from dataclasses import dataclass, replace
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
from graphico_cli.tui.base import live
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
ADD_DOCUMENTS: Final = (
    "Add the documents Graphico should read: specs, notes, designs (PDF, DOCX, MD, XLSX, draw.io). "
    "Or ask your agent to import them from Notion, Confluence, Drive (i)."
)
ROW_NAMES: Final = ("Stack", "Sources", "Graph", "Gaps", "Plan", "Agent")
ROW_SCREENS: Final = {"Stack": "stack", "Sources": "sources", "Graph": "graph", "Agent": "agent"}
# The Agent screen step (0-based) a Home row opens.
ROW_STEPS: Final = {"Gaps": 2, "Plan": 3}
# The key shown beside the Next sentence: an action key, or the key of the screen the step opens.
ACTION_KEYS: Final = {
    "start": "u",
    "project": "f",
    "sources": "f",
    "build": "b",
    "graph": "g",
    "agent": "m",
    "copy": "c",
    "plan": "p",
    "integrations": "i",
}


@dataclass(frozen=True, slots=True)
class Row:
    label: str
    word: str
    hint: str = ""
    current: bool = False


@dataclass(frozen=True, slots=True)
class NextStep:
    """What the user should do now: the row it belongs to, one sentence, and the action behind its key hint."""

    row: str
    sentence: str
    action: str  # start, project, sources, build, graph, agent, copy, plan, integrations, none


def next_step(report: dict[str, Any] | None, *, agent: bool) -> NextStep | None:
    """The one next step for a status report (None: not loaded yet). Pure: the rows and ``enter`` both use it."""

    if report is None:
        return None
    stack, graph, plan = report["stack"], report["graph"]["status"], report["plan"]
    files = int(report["sources"]["files"])
    processed = min(int(report["sources"].get("processed", 0)), files)
    stale = "This folder's project no longer exists. Link it to a project."
    steps = (
        (not (report["setup"] and stack["api"] and stack["mcp"]), NextStep("Stack", "Start the stack.", "start")),
        (
            report["project"] is None,
            NextStep("Sources", stale if report.get("project_stale") else "Link this folder to a project.", "project"),
        ),
        (not files, NextStep("Sources", ADD_DOCUMENTS, "sources")),
        (
            graph not in (*BUILT, "running") and processed < files,
            NextStep("Sources", f"Reading your files: {processed} of {files}.", "sources"),
        ),
        (
            graph in (None, "idle", "failed"),
            NextStep("Graph", f"Build the graph from your {files} files.", "build"),
        ),
        (graph == "running", NextStep("Graph", "Building the graph. This takes a few minutes.", "graph")),
        (not agent, NextStep("Agent", "Connect your agent so it can answer gaps.", "agent")),
        (bool(int(report["gaps_open"])), NextStep("Gaps", f'Open your agent and say "{GAPS_PROMPT}".', "copy")),
        (plan["status"] == "running", NextStep("Plan", "Writing the plan. This takes a few minutes.", "none")),
        (not plan["has_plan"], NextStep("Plan", "Generate the implementation plan.", "plan")),
    )
    done = NextStep(
        "Plan", "Ask your agent what to build first, or export the plan to Jira or Linear (i).", "integrations"
    )
    return next((step for due, step in steps if due), done)


def how_it_works(report: dict[str, Any] | None) -> list[str]:
    """Agent screen steps: ``done``, ``next`` (the first not done) or blank (all blank until loaded)."""

    if report is None:
        return [""] * 4
    built = report["graph"]["status"] in BUILT
    done = [
        int(report["sources"]["files"]) > 0,
        built,
        built and not int(report["gaps_open"]),
        report["plan"]["has_plan"],
    ]
    current = done.index(False) if False in done else -1
    return ["done" if flag else "next" if index == current else "" for index, flag in enumerate(done)]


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
    if report.get("gaps_running"):
        # BUG-17: the gap run after a build is still looking; "CLEAR" would claim there are none
        return Row("Gaps", f"{gaps} OPEN", "checking for more…") if gaps else Row("Gaps", "CHECKING")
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

    if report is None:
        return [Row(name, "—") for name in ROW_NAMES[:-1]] + [Row("Agent", "CONNECTED" if agent else "—")]
    agent_row = Row("Agent", "CONNECTED" if agent else "NOT CONNECTED")
    files = report["sources"]["files"]
    sources_word = "NO PROJECT" if report["project"] is None else f"{files} FILES" if files else "—"
    rows = [
        Row("Stack", _stack_word(report)),
        Row("Sources", sources_word),
        Row("Graph", GRAPH_WORDS.get(report["graph"]["status"] or "", "—")),
        _gaps_row(report),
        _plan_row(report),
        agent_row,
    ]
    step = next_step(report, agent=agent)
    if step is None:
        return rows
    return [
        replace(row, word="NEXT" if row.word == "—" else row.word, current=True) if row.label == step.row else row
        for row in rows
    ]


def render_row(row: Row, *, selected: bool = False) -> Text:
    text = Text()
    text.append("▸ " if selected else "  ", style=theme.WORKING)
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


class PipelineRow(Static):
    """One pipeline row; a click selects it and opens its screen."""

    def __init__(self, name: str) -> None:
        super().__init__(id=f"row-{name.lower()}")
        self.row_name = name

    def on_click(self) -> None:
        cast("HomeScreen", self.screen).select(self.row_name, open_it=True)


class HomeScreen(Screen[None]):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("s", "open('stack')", "stack"),
        Binding("f", "open('sources')", "sources"),
        Binding("g", "open('graph')", "graph"),
        Binding("m", "open('agent')", "agent"),
        Binding("i", "open('integrations')", "integrations"),
        Binding("comma", "open('settings')", "settings", key_display=","),
        Binding("up,k", "move(-1)", "select", key_display="↑↓"),
        Binding("down,j", "move(1)", "select", show=False),
        Binding("enter", "open_row", "open", key_display="⏎"),
        Binding("q", "quit", "quit"),
        # The action keys: shown in the footer only while the action is the recommended one (check_action),
        # and always working through the hidden twin below.
        Binding("b", "build", "build"),
        Binding("p", "generate", "plan"),
        Binding("u", "start_stack", "start stack"),
        Binding("b", "build_quiet", "build", show=False),
        Binding("p", "generate_quiet", "generate plan", show=False),
        Binding("u", "start_stack_quiet", "start stack", show=False),
        Binding("c", "copy_gaps", "copy", show=False),
    ]
    SHOWN: ClassVar[dict[str, str]] = {"build": "build", "generate": "plan", "start_stack": "start"}

    def __init__(self) -> None:
        super().__init__()
        self.report: dict[str, Any] | None = None
        self.agent = False
        self.rows: dict[str, str] = {}
        self.selected = ROW_NAMES[0]
        self._moved = False
        self._timer: Timer | None = None
        self._polling = False
        self._generation = 0  # each poll's number: a result from an older poll is dropped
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
                    yield PipelineRow(name)
                yield Static(id="next")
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
        # BUG-18: always fetch afresh when coming back (e.g. from the wizard): a poll started before setup must
        # not paint the old state, nor hold the next poll back until it ends
        self.poll(fresh=True)
        if self._timer is None:
            self._timer = self.set_interval(POLL_SECONDS, self.poll)

    def on_screen_suspend(self) -> None:
        self.query_one(GraphGlyph).pause()
        if self._timer is not None:
            self._timer.stop()
            self._timer = None

    # Data
    def poll(self, *, fresh: bool = False) -> None:
        if fresh or not self._polling:
            self._polling = True
            self._generation += 1
            self._fetch(self._generation)
        self.check_agent()  # throttled; also notices an agent connected outside the TUI (BUG-21)

    @work(thread=True, group="home-poll")
    def _fetch(self, generation: int) -> None:
        worker = get_current_worker()
        try:
            report: dict[str, Any] | None = self.gapp.services.status()
        except RECOVERABLE as error:
            report = None
            message = str(error)
        else:
            message = str(report.get("error", "")) if report else ""
        if not worker.is_cancelled:
            self.app.call_from_thread(self.apply_report, report, message, generation)

    @live
    def apply_report(self, report: dict[str, Any] | None, error: str = "", generation: int | None = None) -> None:
        """Paint ``report``; ``generation`` is the poll's number (None: a report from elsewhere, always painted)."""

        if generation is not None:
            if generation != self._generation:
                return  # an older poll answered late: a newer one is on its way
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

    @live
    def set_agent(self, *, connected: bool) -> None:
        self.agent = connected
        self.paint()

    def paint(self) -> None:
        rows = build_rows(self.report, agent=self.agent)
        report = self.report
        step = next_step(report, agent=self.agent)
        if step and not self._moved:
            self.selected = step.row
        self.rows = {}
        for row in rows:
            widget = self.query_one(f"#row-{row.label.lower()}", PipelineRow)
            widget.update(render_row(row, selected=row.label == self.selected))
            widget.set_class(row.label == self.selected, "-selected")
            self.rows[row.label] = f"{row.word} {row.hint}".strip()
        panel = Text()
        if step:
            panel.append(step.sentence + "  ")
            panel.append(ACTION_KEYS.get(step.action, ""), style=theme.MUTED)
        self.query_one("#next", Static).update(panel)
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
        if name == "sources" and self.report is not None and self.report["project"] is None:
            self.gapp.open_setup("project")  # nothing to list until the folder is linked
        else:
            self.gapp.open_screen(name)

    def action_build(self) -> None:
        self.gapp.run_job("build")

    action_build_quiet = action_build

    def action_start_stack(self) -> None:
        self.gapp.open_screen("start")

    action_start_stack_quiet = action_start_stack

    def select(self, name: str, *, open_it: bool = False) -> None:
        self.selected = name
        self._moved = True
        self.paint()
        if open_it:
            self.action_open_row()

    def action_move(self, step: int) -> None:
        index = ROW_NAMES.index(self.selected) + step
        self.select(ROW_NAMES[max(0, min(index, len(ROW_NAMES) - 1))])

    def action_open_row(self) -> None:
        """``enter`` only ever opens a screen; the actions have their own keys."""

        if self.selected in ROW_STEPS:
            self.gapp.open_agent(ROW_STEPS[self.selected])
        else:
            self.action_open(ROW_SCREENS[self.selected])

    def check_action(self, action: str, _parameters: tuple[object, ...]) -> bool | None:
        want = self.SHOWN.get(action)
        if want is None:
            return True
        step = next_step(self.report, agent=self.agent)
        return step is not None and step.action == want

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

    action_generate_quiet = action_generate
