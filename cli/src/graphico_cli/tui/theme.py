"""The palette in one place (the same values as ``graphico.tcss``) and the state-word colours.

Base is monochrome (ink and paper of ``docs/mission-control/landing.css``); colour is the accent only: a
teal to violet gradient for the wordmark and the graph glyph, and state words (green ok, amber working or
attention, red failed, muted none).
"""

from __future__ import annotations

from typing import Final

from rich.text import Text

BG: Final = "#0d0d0d"
INK: Final = "#f2f2f2"
MUTED: Final = "#939393"
RULE: Final = "#333333"
GRADIENT_FROM: Final = "#2dd4bf"
GRADIENT_TO: Final = "#8b5cf6"
OK: Final = "#4ade80"
WORKING: Final = "#fbbf24"
FAILED: Final = "#f87171"

GREEN_WORDS: Final = frozenset(
    {"RUNNING", "READY", "PARSED", "CONNECTED", "INSTALLED", "DONE", "FOUND", "ON", "SUCCEEDED", "HEALTHY", "CLEAR"}
)
AMBER_WORDS: Final = frozenset(
    {
        "BUILDING",
        "PARSING",
        "QUEUED",
        "PULLING",
        "WAITING",
        "STARTING",
        "PLANNING",
        "NEEDS SETUP",
        "NO PROJECT",
        "NO MCP",
        "STOPPED",
        "OPEN",
        "PARTIAL",
        "SKIPPED",
        "DUPLICATE",
        "CHECKING",
        "SIGN IN",
        "NEXT",
        "NOT CONNECTED",
    }
)
RED_WORDS: Final = frozenset({"FAILED", "UNHEALTHY", "ERROR"})


def _channel(value: str, index: int) -> int:
    return int(value[1 + 2 * index : 3 + 2 * index], 16)


def gradient(position: float) -> str:
    """The accent colour at ``position`` (0 teal, 1 violet) as ``#rrggbb``."""

    t = min(1.0, max(0.0, position))
    parts = (
        round(_channel(GRADIENT_FROM, i) + (_channel(GRADIENT_TO, i) - _channel(GRADIENT_FROM, i)) * t)
        for i in range(3)
    )
    return "#" + "".join(f"{part:02x}" for part in parts)


def word_style(word: str) -> str:
    """The colour of a state word; the first word decides (``14 OPEN``, ``12 FILES``)."""

    upper = word.upper()
    if upper[:1].isdigit():
        return WORKING if upper.endswith(" OPEN") else INK
    if upper in GREEN_WORDS:
        return OK
    if upper in AMBER_WORDS:
        return WORKING
    if upper in RED_WORDS:
        return FAILED
    return MUTED


def state_text(word: str) -> Text:
    """A bare state word, coloured. ``—`` and unknown words stay muted."""

    return Text(word, style=word_style(word))
