"""Offline tests of the schema objects: the DDL files, their parsing and their coverage of the ontology."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from graph.core import (
    ConfigurationError,
    Ontology,
    load_ontology,
)
from graph.core import queries as core_query_module
from graph.core.errors import ConformanceError
from graph.core.queries import (
    CORE_DDL,
    CORE_DDL_FILES,
    FOREIGN_KEY,
    foreign_node_constraint,
    load_core_ddl,
    submodule_ddl,
)
from graph.core.query_files import read_ddl_file
from graph.core.schema import SchemaObject, foreign_labels, parse_ddl_statement, schema_objects
from graph.stores._bolt.cypher import render_cypher
from graph_ddl_support import GAP_DDL_TEXT, load_gap_ddl
from graph_support import load_gap_ontology, shipped_ontology

# The Cypher schema file validation/cypher checks the queries and the DDL files against.
GRAPH_SCHEMA_FILE = Path(__file__).resolve().parents[1] / "graph-schema.yaml"
FOREIGN_PLACEHOLDER = "__FOREIGN_LABEL__"


@pytest.fixture
def ontology() -> Ontology:
    return shipped_ontology()


def objects_by_name(ontology: Ontology, ddl: tuple[str, ...] | None = None) -> dict[str, SchemaObject]:
    return {item.name: item for item in schema_objects(ontology, ddl)}


# The static DDL files are the source of truth (drift guard)


def expected_shipped_objects(ontology: Ontology) -> list[tuple[str, str, str, str, tuple[str, ...]]]:
    """The objects of "Constraints and indexes" for ``ontology`` (no foreign label)."""

    return [
        ("graph_spec_node_spec_id", "unique", "NODE", "SpecNode", ("group_id", "spec_id")),
        ("graph_spec_node_uuid", "unique", "NODE", "SpecNode", ("group_id", "uuid")),
        ("graph_document_id", "unique", "NODE", "Document", ("group_id", "document_id")),
        ("graph_fragment_id", "unique", "NODE", "Fragment", ("group_id", "fragment_id")),
        ("graph_spec_node_identity_key", "range", "NODE", "SpecNode", ("group_id", "identity_key")),
        ("graph_spec_node_embedding", "vector", "NODE", "SpecNode", ("embedding",)),
        ("graph_spec_node_name_embedding", "vector", "NODE", "SpecNode", ("name_embedding",)),
        ("graph_spec_node_text", "fulltext", "NODE", "SpecNode", ("name", "statement_text")),
        ("graph_fragment_text", "fulltext", "NODE", "Fragment", ("text",)),
        *[
            (f"graph_edge_key_{relation.lower()}", "range", "RELATIONSHIP", relation, ("group_id", "edge_key"))
            for relation in sorted(ontology.relations)
        ],
    ]


def test_the_shipped_ddl_defines_exactly_the_objects_of_the_shipped_ontology(ontology: Ontology) -> None:
    """Drift guard: every relation of the shipped ontology has its edge-key index in the DDL files, and
    the DDL defines nothing else than the data model's objects."""

    found = [
        (item.name, item.kind, item.entity, item.label, item.properties) for item in schema_objects(ontology, CORE_DDL)
    ]
    assert found == expected_shipped_objects(ontology)
    assert len(found) == 9 + len(ontology.relations)


def test_every_ddl_statement_is_one_idempotent_create_with_its_text(ontology: Ontology) -> None:
    assert tuple(statement for name in CORE_DDL_FILES for statement in load_core_ddl(name)) == CORE_DDL
    core_objects = schema_objects(ontology, CORE_DDL)
    assert [item.statement for item in core_objects] == list(CORE_DDL)
    for item in core_objects:
        assert item.statement.startswith("CREATE ") and f" {item.name} IF NOT EXISTS FOR " in item.statement
        assert item.query().name == f"create_{item.name}" and not item.query().project_scoped
    by_name = objects_by_name(ontology)
    assert by_name["graph_spec_node_spec_id"].statement == (
        "CREATE CONSTRAINT graph_spec_node_spec_id IF NOT EXISTS FOR (n:SpecNode) "
        "REQUIRE (n.group_id, n.spec_id) IS UNIQUE"
    )
    assert by_name["graph_edge_key_part_of"].statement == (
        "CREATE INDEX graph_edge_key_part_of IF NOT EXISTS FOR ()-[r:PART_OF]-() ON (r.group_id, r.edge_key)"
    )
    assert by_name["graph_spec_node_identity_key"].statement == (
        "CREATE INDEX graph_spec_node_identity_key IF NOT EXISTS FOR (n:SpecNode) ON (n.group_id, n.identity_key)"
    )
    assert by_name["graph_spec_node_embedding"].statement == (
        "CREATE VECTOR INDEX graph_spec_node_embedding IF NOT EXISTS FOR (n:SpecNode) ON (n.embedding) OPTIONS "
        "{indexConfig: {`vector.dimensions`: $dimension, `vector.similarity_function`: 'cosine'}}"
    )
    assert by_name["graph_spec_node_text"].statement == (
        "CREATE FULLTEXT INDEX graph_spec_node_text IF NOT EXISTS FOR (n:SpecNode) ON EACH [n.name, n.statement_text]"
    )


def test_a_ddl_file_is_split_into_statements_without_comments(tmp_path: Path) -> None:
    path = tmp_path / "two.cypher"
    path.write_text(
        "// header\nCREATE INDEX graph_a IF NOT EXISTS\n  FOR (n:A) ON (n.group_id, n.a);\n\n"
        "// second\nCREATE CONSTRAINT graph_b IF NOT EXISTS FOR (n:B)\n  REQUIRE (n.group_id, n.b) IS UNIQUE;\n",
        encoding="utf-8",
    )
    assert read_ddl_file(path) == (
        "CREATE INDEX graph_a IF NOT EXISTS FOR (n:A) ON (n.group_id, n.a)",
        "CREATE CONSTRAINT graph_b IF NOT EXISTS FOR (n:B) REQUIRE (n.group_id, n.b) IS UNIQUE",
    )


@pytest.mark.parametrize(
    "statement",
    [
        "CREATE INDEX graph_x FOR (n:SpecNode) ON (n.group_id, n.x)",  # not idempotent
        "CREATE INDEX other_x IF NOT EXISTS FOR (n:SpecNode) ON (n.group_id, n.x)",  # not a graph_* name
        "CREATE INDEX graph_x IF NOT EXISTS FOR (n:SpecNode) ON (m.group_id, n.x)",  # another variable
        "CREATE TEXT INDEX graph_x IF NOT EXISTS FOR (n:SpecNode) ON (n.x)",  # unknown kind
        (  # literal dimension
            "CREATE VECTOR INDEX graph_x IF NOT EXISTS FOR (n:SpecNode) ON (n.embedding) OPTIONS "
            "{indexConfig: {`vector.dimensions`: 16, `vector.similarity_function`: 'cosine'}}"
        ),
        (  # another similarity
            "CREATE VECTOR INDEX graph_x IF NOT EXISTS FOR (n:SpecNode) ON (n.embedding) OPTIONS "
            "{indexConfig: {`vector.dimensions`: $dimension, `vector.similarity_function`: 'euclidean'}}"
        ),
        (  # two vector properties
            "CREATE VECTOR INDEX graph_x IF NOT EXISTS FOR (n:SpecNode) ON (n.a, n.b) OPTIONS "
            "{indexConfig: {`vector.dimensions`: $dimension, `vector.similarity_function`: 'cosine'}}"
        ),
        "MATCH (n) DETACH DELETE n",
    ],
)
def test_a_statement_of_no_known_form_is_refused(ontology: Ontology, statement: str) -> None:
    with pytest.raises(ConfigurationError) as raised:
        parse_ddl_statement(statement, position=3)
    assert (raised.value.code, raised.value.fields) == ("schema_ddl_unrecognised", {"position": 3})
    with pytest.raises(ConfigurationError) as raised:
        schema_objects(ontology, (*CORE_DDL, statement))
    assert (raised.value.code, raised.value.fields["position"]) == ("schema_ddl_unrecognised", len(CORE_DDL))


def test_a_name_defined_twice_is_refused(ontology: Ontology) -> None:
    again = CORE_DDL[0].replace("(n.group_id, n.spec_id)", "(n.group_id, n.other)")
    with pytest.raises(ConfigurationError) as raised:
        schema_objects(ontology, (*CORE_DDL, again))
    assert (raised.value.code, raised.value.fields) == (
        "schema_ddl_duplicate_name",
        {"name": "graph_spec_node_spec_id"},
    )


def test_a_relation_without_its_ddl_statement_fails_loudly(ontology: Ontology) -> None:
    """The ontology never renders a statement: a relation the DDL does not cover stops the setup."""

    ddl = tuple(statement for statement in CORE_DDL if "graph_edge_key_part_of " not in statement)
    with pytest.raises(ConfigurationError) as raised:
        schema_objects(ontology, ddl)
    assert raised.value.code == "schema_ddl_incomplete"
    assert raised.value.fields == {
        "missing": 1,
        "kind": "range",
        "entity": "RELATIONSHIP",
        "label": "PART_OF",
        "properties": "group_id, edge_key",
    }


def test_a_foreign_label_without_its_ddl_statement_fails_loudly(tmp_path: Path) -> None:
    gap = load_gap_ontology(tmp_path)
    with pytest.raises(ConfigurationError) as raised:
        schema_objects(gap)  # the shipped DDL covers the Gap label and CITES, not this ontology's FLAGS
    assert raised.value.code == "schema_ddl_incomplete"
    assert raised.value.fields["missing"] == 1
    ddl = tuple(statement for statement in load_gap_ddl(tmp_path) if "graph_foreign_uuid_gap " not in statement)
    with pytest.raises(ConfigurationError) as raised:
        schema_objects(gap, ddl)
    assert raised.value.fields == {
        "missing": 1,
        "kind": "unique",
        "entity": "NODE",
        "label": "Gap",
        "properties": "group_id, uuid",
    }


@pytest.mark.parametrize(
    ("dropped", "fields"),
    [
        (
            "graph_document_id ",
            {
                "missing": 1,
                "kind": "unique",
                "entity": "NODE",
                "label": "Document",
                "properties": "group_id, document_id",
            },
        ),
        (
            "graph_spec_node_name_embedding ",
            {"missing": 1, "kind": "vector", "entity": "NODE", "label": "SpecNode", "properties": "name_embedding"},
        ),
    ],
)
def test_a_core_object_without_its_ddl_statement_fails_loudly(
    ontology: Ontology, dropped: str, fields: dict[str, Any]
) -> None:
    ddl = tuple(statement for statement in CORE_DDL if dropped not in statement)
    with pytest.raises(ConfigurationError) as raised:
        schema_objects(ontology, ddl)
    assert (raised.value.code, raised.value.fields) == ("schema_ddl_incomplete", fields)


def test_a_search_index_under_another_name_fails_loudly(ontology: Ontology) -> None:
    ddl = tuple(statement.replace("graph_fragment_text ", "graph_fragment_words ") for statement in CORE_DDL)
    with pytest.raises(ConfigurationError) as raised:
        schema_objects(ontology, ddl)
    assert (raised.value.code, raised.value.fields) == (
        "schema_ddl_incomplete",
        {"missing": 1, "name": "graph_fragment_text"},
    )


def test_a_schema_object_without_ddl_has_no_query() -> None:
    with pytest.raises(ConformanceError) as raised:
        SchemaObject("graph_x", "range", "NODE", "SpecNode", ("group_id", "x")).query()
    assert raised.value.code == "schema_object_without_ddl"


# Creation and idempotence


def test_default_schema_objects_include_discovered_submodule_ddl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Submodule DDL is found as package data, without importing the submodule."""

    for name in ("plan/ddl/first.cypher", "_private/ddl/ignored.cypher", "stores/ddl/ignored.cypher"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("CREATE INDEX graph_index IF NOT EXISTS FOR (n:A) ON (n.group_id, n.a);\n", encoding="utf-8")
    (tmp_path / "plan" / "ddl" / "notes.txt").write_text("not DDL\n", encoding="utf-8")
    monkeypatch.setattr(core_query_module, "GRAPH_ROOT", tmp_path)
    assert schema_objects(shipped_ontology())[-1].statement == (
        "CREATE INDEX graph_index IF NOT EXISTS FOR (n:A) ON (n.group_id, n.a)"
    )


def test_submodule_ddl_reads_statements_from_discovered_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = tmp_path / "plan" / "ddl"
    directory.mkdir(parents=True)
    statement = (
        "CREATE INDEX graph_edge_key_planned_by IF NOT EXISTS FOR ()-[r:PLANNED_BY]-() ON (r.group_id, r.edge_key)"
    )
    (directory / "second.cypher").write_text("// ignored\n" + statement + ";\n", encoding="utf-8")
    (directory / "first.cypher").write_text(
        "CREATE INDEX graph_first IF NOT EXISTS FOR (n:A) ON (n.group_id, n.a);\n", encoding="utf-8"
    )
    (directory / "notes.txt").write_text("not DDL\n", encoding="utf-8")
    monkeypatch.setattr(core_query_module, "GRAPH_ROOT", tmp_path)
    assert submodule_ddl() == ("CREATE INDEX graph_first IF NOT EXISTS FOR (n:A) ON (n.group_id, n.a)", statement)


# Foreign labels (declared by a submodule ontology file of another owner than build)


def test_the_shipped_ontology_has_no_foreign_label(ontology: Ontology) -> None:
    assert foreign_labels(ontology) == ()
    assert not [item for item in schema_objects(ontology, CORE_DDL) if item.name.startswith("graph_foreign_uuid_")]


def test_the_cypher_schema_maps_the_foreign_placeholder_to_the_foreign_labels(ontology: Ontology) -> None:
    """Drift guard: graph-schema.yaml declares the ``__FOREIGN_LABEL__.uuid`` constraint of the DDL template, and its
    ``policy.placeholder_labels`` maps ``__FOREIGN_LABEL__`` to exactly ``foreign_labels`` of the shipped ontology, the
    concrete labels whose DDL the cypher parity check then asks for.
    """

    data = yaml.safe_load(GRAPH_SCHEMA_FILE.read_text(encoding="utf-8"))
    assert f"{FOREIGN_PLACEHOLDER}.{FOREIGN_KEY}" in data["constraints"]["unique"]
    assert FOREIGN_PLACEHOLDER in data["nodes"]
    assert tuple(data["policy"]["placeholder_labels"][FOREIGN_PLACEHOLDER]) == foreign_labels(load_ontology())
    (template,) = load_core_ddl("foreign_node_constraint.cypher")
    assert f"FOR (n:{FOREIGN_PLACEHOLDER}) REQUIRE (n.group_id, n.{FOREIGN_KEY}) IS UNIQUE" in template


def test_every_foreign_label_gets_a_group_and_uuid_unique_constraint(tmp_path: Path) -> None:
    gap = load_gap_ontology(tmp_path)
    labels = foreign_labels(gap)
    assert labels == tuple(sorted(label for label in gap.labels if gap.owner_of(label) != "build"))
    assert "Gap" in labels
    assert "graph_foreign_uuid_gap" in GAP_DDL_TEXT
    by_name = objects_by_name(gap, load_gap_ddl(tmp_path))
    for label in labels:
        item = by_name[f"graph_foreign_uuid_{label.lower()}"]
        assert (item.kind, item.entity, item.label, item.properties) == ("unique", "NODE", label, ("group_id", "uuid"))
        assert render_cypher(item.query()) == (
            f"CREATE CONSTRAINT {item.name} IF NOT EXISTS FOR (n:{label}) REQUIRE (n.group_id, n.uuid) IS UNIQUE"
        )
    assert {item.label for item in by_name.values() if item.kind == "unique"} == {
        "SpecNode",
        "Document",
        "Fragment",
        *labels,
    }


def test_the_foreign_constraint_template_renders_the_statement_a_submodule_ddl_holds(tmp_path: Path) -> None:
    gap = load_gap_ontology(tmp_path)
    ddl = load_gap_ddl(tmp_path)
    rendered = tuple(foreign_node_constraint(label) for label in foreign_labels(gap))
    assert set(rendered) <= set(ddl)
    assert foreign_node_constraint("Gap") == (
        "CREATE CONSTRAINT graph_foreign_uuid_gap IF NOT EXISTS FOR (n:Gap) REQUIRE (n.group_id, n.uuid) IS UNIQUE"
    )
    without = tuple(statement for statement in ddl if statement not in rendered)
    assert "graph_foreign_uuid_gap" in {item.name for item in schema_objects(gap, (*without, *rendered))}
    assert not set(rendered) & set(CORE_DDL)
    for label in ("Document", "Fragment", "SpecNode"):
        with pytest.raises(ConformanceError) as raised:
            foreign_node_constraint(label)
        assert raised.value.code == "node_key_unconstrained"
