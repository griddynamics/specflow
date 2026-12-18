"""Screen 1: the splash. Nodes appear one by one, edges draw, the wordmark fades in while the startup checks run.

It ends when the animation is done and the app says the checks are done (`ready`); any key skips it at once."""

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
DURATION: Final = 1.0  # screens.md: "up to 1 s"; it waits longer only while the start-up checks still run
STEP: Final = 0.04
ART_WIDTH: Final = 62
GRAPH_HEIGHT: Final = 6
TAGLINE_AT: Final = 0.8
LOADING: Final = "loading"
DOTS_EVERY: Final = 0.4


class SplashArt(Widget):
    DEFAULT_CSS = "SplashArt { width: 64; height: 16; }"
    progress = reactive(0.0)
    dots = reactive(0)
    ready = reactive(default=False)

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
        text.append("\n\n")
        if not self.ready:
            loading = LOADING + "." * self.dots + " " * (3 - self.dots)
            text.append(loading.center(ART_WIDTH), style=theme.MUTED)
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
        art = self.query_one(SplashArt)
        art.progress = min(1.0, self._elapsed / DURATION)
        art.dots = int(self._elapsed / DOTS_EVERY) % 4
        if self._elapsed >= DURATION and art.ready:
            self.finish()

    def mark_ready(self) -> None:
        """The startup checks are done: stop the loading dots; the splash ends once the animation has too."""
        self.query_one(SplashArt).ready = True

    def on_key(self, event: events.Key) -> None:
        event.stop()
        self.finish()

    def on_click(self) -> None:
        self.finish()

    def finish(self) -> None:
        if self.is_current:
            self.dismiss(None)
