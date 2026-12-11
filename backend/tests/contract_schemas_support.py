"""Builders of the JSON Schemas under ``contracts/schemas/`` exported from code. No tests here.

``spec-ontology`` comes from ``graph.core.ontology.model``; ``test_contract_schemas`` keeps the committed file
equal. Regenerate:
``uv run python tests/contract_schemas_support.py``."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any, Final

from pydantic import ConfigDict, Field

from graph.core.ontology.model import (
    CorpusDef,
    EdgeTypeDef,
    FileHeaderDef,
    InferenceDef,
    NodeGroupDef,
    NodeTypeDef,
    SpineDef,
)

SCHEMA_DIR: Final = Path(__file__).resolve().parents[1] / "contracts" / "schemas"
DIALECT: Final = "https://json-schema.org/draft/2020-12/schema"
ID_BASE: Final = "https://specflow.local/contracts/schemas/"
ONTOLOGY_SCHEMA: Final = "spec-ontology.schema.json"

VocabularyList = Annotated[list[str], Field(min_length=1, json_schema_extra={"uniqueItems": True})]
VocabularyMap = Annotated[dict[str, str], Field(min_length=1)]


class OntologyFile(FileHeaderDef):
    """One ontology file with every section typed by the model the loader validates its entries with."""

    model_config = ConfigDict(title="Ontology file")

    corpus: CorpusDef | None = None
    vocabularies: dict[str, VocabularyList | VocabularyMap] = Field(default_factory=dict)
    node_groups: dict[str, NodeGroupDef] = Field(default_factory=dict)
    node_types: dict[str, NodeTypeDef] = Field(default_factory=dict)
    edge_types: dict[str, EdgeTypeDef] = Field(default_factory=dict)
    spine: SpineDef | None = None
    inference: InferenceDef | None = None


def ontology_schema() -> dict[str, Any]:
    """The JSON Schema of one ontology YAML file (docs/graph/ontology.md "Format")."""

    body = OntologyFile.model_json_schema(by_alias=True)
    return {"$schema": DIALECT, "$id": ID_BASE + ONTOLOGY_SCHEMA, **body}


def generated() -> dict[str, dict[str, Any]]:
    """File name -> schema of every generated schema."""

    return {ONTOLOGY_SCHEMA: ontology_schema()}


def render(schema: dict[str, Any]) -> str:
    """The committed text of a schema: two-space indent, trailing newline."""

    return json.dumps(schema, indent=2, ensure_ascii=False) + "\n"


def write_schemas() -> None:
    for name, schema in generated().items():
        (SCHEMA_DIR / name).write_text(render(schema), encoding="utf-8")


if __name__ == "__main__":
    write_schemas()
