"""The exported JSON Schemas under ``contracts/schemas/`` stay equal to the code they describe."""

from __future__ import annotations

import pytest

from contract_schemas_support import SCHEMA_DIR, generated, render


@pytest.mark.parametrize("name", sorted(generated()))
def test_the_committed_schema_matches_its_source(name: str) -> None:
    committed = (SCHEMA_DIR / name).read_text(encoding="utf-8")
    assert committed == render(generated()[name]), (
        f"contracts/schemas/{name} is stale: run `uv run python tests/contract_schemas_support.py`"
    )


def test_the_ontology_schema_types_every_section() -> None:
    sections = generated()["spec-ontology.schema.json"]["properties"]
    for section in ("corpus", "node_groups", "node_types", "edge_types", "spine", "inference"):
        assert "$ref" in str(sections[section]), section
