"""Gap schema setup offline: ``ensure_gap_schema`` creates the store's missing objects once (FR-GONT-05)."""

from __future__ import annotations

from graph.core import load_ontology
from graph.gap import ensure_gap_schema
from graph.stores.postgres.schema import schema_objects
from graph_plan_support import SchemaStore
from graph_support import llm_config


async def test_fr_gont_05_ensure_gap_schema_creates_the_store_objects_and_is_idempotent() -> None:
    ontology = load_ontology()
    store = SchemaStore()
    config = llm_config(embedding_dim=16)

    created = await ensure_gap_schema(store, ontology, config)

    assert created == tuple(item.name for item in schema_objects(ontology))
    assert await ensure_gap_schema(store, ontology, config) == ()
    assert store.dimensions == [16, 16]
