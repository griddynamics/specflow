"""Workflow-id builders (SPECS section 11).

Pure and import-free so workflows can use them inside the sandbox. ``prefix``
is empty in production; tier-2 tests pass ``pytest-<run>-`` so every workflow
they start is recognisable and cleaned up.
"""

from __future__ import annotations

from uuid import UUID


def parse_workflow_id(document_id: UUID | str, *, prefix: str = "") -> str:
    """``doc-parse-{document_id}``."""

    return f"{prefix}doc-parse-{document_id}"
