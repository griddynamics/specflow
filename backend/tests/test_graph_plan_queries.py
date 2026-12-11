"""Plan query module and schema setup."""

from __future__ import annotations

import graph.plan.queries as plan_queries
from graph.core import load_ontology
from graph.core.queries import Query
from graph.plan.names import PLAN_RELATIONS
from graph.plan.queries import READ_PLAN, delete_links, read_links
from graph.plan.schema import ensure_plan_schema
from graph.stores.postgres.dialect import POSTGRES_DIALECT
from graph.stores.postgres.schema import schema_objects
from graph_plan_support import SchemaStore
from graph_support import llm_config


def plan_catalog() -> list[Query]:
    """Every query of the plan catalog: its constants and one query of each factory per plan relation."""

    constants = [value for value in vars(plan_queries).values() if isinstance(value, Query)]
    typed = [factory(relation) for relation in PLAN_RELATIONS for factory in (read_links, delete_links)]
    return [*constants, *typed]


def test_plan_read_plan_is_a_plan_template() -> None:
    assert (READ_PLAN.name, READ_PLAN.template) == (
        "plan_read_plan",
        "plan.plan_read_plan",
    )


def test_every_plan_query_renders_and_binds_the_project() -> None:
    for query in plan_catalog():
        assert POSTGRES_DIALECT.render(query, {}), query.name
        POSTGRES_DIALECT.require_project_binding(query)


async def test_ensure_plan_schema_is_idempotent() -> None:
    ontology = load_ontology()
    store = SchemaStore()

    created = await ensure_plan_schema(store, ontology, llm_config(embedding_dim=16))

    assert created == tuple(item.name for item in schema_objects(ontology))
    assert await ensure_plan_schema(store, ontology, llm_config(embedding_dim=16)) == ()
    assert store.dimensions == [16, 16]
