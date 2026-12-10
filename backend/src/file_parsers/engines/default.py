"""The engine used when a caller names none: one ``DoclingEngine`` per process.

Importing this module imports Docling and torch (the ``parse`` extra of the api image). Only the parse
job (``parser.conversion``) imports ``file_parsers.convert``, and only the parser process (``specflow parser``, the
api's child) runs it; the api process never imports this package's parser modules.
"""

from __future__ import annotations

import functools

from file_parsers.engines.docling import DoclingEngine
from file_parsers.engines.port import DocumentEngine


@functools.cache
def default_engine() -> DocumentEngine:
    """One ``DoclingEngine`` per process: it keeps its loaded models (about 4 s to load)."""

    return DoclingEngine()
