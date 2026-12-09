"""Cypher schema objects: the ``graph_*`` constraints and indexes of docs/graph/data-model.md.

The objects are defined in the static DDL files under ``graph/core/ddl/`` (``CORE_DDL``), one
idempotent statement per object. ``schema_objects`` parses each statement into a ``SchemaObject`` and
checks that the DDL covers the ontology it runs with: the core keys and search indexes, a
``(group_id, edge_key)`` range index per declared relation and a ``(group_id, uuid)`` uniqueness
constraint per foreign label. The ontology never renders a statement; a gap fails loudly with
``ConfigurationError("schema_ddl_incomplete")``.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from functools import cache
from typing import Final, Literal

from graph.core.errors import ConfigurationError, ConformanceError
from graph.core.ontology import Ontology
from graph.core.queries import (
    CORE_DDL,
    EMBEDDING,
    FOREIGN_KEY,
    NAME_EMBEDDING,
    SAFE_NAME,
    SPEC_NODE,
    DdlStatement,
    Query,
    ddl_query,
    submodule_ddl,
)
from graph.core.store import (
    FRAGMENT_TEXT_INDEX,
    SPEC_NODE_EMBEDDING_INDEX,
    SPEC_NODE_TEXT_INDEX,
    foreign_labels,
)

DOCUMENT: Final = "Document"
FRAGMENT: Final = "Fragment"
GROUP_KEY: Final = "group_id"
EDGE_KEY: Final = "edge_key"

ObjectKind = Literal["unique", "range", "vector", "fulltext"]
EntityType = Literal["NODE", "RELATIONSHIP"]


@dataclass(frozen=True)
class SchemaObject:
    """One constraint or index the data model needs; ``statement`` is its DDL statement."""

    name: str
    kind: ObjectKind
    entity: EntityType
    label: str
    properties: tuple[str, ...]
    statement: str = ""

    def query(self) -> Query:
        """The DDL statement that creates this object (``ConformanceError`` for one without DDL)."""

        if not self.statement:
            raise ConformanceError("schema_object_without_ddl", name=self.name)
        return ddl_query(DdlStatement(self.name, self.statement))


# The statement forms of the DDL files. Each statement must match one form in full: a ``graph_*``
# name, ``IF NOT EXISTS``, one node or relationship pattern and its property list. A vector index
# takes its dimension from the parameter ``$dimension`` and uses cosine similarity.
_IDENT: Final = r"[A-Za-z][A-Za-z0-9_]{0,63}"
_NODE_TARGET: Final = rf"\((?P<var>[a-z]\w*):(?P<label>{_IDENT})\)"
_RELATIONSHIP_TARGET: Final = rf"\(\)-\[(?P<var>[a-z]\w*):(?P<label>{_IDENT})\]-\(\)"
_PROPERTY_LIST: Final = r"(?P<properties>[^()\[\]]+)"
_VECTOR_OPTIONS: Final = (
    r"OPTIONS\s+\{indexConfig:\s*\{`vector\.dimensions`:\s*\$dimension,"
    r"\s*`vector\.similarity_function`:\s*'cosine'\}\}"
)


def _form(verb: str, target: str, tail: str) -> re.Pattern[str]:
    return re.compile(rf"CREATE\s+{verb}\s+(?P<name>graph_[a-z0-9_]+)\s+IF\s+NOT\s+EXISTS\s+FOR\s+{target}\s+{tail}")


_FORMS: Final[tuple[tuple[ObjectKind, EntityType, re.Pattern[str]], ...]] = (
    ("unique", "NODE", _form("CONSTRAINT", _NODE_TARGET, rf"REQUIRE\s+\({_PROPERTY_LIST}\)\s+IS\s+UNIQUE")),
    ("range", "NODE", _form(r"(?:RANGE\s+)?INDEX", _NODE_TARGET, rf"ON\s+\({_PROPERTY_LIST}\)")),
    ("range", "RELATIONSHIP", _form(r"(?:RANGE\s+)?INDEX", _RELATIONSHIP_TARGET, rf"ON\s+\({_PROPERTY_LIST}\)")),
    ("vector", "NODE", _form(r"VECTOR\s+INDEX", _NODE_TARGET, rf"ON\s+\({_PROPERTY_LIST}\)\s+{_VECTOR_OPTIONS}")),
    ("fulltext", "NODE", _form(r"FULLTEXT\s+INDEX", _NODE_TARGET, rf"ON\s+EACH\s+\[{_PROPERTY_LIST}\]")),
)

# What the DDL must define whatever the ontology: the keys owned writes MERGE on, the identity-key
# index, the search vectors and fulltext texts, as (kind, entity, label, properties).
_CORE_OBJECTS: Final = (
    ("unique", "NODE", SPEC_NODE, (GROUP_KEY, "spec_id")),
    ("unique", "NODE", SPEC_NODE, (GROUP_KEY, "uuid")),
    ("unique", "NODE", DOCUMENT, (GROUP_KEY, "document_id")),
    ("unique", "NODE", FRAGMENT, (GROUP_KEY, "fragment_id")),
    ("range", "NODE", SPEC_NODE, (GROUP_KEY, "identity_key")),
    ("vector", "NODE", SPEC_NODE, (EMBEDDING,)),
    ("vector", "NODE", SPEC_NODE, (NAME_EMBEDDING,)),
    ("fulltext", "NODE", SPEC_NODE, ("name", "statement_text")),
    ("fulltext", "NODE", FRAGMENT, ("text",)),
)
# The indexes the reader names in its searches.
_SEARCH_INDEXES: Final = (SPEC_NODE_EMBEDDING_INDEX, SPEC_NODE_TEXT_INDEX, FRAGMENT_TEXT_INDEX)


def parse_ddl_statement(statement: str, *, position: int = 0) -> SchemaObject:
    """The ``SchemaObject`` one DDL statement creates; ``ConfigurationError("schema_ddl_unrecognised")``
    names the ``position`` of a statement that matches no known form."""

    for kind, entity, form in _FORMS:
        found = form.fullmatch(statement)
        if found is None:
            continue
        properties = _ddl_properties(found["var"], found["properties"])
        if properties and (kind != "vector" or len(properties) == 1):
            return SchemaObject(found["name"], kind, entity, found["label"], properties, statement)
    raise ConfigurationError("schema_ddl_unrecognised", position=position)


def _ddl_properties(var: str, listed: str) -> tuple[str, ...]:
    """The property names of ``var.a, var.b``; empty when an entry is not ``var.<safe name>``."""

    names: list[str] = []
    for entry in listed.split(","):
        owner, dot, name = entry.strip().partition(".")
        if owner != var or not dot or SAFE_NAME.fullmatch(name) is None:
            return ()
        names.append(name)
    return tuple(names)


@cache
def _ddl_objects(statements: tuple[str, ...]) -> tuple[SchemaObject, ...]:
    objects = tuple(parse_ddl_statement(text, position=index) for index, text in enumerate(statements))
    seen: set[str] = set()
    for item in objects:
        if item.name in seen:
            raise ConfigurationError("schema_ddl_duplicate_name", name=item.name)
        seen.add(item.name)
    return objects


def schema_objects(ontology: Ontology, ddl: Sequence[str] | None = None) -> tuple[SchemaObject, ...]:
    """Every ``graph_*`` object of data-model.md "Constraints and indexes", in DDL order.

    ``ddl`` None reads the shipped DDL files (``CORE_DDL``) and every installed submodule's
    ``ddl/*.cypher`` (``submodule_ddl``); a sequence of statements (tests) replaces them. The DDL must define
    the core objects, a ``(group_id, edge_key)`` range index for every declared relation (owned writes of any
    owner find a relationship by its key with an index seek) and a ``(group_id, uuid)`` uniqueness constraint for
    every foreign label (a declared label of another owner than build, from a submodule ontology file;
    the key its owned upsert MERGEs on). A missing one raises ``ConfigurationError("schema_ddl_incomplete")``.
    """

    objects = _ddl_objects(tuple((*CORE_DDL, *submodule_ddl()) if ddl is None else ddl))
    defined = {(item.kind, item.entity, item.label, item.properties) for item in objects}
    required = [
        *_CORE_OBJECTS,
        *(("range", "RELATIONSHIP", relation, (GROUP_KEY, EDGE_KEY)) for relation in sorted(ontology.relations)),
        *(("unique", "NODE", label, (GROUP_KEY, FOREIGN_KEY)) for label in foreign_labels(ontology)),
    ]
    missing = [item for item in required if item not in defined]
    if missing:
        kind, entity, label, properties = missing[0]
        raise ConfigurationError(
            "schema_ddl_incomplete",
            missing=len(missing),
            kind=kind,
            entity=entity,
            label=label,
            properties=", ".join(properties),
        )
    names = {item.name for item in objects}
    for name in _SEARCH_INDEXES:
        if name not in names:
            raise ConfigurationError("schema_ddl_incomplete", missing=1, name=name)
    return objects
