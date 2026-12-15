"""Copy text to the system clipboard with the platform's own tool.

The terminal UI also sends OSC 52 (works over SSH in terminals that allow it). Not every terminal does: macOS
Terminal.app ignores it, so a local copy goes through ``pbcopy`` (or ``wl-copy``, ``xclip``, ``xsel``) as well.
"""

from __future__ import annotations

import shutil
import subprocess
from typing import Final

from graphico_cli import proc

TOOLS: Final = (
    ("pbcopy",),
    ("wl-copy",),
    ("xclip", "-selection", "clipboard"),
    ("xsel", "--clipboard", "--input"),
    ("clip.exe",),
)
TIMEOUT_SECONDS: Final = 2.0


def copy(text: str) -> bool:
    """True when a clipboard tool took the text."""

    for argv in TOOLS:
        if shutil.which(argv[0]) is None:
            continue
        try:
            done = proc.run(argv, capture=True, stdin_text=text, timeout=TIMEOUT_SECONDS)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if done.returncode == 0:
            return True
    return False
