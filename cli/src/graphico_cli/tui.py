"""The terminal UI entry point. Phase 1 stub: prints the status; the Textual screens come next."""

from __future__ import annotations

from pathlib import Path

from graphico_cli import out, status


def run_tui() -> int:
    out.say(status.render(status.collect(Path.cwd())))
    return 0
