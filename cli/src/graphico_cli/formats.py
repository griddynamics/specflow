"""Accepted document formats and size caps: a copy of the engine's table (file_parsers.formats, api.uploads)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Final

MIB: Final = 1024 * 1024


@dataclass(frozen=True, slots=True)
class Format:
    extension: str
    media_type: str
    max_bytes: int


FORMATS: Final = (
    Format(".pdf", "application/pdf", 100 * MIB),
    Format(".docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", 50 * MIB),
    Format(".pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation", 50 * MIB),
    Format(".xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", 50 * MIB),
    Format(".html", "text/html", 10 * MIB),
    Format(".md", "text/markdown", 10 * MIB),
    Format(".csv", "text/csv", 10 * MIB),
    Format(".drawio", "application/vnd.jgraph.mxfile", 10 * MIB),
    Format(".drawio.svg", "application/vnd.graphico.drawio-svg", 10 * MIB),
    Format(".drawio.png", "application/vnd.graphico.drawio-png", 10 * MIB),
)
LEGACY: Final = (".doc", ".ppt", ".xls")
# Longest suffix first, so ``.drawio.svg`` wins over ``.svg``.
_ORDERED: Final = tuple(sorted(FORMATS, key=lambda f: -len(f.extension)))


def format_of(path: Path) -> Format | None:
    name = path.name.lower()
    return next((f for f in _ORDERED if name.endswith(f.extension)), None)
