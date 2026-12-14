"""Live graph-store tests of the plan schema setup."""

from __future__ import annotations

from graph.core.reader import GraphReader
from graph.plan.schema import ensure_plan_schema
from graph_plan_support import plan_ontology, shop_graph, write_spec_graph
from graph_probes import requires_live_graph
from graph_support import GraphProject, live_llm_config

pytest_plugins = ["graph_support"]

pytestmark = requires_live_graph()


async def test_plan_schema_entry_point_is_idempotent(graph_project: GraphProject) -> None:
    ontology = plan_ontology()

    await ensure_plan_schema(graph_project.store, ontology, live_llm_config())
    assert await ensure_plan_schema(graph_project.store, ontology, live_llm_config()) == ()


async def test_shop_fixture_written_to_the_store_reads_back_like_the_fake_reader(graph_project: GraphProject) -> None:
    project_id = graph_project.new_project()
    ontology = plan_ontology()
    fixture = shop_graph()

    await write_spec_graph(graph_project, project_id, fixture, ontology)
    reader = GraphReader(graph_project.store, ontology)

    written_nodes = await reader.nodes(project_id)
    written_edges = await reader.edges(project_id)
    written_documents = await reader.documents(project_id)
    written_fragments = await reader.fragments(project_id)

    expected_nodes = await fixture.nodes(project_id)
    assert [node.spec_id for node in written_nodes] == [node.spec_id for node in expected_nodes]
    assert [len(node.provenance) for node in written_nodes] == [len(node.provenance) for node in expected_nodes]
    assert [(edge.source, edge.relation, edge.target) for edge in written_edges] == [
        (edge.source, edge.relation, edge.target) for edge in await fixture.edges(project_id)
    ]
    assert [document.document_id for document in written_documents] == [
        document.document_id for document in await fixture.documents(project_id)
    ]
    assert [fragment.fragment_id for fragment in written_fragments] == [
        fragment.fragment_id for fragment in await fixture.fragments(project_id)
    ]
