"""The graph glyph of Home and Splash: nodes joined by edges drawn on a character grid.

Before the first build it drifts on its own; after a build its density follows the real count and nodes with open
gaps blink amber. The same drawing grows node by node on the splash.
"""

from __future__ import annotations

import math
from typing import Final

from rich.text import Text
from textual.reactive import reactive
from textual.widget import Widget

from graphico_cli.tui import theme

MAX_NODES: Final = 48
AMBIENT_NODES: Final = 16
COLS: Final = 8
CELL_ASPECT: Final = 2.0  # a character cell is about twice as tall as wide
NEIGHBOURS: Final = 2
SEED: Final = 7
BLINK_TICKS: Final = 2
PHASE_STEP: Final = 0.25
MIN_WIDTH: Final = 4
MIN_HEIGHT: Final = 3


def _noise(seed: float) -> float:
    """A repeatable value in [0, 1): a drawing needs no randomness, only a stable scatter."""

    value = math.sin(seed * 12.9898 + SEED) * 43758.5453
    return value - math.floor(value)


def _base_points() -> list[tuple[float, float]]:
    rows = MAX_NODES // COLS
    points = [
        (
            (col + 0.5 + (_noise(row * COLS + col) - 0.5) * 0.7) / COLS,
            (row + 0.5 + (_noise(1000 + row * COLS + col) - 0.5) * 0.7) / rows,
        )
        for row in range(rows)
        for col in range(COLS)
    ]
    order = sorted(range(len(points)), key=lambda i: _noise(2000 + i))
    return [points[i] for i in order]


BASE: Final = _base_points()


def _edges() -> list[tuple[int, int]]:
    found: set[tuple[int, int]] = set()
    for i, (x, y) in enumerate(BASE):
        near = sorted(
            (j for j in range(MAX_NODES) if j != i), key=lambda j: (BASE[j][0] - x) ** 2 + (BASE[j][1] - y) ** 2
        )
        found.update((min(i, j), max(i, j)) for j in near[:NEIGHBOURS])
    return sorted(found, key=lambda e: (e[1], e[0]))  # an edge appears when its later node does


EDGES: Final = _edges()


def node_count(items: int | None) -> int:
    """Visible nodes: ambient before the first build, else density from the real count."""

    if items is None:
        return AMBIENT_NODES
    return min(MAX_NODES, 10 + int(7 * math.sqrt(max(0, items))))


def _line(x0: int, y0: int, x1: int, y1: int) -> list[tuple[int, int]]:
    points: list[tuple[int, int]] = []
    dx, dy = abs(x1 - x0), -abs(y1 - y0)
    sx, sy = (1 if x0 < x1 else -1), (1 if y0 < y1 else -1)
    err = dx + dy
    while True:
        points.append((x0, y0))
        if (x0, y0) == (x1, y1):
            return points
        double = 2 * err
        if double >= dy:
            err += dy
            x0 += sx
        if double <= dx:
            err += dx
            y0 += sy


def draw(
    width: int,
    height: int,
    *,
    nodes: int,
    phase: float = 0.0,
    gap_nodes: frozenset[int] = frozenset(),
    blink_on: bool = True,
    edge_fraction: float = 1.0,
) -> Text:
    """The graph as styled text of ``height`` lines of ``width`` characters."""

    if width < MIN_WIDTH or height < MIN_HEIGHT:
        return Text("")
    grid: list[list[tuple[str, str]]] = [[(" ", "")] * width for _ in range(height)]

    def cell(index: int) -> tuple[int, int]:
        x, y = BASE[index]
        x += 0.025 * math.sin(phase * 0.7 + index)
        y += 0.03 * math.cos(phase * 0.5 + index * 1.7)
        return (
            min(width - 1, max(0, round(x * (width - 1)))),
            min(height - 1, max(0, round(y * (height - 1)))),
        )

    cells = [cell(i) for i in range(nodes)]
    visible = [e for e in EDGES if e[1] < nodes]
    for a, b in visible[: round(len(visible) * edge_fraction)]:
        for x, y in _line(*cells[a], *cells[b])[1:-1]:
            grid[y][x] = ("·", theme.RULE if y % 2 else "#4a4a4a")
    for index, (x, y) in enumerate(cells):
        if index in gap_nodes:
            grid[y][x] = ("◉", theme.WORKING) if blink_on else ("○", theme.MUTED)
        else:
            grid[y][x] = ("●", theme.gradient(BASE[index][0]))
    text = Text(no_wrap=True)
    for row in grid:
        for char, style in row:
            text.append(char, style=style or None)
        text.append("\n")
    text.rstrip()
    return text


class GraphGlyph(Widget):
    """Home's left pane. ``items`` None means no build yet (ambient); ``gaps`` nodes blink amber."""

    DEFAULT_CSS = "GraphGlyph { height: 1fr; padding: 1 2; }"
    tick = reactive(0)

    items: int | None = None
    gaps = 0

    def on_mount(self) -> None:
        self._timer = self.set_interval(0.25, self._advance)

    def _advance(self) -> None:
        self.tick += 1

    def pause(self) -> None:
        self._timer.pause()

    def resume(self) -> None:
        self._timer.resume()

    def set_data(self, items: int | None, gaps: int) -> None:
        self.items, self.gaps = items, gaps
        self.refresh()

    @property
    def nodes(self) -> int:
        return node_count(self.items)

    @property
    def gap_nodes(self) -> frozenset[int]:
        count = min(self.gaps, self.nodes)
        return frozenset(range(self.nodes - count, self.nodes))

    def render(self) -> Text:
        size = self.content_size
        return draw(
            size.width,
            size.height,
            nodes=self.nodes,
            phase=self.tick * PHASE_STEP,
            gap_nodes=self.gap_nodes,
            blink_on=(self.tick // BLINK_TICKS) % 2 == 0,
        )
