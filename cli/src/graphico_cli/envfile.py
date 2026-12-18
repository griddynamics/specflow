"""Read and edit .env.local: other keys, comments and order stay; values are never printed."""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Final

_PLAIN: Final = re.compile(r"^[A-Za-z0-9._:/@+=-]*$")
_QUOTED_MIN: Final = 2
_LINE: Final = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")

LLM_KEYS: Final = (
    "LLM_GATEWAY_URL",
    "LLM_GATEWAY_API_KEY",
    "GRAPH_LLM_MODEL",
    "GRAPH_SMALL_MODEL",
    "GRAPH_EMBEDDING_MODEL",
)
SECRET_HINTS: Final = ("KEY", "SECRET", "PASSWORD", "TOKEN")


def _unquote(raw: str) -> str:
    value = raw.strip()
    if len(value) >= _QUOTED_MIN and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return value.split(" #", 1)[0].strip()


def parse(text: str) -> dict[str, str]:
    """The last value of each name."""

    values: dict[str, str] = {}
    for line in text.splitlines():
        match = _LINE.match(line)
        if match and not line.lstrip().startswith("#"):
            values[match.group(1)] = _unquote(match.group(2))
    return values


def read(path: Path) -> dict[str, str]:
    try:
        return parse(path.read_text(encoding="utf-8"))
    except OSError:
        return {}


def _render(value: str) -> str:
    if _PLAIN.match(value):
        return value
    if "'" in value:
        message = "value holds a single quote; set it in the env file by hand"
        raise ValueError(message)
    return f"'{value}'"


def update(path: Path, updates: dict[str, str]) -> None:
    """Set ``updates`` in place (replace the last line of a name, else append); mode 0600, atomic."""

    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    pending = dict(updates)
    for index in range(len(lines) - 1, -1, -1):
        match = _LINE.match(lines[index])
        if match and match.group(1) in pending and not lines[index].lstrip().startswith("#"):
            lines[index] = f"{match.group(1)}={_render(pending.pop(match.group(1)))}"
    lines.extend(f"{name}={_render(value)}" for name, value in pending.items())
    _write(path, lines)


def remove(path: Path, names: Iterable[str]) -> None:
    """Delete every (uncommented) line that sets one of ``names``; mode 0600, atomic."""

    gone = set(names)
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    kept = []
    for line in lines:
        match = _LINE.match(line)
        if not (match and match.group(1) in gone and not line.lstrip().startswith("#")):
            kept.append(line)
    _write(path, kept)


def _write(path: Path, lines: list[str]) -> None:
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tmp.chmod(0o600)
    tmp.replace(path)


def missing(values: dict[str, str], names: tuple[str, ...]) -> list[str]:
    return [name for name in names if not values.get(name, "").strip()]


def mask(name: str, value: str) -> str:
    """A value safe to show: secrets as dots, others as set."""

    if not value:
        return "(unset)"
    if any(hint in name for hint in SECRET_HINTS):
        return "•" * 8
    return value
