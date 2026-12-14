"""Screen 6: the graph build's stages and counts. No graph browsing here; that is the agent's job through MCP."""

from __future__ import annotations

from typing import Any, ClassVar, Final

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical
from textual.widgets import Footer, Static

from graphico_cli.tui import theme
from graphico_cli.tui.services import RECOVERABLE
from graphico_cli.tui.stack_screen import Polling

DONE: Final = ("succeeded", "partially_succeeded")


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


class GraphScreen(Polling):
    BINDINGS: ClassVar[list[BindingType]] = [Binding("b", "rebuild", "rebuild"), *Polling.BINDINGS]

    def __init__(self) -> None:
        super().__init__()
        self.report: dict[str, Any] | None = None
        self.lines: list[str] = []

    def compose(self) -> ComposeResult:
        with Vertical(id="frame", classes="panel"):
            yield Static(id="stages", classes="pad")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#frame").border_title = "graph"

    @work(thread=True, exclusive=True, group="graph-poll")
    def _fetch(self) -> None:
        try:
            report = self.gapp.services.status()
        except RECOVERABLE:
            return
        self.app.call_from_thread(self.apply, report)

    def refresh_data(self) -> None:
        self._fetch()

    def apply(self, report: dict[str, Any]) -> None:
        self.report = report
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

    def action_rebuild(self) -> None:
        self.gapp.run_job("build")
