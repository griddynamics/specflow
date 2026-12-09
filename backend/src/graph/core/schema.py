"""Schema setup of earlier releases, now a store method, re-exported from the store port.

``ensure_schema`` (``graph.core.store``) takes a ``GraphStore``.
"""

from __future__ import annotations

from graph.core.store import (
    FRAGMENT_TEXT_INDEX,
    SPEC_NODE_EMBEDDING_INDEX,
    SPEC_NODE_TEXT_INDEX,
    ensure_schema,
    foreign_labels,
)

__all__ = [
    "FRAGMENT_TEXT_INDEX",
    "SPEC_NODE_EMBEDDING_INDEX",
    "SPEC_NODE_TEXT_INDEX",
    "ensure_schema",
    "foreign_labels",
]
