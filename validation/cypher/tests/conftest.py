"""Shared fixtures: the example schema and the paths of the kit's examples and fixtures."""

from __future__ import annotations

from pathlib import Path

import pytest

from cypher_checks.schema import GraphSchema, load_schema

KIT = Path(__file__).resolve().parents[1]
EXAMPLES = KIT / "examples"
FIXTURES = Path(__file__).resolve().parent / "fixtures"


@pytest.fixture(scope="session")
def schema() -> GraphSchema:
    return load_schema(EXAMPLES / "schema.yaml")
