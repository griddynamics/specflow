"""Live graph-store tests of the gap schema setup: idempotent (FR-GONT-05)."""

from __future__ import annotations

from graph.core import load_ontology
from graph.gap import ensure_gap_schema
from graph_probes import requires_live_graph
from graph_support import GraphProject, live_llm_config

pytest_plugins = ["graph_support"]

pytestmark = requires_live_graph()


async def test_fr_gont_05_ensure_gap_schema_is_idempotent(
    graph_project: GraphProject,
) -> None:
    ontology = load_ontology()

    await ensure_gap_schema(graph_project.store, ontology, live_llm_config())
    assert await ensure_gap_schema(graph_project.store, ontology, live_llm_config()) == ()
