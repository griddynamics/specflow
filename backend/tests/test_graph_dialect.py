"""Offline tests of query dialects and execution plans (design D2): the plan and its reducer, the dialect's guard
and the neutral ``Query`` identity. No database. The PostgreSQL dialect's templates and rendering are
``tests/test_store_postgres.py``."""

from __future__ import annotations

from typing import Any

import pytest

import graph.core.queries as core_queries
from graph.core.dialect import (
    ExecutionPlan,
    PlannedStatement,
    identity_reducer,
    run_plan,
)
from graph.core.errors import ConformanceError
from graph.core.queries import NodeShape, Query, scope_sequence
from graph.stores.postgres.dialect import POSTGRES_DIALECT, binds_project_id


def test_a_single_statement_plan_returns_the_rows_as_they_are() -> None:
    plan = ExecutionPlan.single("RETURN 1", {"a": 1})
    assert plan.statements == (PlannedStatement("RETURN 1", {"a": 1}),)
    assert plan.reduce([[{"x": 1}]]) == [{"x": 1}]
    assert identity_reducer([]) == []


async def test_a_plan_runs_its_statements_in_order_and_reduces_their_results() -> None:
    seen: list[tuple[str, dict[str, Any]]] = []

    async def run(text: str, params: Any) -> list[dict[str, Any]]:
        seen.append((text, dict(params)))
        return [{"written": len(seen)}]

    def total(results: Any) -> list[dict[str, Any]]:
        return [{"written": sum(rows[0]["written"] for rows in results)}]

    plan = ExecutionPlan(
        (PlannedStatement("first", {"a": 1}), PlannedStatement("second", {"b": 2})),
        total,
    )
    assert await run_plan(plan, run) == [{"written": 3}]
    assert seen == [("first", {"a": 1}), ("second", {"b": 2})]


def test_the_guard_refuses_a_scoped_statement_that_does_not_bind_the_project_id() -> None:
    unbound = Query.literal("unbound", "SELECT n.uuid FROM graph.node AS n")
    lookalike = Query.literal("lookalike", "SELECT n.uuid FROM graph.node AS n WHERE n.group_id = :project_ids")
    for query in (unbound, lookalike):
        with pytest.raises(ConformanceError) as raised:
            POSTGRES_DIALECT.plan(query, {})
        assert raised.value.code == "query_missing_project_id"
        assert raised.value.fields["query"] == query.name


def test_an_unscoped_statement_needs_no_project_id() -> None:
    plan = POSTGRES_DIALECT.plan(core_queries.PING, {})
    assert not binds_project_id(plan.statements[0].text)


@pytest.mark.parametrize("template", ["core.nothing_like_this", "build.", "other.ping", "ping"])
def test_an_unknown_template_is_refused(template: str) -> None:
    with pytest.raises(ConformanceError) as raised:
        POSTGRES_DIALECT.plan(Query("x", template, project_scoped=False), {})
    assert raised.value.code == "query_template_unknown"


def test_query_identity_is_name_and_arguments_never_text() -> None:
    directed = scope_sequence(("A", "B"), ())
    either = scope_sequence(("A", "B"), ("A",))
    assert directed.name == either.name
    assert directed.identity != either.identity
    assert scope_sequence(("A", "B"), ()).identity == directed.identity
    params = {"project_id": "p", "spec_id": "s", "roots": [], "labels": []}
    planned = [POSTGRES_DIALECT.plan(query, params).statements[-1].params for query in (directed, either)]
    assert planned[0]["either_way"] != planned[1]["either_way"]  # the arguments, not the name, make the statement


def test_factories_validate_names_before_building_arguments() -> None:
    with pytest.raises(ConformanceError):
        core_queries.upsert_relationship("OK", NodeShape("Bad label", "uuid"), NodeShape("SpecNode", "uuid"))
