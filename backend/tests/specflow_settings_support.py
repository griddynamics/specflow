"""Helpers of the settings tests (no tests in here)."""

from __future__ import annotations

import re
from pathlib import Path

ENV_EXAMPLE = Path(__file__).resolve().parents[2] / ".env.example"
NAME = re.compile(r"^#?\s?([A-Z][A-Z0-9_]*)=(.*)$")


def example_entries() -> dict[str, str]:
    entries = {}
    for line in ENV_EXAMPLE.read_text().splitlines():
        match = NAME.match(line)
        if match:
            entries[match.group(1)] = match.group(2)
    return entries
