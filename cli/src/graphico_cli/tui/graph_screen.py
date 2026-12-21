"""Screen 6: the graph build's stages and counts, why a build failed, and what the api did meanwhile.

No graph browsing here; that is the agent's job through MCP.
"""

from __future__ import annotations

from typing import Any, ClassVar, Final

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical
from textual.widgets import Footer, RichLog, Static

from graphico_cli import activity
from graphico_cli.tui import theme
from graphico_cli.tui.base import live
from graphico_cli.tui.services import RECOVERABLE
from graphico_cli.tui.stack_screen import Polling

DONE: Final = ("succeeded", "partially_succeeded")
SHOW_ERROR: Final = ("failed", "partially_succeeded")
KEEP: Final = 300


def stages(report: dict[str, Any] | None) -> list[tuple[str, str, str]]:
    """``(mark, name, detail)`` for parse, build, gaps."""

    if report is None or report["project"] is None:
        return [("○", "parse", ""), ("○", "build", ""), ("○", "gaps", "")]
    files, processed = int(report["sources"]["files"]), int(report["sources"]["processed"])
    build = report["graph"]["status"]
    if not files:
        parse = ("○", "parse", "")
    elif processed >= files:
        parse = ("✔", "parse", "")
    else:
        parse = ("●", "parse", f"{processed}/{files}")
    if build == "running":
        step = ("●", "build", "")
    elif build in DONE:
        step = ("✔", "build", "")
    elif build == "failed":
        step = ("✘", "build", "")
    else:
        step = ("○", "build", "")
    gaps = int(report["gaps_open"])
    last = ("○", "gaps", "") if build not in DONE else ("●", "gaps", f"{gaps} open") if gaps else ("✔", "gaps", "")
    return [parse, step, last]


MARK_STYLES: Final = {"✔": theme.OK, "●": theme.WORKING, "✘": theme.FAILED, "○": theme.MUTED}


def line_style(item: activity.Event) -> str:
    if item.level == "WARNING":
        return theme.WORKING
    return theme.FAILED if activity.is_warning(item) else theme.INK


def error_panel(report: dict[str, Any], events: list[activity.Event]) -> activity.Explanation | None:
    """Why the last build failed (or finished with parts skipped); None when it did not."""

    graph = report["graph"]
    if report["project"] is None or graph["status"] not in SHOW_ERROR:
        return None
    code = graph.get("error_code") or ("partially_succeeded" if graph["status"] == "partially_succeeded" else None)
    return activity.failure(code, events)


class GraphScreen(Polling):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("b", "rebuild", "rebuild"),
        Binding("c", "copy_error", "copy error"),
        Binding("l", "log", "api log"),
        *Polling.BINDINGS,
    ]

    def __init__(self) -> None:
        super().__init__()
        self.report: dict[str, Any] | None = None
        self.lines: list[str] = []
        self.events: list[activity.Event] | None = None
        self.error: activity.Explanation | None = None
        self.shown: list[str] = []
        self._status: str | None = None

    def compose(self) -> ComposeResult:
        with Vertical(id="frame", classes="panel"):
            yield Static(id="stages", classes="pad")
            yield Static(id="error", classes="pad")
            yield RichLog(id="activity", classes="step-log", max_lines=KEEP, wrap=True, markup=False)
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#frame").border_title = "graph"
        self.query_one("#error").display = False
        self.query_one("#stages").styles.height = "auto"
        self.query_one("#error").styles.height = "auto"

    @work(thread=True, exclusive=True, group="graph-poll")
    def _fetch(self) -> None:
        services = self.gapp.services
        try:
            report = services.status()
        except RECOVERABLE:
            return
        status, project = report["graph"]["status"], report["project"]
        events = self.events
        if project is not None and (events is None or status == "running" or status != self._status):
            try:
                events = activity.parse_lines(services.api_log(), project["id"])[-KEEP:]
            except RECOVERABLE:
                events = events or []
        self.app.call_from_thread(self.apply, report, events or [])

    def refresh_data(self) -> None:
        self._fetch()

    @live
    def apply(self, report: dict[str, Any], events: list[activity.Event] | None = None) -> None:
        self.report = report
        self.events = events if events is not None else self.events or []
        self._status = report["graph"]["status"]
        text = Text()
        self.lines = []
        for mark, name, detail in stages(report):
            text.append(f"{mark} ", style=MARK_STYLES[mark])
            text.append(f"{name:<8}", style=theme.INK if mark != "○" else theme.MUTED)
            text.append(detail + "\n", style=theme.MUTED)
            self.lines.append(f"{mark} {name} {detail}".strip())
        changes = report["graph"]["changes"]
        text.append("\n")
        text.append("Sources ", style=theme.MUTED)
        text.append(f"{report['sources']['files']}     ")
        text.append("Changes ", style=theme.MUTED)
        text.append("  ".join(f"{v} {k}" for k, v in sorted(changes.items())) or "—")
        self.query_one("#stages", Static).update(text)
        self.paint_error(report)
        self.paint_activity()

    def paint_error(self, report: dict[str, Any]) -> None:
        self.error = error_panel(report, self.events or [])
        box = self.query_one("#error", Static)
        box.display = self.error is not None
        if self.error is None:
            return
        text = Text()
        text.append(self.error.sentence + "\n", style=theme.FAILED)
        text.append("Fix: ", style=theme.MUTED)
        text.append(self.error.fix + "\n")
        text.append(
            self.error.code + (f" · {self.error.error_type}" if self.error.error_type else ""), style=theme.MUTED
        )
        box.update(text)

    def paint_activity(self) -> None:
        events = self.events or []
        plain = [activity.format_line(item) for item in events]
        if plain == self.shown:
            return
        log = self.query_one("#activity", RichLog)
        start = len(self.shown) if plain[: len(self.shown)] == self.shown else 0
        if start == 0:
            log.clear()
        for item, line in list(zip(events, plain, strict=True))[start:]:
            log.write(Text(line, style=line_style(item)))
        self.shown = plain

    def action_rebuild(self) -> None:
        self.gapp.run_job("build")

    def action_copy_error(self) -> None:
        if self.error is not None:
            self.copy(self.error.text(), "error copied")

    def action_log(self) -> None:
        self.gapp.open_log("api", push=True)
