"""Terminal output helpers (the CLI's product is its printed text)."""

from __future__ import annotations

import json
import sys
from typing import Any


def say(text: str = "") -> None:
    sys.stdout.write(text + "\n")


def warn(text: str) -> None:
    sys.stderr.write(text + "\n")


def as_json(data: Any) -> None:
    say(json.dumps(data, indent=2, default=str))


def is_tty() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()
