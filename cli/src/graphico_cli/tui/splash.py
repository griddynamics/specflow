"""Screen 1: the splash. Under a second, any key skips: nodes appear one by one, edges draw, the wordmark fades in."""

from __future__ import annotations

from typing import Final

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.reactive import reactive
from textual.screen import Screen
from textual.widget import Widget

from graphico_cli.tui import glyph, theme

WORDMARK: Final = (
    " ██████  ██████   █████  ██████  ██   ██ ██  ██████  ██████ ",
    "██       ██   ██ ██   ██ ██   ██ ██   ██ ██ ██      ██    ██",
    "██   ███ ██████  ███████ ██████  ███████ ██ ██      ██    ██",
    "██    ██ ██   ██ ██   ██ ██      ██   ██ ██ ██      ██    ██",
    " ██████  ██   ██ ██   ██ ██      ██   ██ ██  ██████  ██████ ",
)
TAGLINE: Final = "graph · gap · plan"
DURATION: Final = 0.9
STEP: Final = 0.04
ART_WIDTH: Final = 62
GRAPH_HEIGHT: Final = 6
TAGLINE_AT: Final = 0.8


class SplashArt(Widget):
    DEFAULT_CSS = "SplashArt { width: 64; height: 14; }"
    progress = reactive(0.0)

    def render(self) -> Text:
        p = self.progress
        top = glyph.draw(
            ART_WIDTH,
            GRAPH_HEIGHT,
            nodes=max(3, round(p * 14)),
            edge_fraction=min(1.0, max(0.0, (p - 0.2) / 0.6)),
        )
        text = Text(no_wrap=True)
        text.append_text(top)
        text.append("\n")
        revealed = round(min(1.0, max(0.0, (p - 0.3) / 0.6)) * ART_WIDTH)
        for line in WORDMARK:
            for column, char in enumerate(line):
                shown = char if column < revealed else " "
                text.append(shown, style=theme.gradient(column / ART_WIDTH))
            text.append("\n")
        text.append(TAGLINE.center(ART_WIDTH), style=theme.MUTED if p > TAGLINE_AT else theme.RULE)
        return text


class SplashScreen(Screen[None]):
    def compose(self) -> ComposeResult:
        yield SplashArt(id="art")

    def on_mount(self) -> None:
        self.styles.align = ("center", "middle")
        self._elapsed = 0.0
        self.set_interval(STEP, self._advance, name="splash")

    def _advance(self) -> None:
        self._elapsed += STEP
        self.query_one(SplashArt).progress = min(1.0, self._elapsed / DURATION)
        if self._elapsed >= DURATION:
            self.finish()

    def on_key(self, event: events.Key) -> None:
        event.stop()
        self.finish()

    def on_click(self) -> None:
        self.finish()

    def finish(self) -> None:
        if self.is_current:
            self.dismiss(None)
