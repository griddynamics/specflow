"""Plan schema setup.

The plan has no DDL of its own: the PostgreSQL store keeps plan nodes as foreign nodes in its generic
``graph.node`` table, unique on ``(group_id, label, uuid)`` (``node_foreign_uq``), and plan relationships in
``graph.edge``, unique on ``(group_id, rel_type, edge_key, source_id, target_id)`` (``edge_key_uq``); no other
plan key is unique in the database. The store's ``ensure_schema`` creates those tables and indexes;
``ensure_plan_schema`` is the convenience entry point of the plan for the same call.
"""

from __future__ import annotations

from typing import Any

from graph.core.ontology import Ontology
from graph.core.store import ensure_schema

__all__ = ["ensure_plan_schema"]


async def ensure_plan_schema(
    source: Any,
    ontology: Ontology,
    llm_config: Any,
) -> tuple[str, ...]:
    """Create the missing graph objects, the plan's included; return the names created (idempotent).

    ``source`` is a ``GraphStore``; ``ontology`` must hold the plan's ontology file. Errors are those of the
    store's ``ensure_schema``.
    """

    return await ensure_schema(source, ontology, llm_config)
