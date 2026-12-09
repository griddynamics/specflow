"""The ArcadeDB probe: the live graph tests' raw statements for an ArcadeDB 26.10 server.

Statements are written in Cypher against one database over Bolt (the probe owns its own driver; the code under
test uses ``probe.store``). Labels, relationship types and property names are inlined after ``identifier``
validation, values are always parameters. Schema objects and index dimensions are read over the HTTP admin API
(``SHOW INDEXES`` has no options for a vector index), the derived ``spec_key`` property the adapter keeps on
spec nodes is hidden from every read (it is the adapter's, not data), an index drop is SQL, and there is
nothing to wait for after an index create (it is synchronous). ``(group_id, spec_id)`` uniqueness is reported
as the logical unique object it realises.

The schema setup of a session creates the database ``GRAPH_STORE_NAME`` when it is missing. The probe notes
such a database (``before_session_schema``) and ``drop_session_databases`` drops it when the session ends
(``pytest_sessionfinish`` in ``conftest.py``): only a database this session created, never ``specflow``.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any, Final, Literal, override

import httpx

from graph.build.queries import REPAIR_SET_LABELS
from graph.core import connect
from graph.core.queries import Query
from graph.stores.arcadedb.admin import AdminClient, admin_url, check_database_name
from graph.stores.arcadedb.names import index_names
from graph.stores.arcadedb.schema import SPEC_KEY, SPEC_KEY_INDEX
from graph.stores.config import StoreConfig
from graph_probes.base import (
    VECTOR_PROPERTIES,
    EdgeSpec,
    GraphProbe,
    Match,
    NodeSpec,
    ProbeEdge,
    ProbeError,
    ProbeNode,
    SchemaObject,
    check_flat,
    identifier,
)

_LIBRARY_EDGE_KEY_INDEX: Final = "graph_edge_key_{}"
_FULLTEXT: Final = "FULL_TEXT"
_VECTOR: Final = "LSM_VECTOR"
BATCH: Final = 500

# One end of an edge, without its vector properties (they are large and no test reads them there).
_END: Final = (
    "{id: elementId(%(v)s), labels: labels(%(v)s), props: [k IN keys(%(v)s) WHERE NOT k IN $vectors | [k, %(v)s[k]]]}"
)

OUTSIDE_TEST_PROJECTS: Final = (
    "CALL () { MATCH (n) WHERE n.group_id IS NULL RETURN count(n) AS unscoped } "
    "CALL () { MATCH (s:SpecNode) WHERE s.group_id IS NULL OR NOT s.group_id STARTS WITH $prefix "
    "RETURN count(s) AS foreign_spec_nodes } "
    "CALL () { MATCH (d:Document) WHERE d.group_id IS NULL OR NOT d.group_id STARTS WITH $prefix "
    "RETURN count(d) AS foreign_documents } "
    "CALL () { MATCH (f:Fragment) WHERE f.group_id IS NULL OR NOT f.group_id STARTS WITH $prefix "
    "RETURN count(f) AS foreign_fragments } "
    "CALL () { MATCH (a)-[r]->(b) "
    "WHERE NOT (coalesce(a.group_id, '') STARTS WITH $prefix AND coalesce(b.group_id, '') STARTS WITH $prefix) "
    "RETURN count(r) AS foreign_relationships } "
    "RETURN unscoped, foreign_spec_nodes, foreign_documents, foreign_fragments, foreign_relationships"
)


def _where(variable: str, props: Mapping[str, Any], prefix: str) -> tuple[list[str], dict[str, Any]]:
    """Equality conditions on ``variable`` for ``props`` and the parameters they bind."""

    conditions: list[str] = []
    params: dict[str, Any] = {}
    for index, (name, value) in enumerate(props.items()):
        key = f"{prefix}{index}"
        conditions.append(f"{variable}.{identifier(name)} = ${key}")
        params[key] = value
    return conditions, params


def _node(row: Mapping[str, Any]) -> ProbeNode:
    return ProbeNode(id=row["id"], labels=tuple(sorted(row["labels"])), props=dict(row["props"]))


def _end(row: Mapping[str, Any]) -> ProbeNode:
    return ProbeNode(id=row["id"], labels=tuple(sorted(row["labels"])), props=dict(row["props"]))


#: Databases the tests never drop, whatever the registry says (the compose and deployment default).
PROTECTED_DATABASES: Final = frozenset({"specflow"})
# (Bolt URI, database) -> the config of a database the session found missing and its schema setup creates.
_CREATED: Final[dict[tuple[str, str], StoreConfig]] = {}


class _SessionAdmin(AdminClient):
    """The admin client with the one destructive call the test session needs (the adapter never drops)."""

    async def drop_database(self, name: str) -> None:
        await self._send("POST", "/api/v1/server", {"command": f"drop database {check_database_name(name)}"})


async def drop_session_databases(transport: httpx.AsyncBaseTransport | None = None) -> list[str]:
    """Drop the databases this session created (noted by ``before_session_schema``); return their names.

    A database that exists no more is skipped, one named in ``PROTECTED_DATABASES`` is never dropped."""

    dropped: list[str] = []
    for key, config in list(_CREATED.items()):
        name = key[1]
        del _CREATED[key]
        if name in PROTECTED_DATABASES:
            continue
        admin = _SessionAdmin(
            admin_url(config.uri, config.admin_uri), config.user, config.password, transport=transport
        )
        try:
            if await admin.database_exists(name):
                await admin.drop_database(name)
                dropped.append(name)
        finally:
            await admin.close()
    return dropped


def _visible(node: ProbeNode) -> ProbeNode:
    """``node`` without the adapter's derived ``spec_key``."""

    if SPEC_KEY not in node.props:
        return node
    return ProbeNode(node.id, node.labels, {k: v for k, v in node.props.items() if k != SPEC_KEY})


class ArcadeDbProbe(GraphProbe):
    backend = "arcadedb"

    def __init__(self, config: StoreConfig) -> None:
        super().__init__(config)
        self._driver = connect(config)
        self._admin = AdminClient(admin_url(config.uri, config.admin_uri), config.user, config.password)

    @override
    async def _close(self) -> None:
        await self._admin.close()
        await self._driver.close()

    async def run(self, text: str, /, **params: Any) -> list[dict[str, Any]]:
        result = await self._driver.execute_query(text, params, database_=self.database)
        return [dict(record) for record in result.records]

    @override
    async def before_session_schema(self) -> None:
        name = self.database
        key = (self.config.uri, name or "")
        if not name or name in PROTECTED_DATABASES or key in _CREATED:
            return
        if not await self._admin.database_exists(name):
            _CREATED[key] = self.config

    @override
    async def update_nodes(
        self,
        project_id: str,
        match: Match,
        props: Mapping[str, Any] | None = None,
        *,
        add_labels: Sequence[str] = (),
        remove_labels: Sequence[str] = (),
    ) -> int:
        """In place (``_update_nodes``), except that one label swapped for others (both lists given) goes through
        the library's label repair: in place it would move each record twice, which ArcadeDB refuses in one
        transaction."""

        if not (add_labels and remove_labels):
            return await self._update_nodes(
                project_id, match, props, add_labels=add_labels, remove_labels=remove_labels
            )
        if len(add_labels) != 1:
            raise ValueError("a label swap on ArcadeDB keeps one label")
        matched = await self.nodes(project_id, match.label, **match.props)
        if props:
            await self._update_nodes(project_id, match, props)
        rows = [
            {
                "id": node["uuid"],
                "label": add_labels[0],
                "remove": list(remove_labels),
                "label_disagreement": node.get("label_disagreement"),  # kept as it is
            }
            for node in matched
        ]
        if rows:
            async with self.store.executor().tx(project_id) as transaction:
                await transaction.run(REPAIR_SET_LABELS, rows=rows)
        return len(matched)

    # -- reads -------------------------------------------------------------------------------------

    @override
    async def nodes(self, project_id: str, label: str | None = None, **where: Any) -> list[ProbeNode]:
        return [_visible(node) for node in await self._nodes(project_id, label, **where)]

    @override
    async def edges(self, project_id: str, relation: str | None = None, **where: Any) -> list[ProbeEdge]:
        return [
            ProbeEdge(edge.id, edge.type, _visible(edge.source), _visible(edge.target), edge.props)
            for edge in await self._edges(project_id, relation, **where)
        ]

    async def _nodes(self, project_id: str, label: str | None = None, **where: Any) -> list[ProbeNode]:
        conditions, params = _where("n", where, "w")
        scope = f":{identifier(label)}" if label else ""
        clause = "".join(f" AND {condition}" for condition in conditions)
        rows = await self.run(
            f"MATCH (n{scope}) WHERE n.group_id = $p{clause} "
            "RETURN elementId(n) AS id, labels(n) AS labels, properties(n) AS props",
            p=project_id,
            **params,
        )
        return sorted((_node(row) for row in rows), key=lambda n: n.id)

    async def _edges(self, project_id: str, relation: str | None = None, **where: Any) -> list[ProbeEdge]:
        conditions, params = _where("r", where, "w")
        kind = f":{identifier(relation)}" if relation else ""
        clause = "".join(f" AND {condition}" for condition in conditions)
        rows = await self.run(
            f"MATCH (s)-[r{kind}]->(t) WHERE (s.group_id = $p OR t.group_id = $p OR r.group_id = $p){clause} "
            f"RETURN elementId(r) AS id, type(r) AS type, {_END % {'v': 's'}} AS s, {_END % {'v': 't'}} AS t, "
            "properties(r) AS props",
            p=project_id,
            vectors=list(VECTOR_PROPERTIES),
            **params,
        )
        return sorted(
            (ProbeEdge(row["id"], row["type"], _end(row["s"]), _end(row["t"]), dict(row["props"])) for row in rows),
            key=lambda e: e.id,
        )

    @override
    async def count_nodes(self, project_id: str) -> int:
        rows = await self.run("MATCH (n) WHERE n.group_id = $p RETURN count(n) AS n", p=project_id)
        return int(rows[0]["n"])

    # -- seeding and fault injection ---------------------------------------------------------------

    @override
    async def create_nodes(self, project_id: str, specs: Sequence[NodeSpec]) -> int:
        by_labels: dict[tuple[str, ...], list[dict[str, Any]]] = defaultdict(list)
        for spec in specs:
            check_flat(spec.props)
            by_labels[tuple(identifier(label) for label in spec.labels)].append({**spec.props, "group_id": project_id})
        created = 0
        for labels, rows in by_labels.items():
            text = ":".join(labels)
            for start in range(0, len(rows), BATCH):
                batch = rows[start : start + BATCH]
                result = await self.run(
                    f"UNWIND $rows AS row CREATE (n:{text}) SET n = row RETURN count(n) AS n", rows=batch
                )
                created += int(result[0]["n"])
        return created

    @staticmethod
    def _end_clause(variable: str, match: Match, key: str) -> tuple[str, str]:
        """The ``MATCH`` pattern and ``WHERE`` text of one edge end; the values are read from ``row``."""

        scope = f":{identifier(match.label)}" if match.label else ""
        conditions = [f"{variable}.group_id = $p"]
        conditions += [f"{variable}.{identifier(name)} = row.{key}_{index}" for index, name in enumerate(match.props)]
        return f"({variable}{scope})", " AND ".join(conditions)

    @override
    async def create_edges(self, project_id: str, specs: Sequence[EdgeSpec]) -> int:
        groups: dict[tuple[Any, ...], list[EdgeSpec]] = defaultdict(list)
        for spec in specs:
            check_flat(spec.props)
            shape = (
                identifier(spec.type),
                spec.source.label,
                tuple(spec.source.props),
                spec.target.label,
                tuple(spec.target.props),
            )
            groups[shape].append(spec)
        created = 0
        for (kind, _, _, _, _), members in groups.items():
            source_pattern, source_where = self._end_clause("s", members[0].source, "s")
            target_pattern, target_where = self._end_clause("t", members[0].target, "t")
            for start in range(0, len(members), BATCH):
                batch = members[start : start + BATCH]
                rows = []
                for spec in batch:
                    row: dict[str, Any] = {"props": dict(spec.props)}
                    row.update({f"s_{i}": v for i, v in enumerate(spec.source.props.values())})
                    row.update({f"t_{i}": v for i, v in enumerate(spec.target.props.values())})
                    rows.append(row)
                bad = await self.run(
                    "UNWIND $rows AS row "
                    f"CALL (row) {{ MATCH {source_pattern} WHERE {source_where} RETURN count(s) AS sources }} "
                    f"CALL (row) {{ MATCH {target_pattern} WHERE {target_where} RETURN count(t) AS targets }} "
                    "WITH row, sources, targets WHERE sources <> 1 OR targets <> 1 RETURN count(row) AS n",
                    p=project_id,
                    rows=rows,
                )
                if bad[0]["n"]:
                    raise ProbeError(f"{kind}: {bad[0]['n']} of {len(batch)} edges have an end that is not one node")
                result = await self.run(
                    f"UNWIND $rows AS row MATCH {source_pattern} WHERE {source_where} "
                    f"MATCH {target_pattern} WHERE {target_where} "
                    f"CREATE (s)-[r:{kind}]->(t) SET r = row.props RETURN count(r) AS n",
                    p=project_id,
                    rows=rows,
                )
                made = int(result[0]["n"])
                if made != len(batch):
                    raise ProbeError(f"{kind}: {len(batch)} edges asked for, {made} created (ends must match one node)")
                created += made
        return created

    async def _update_nodes(
        self,
        project_id: str,
        match: Match,
        props: Mapping[str, Any] | None = None,
        *,
        add_labels: Sequence[str] = (),
        remove_labels: Sequence[str] = (),
    ) -> int:
        check_flat(props or {})
        conditions, params = _where("n", match.props, "m")
        scope = f":{identifier(match.label)}" if match.label else ""
        clause = "".join(f" AND {condition}" for condition in conditions)
        text = f"MATCH (n{scope}) WHERE n.group_id = $p{clause}"
        if props:
            text += " SET n += $props"
        for label in add_labels:
            text += f" SET n:{identifier(label)}"
        for label in remove_labels:
            text += f" REMOVE n:{identifier(label)}"
        rows = await self.run(text + " RETURN count(n) AS n", p=project_id, props=dict(props or {}), **params)
        return int(rows[0]["n"])

    @override
    async def delete_nodes(self, project_id: str, match: Match) -> int:
        conditions, params = _where("n", match.props, "m")
        scope = f":{identifier(match.label)}" if match.label else ""
        clause = "".join(f" AND {condition}" for condition in conditions)
        rows = await self.run(
            f"MATCH (n{scope}) WHERE n.group_id = $p{clause} WITH n, count(n) AS c DETACH DELETE n RETURN sum(c) AS n",
            p=project_id,
            **params,
        )
        return int(rows[0]["n"] or 0)

    @override
    async def update_edges(self, edge_ids: Sequence[str], props: Mapping[str, Any]) -> int:
        check_flat(props)
        rows = await self.run(
            "MATCH ()-[r]->() WHERE elementId(r) IN $ids SET r += $props RETURN count(r) AS n",
            ids=list(edge_ids),
            props=dict(props),
        )
        return int(rows[0]["n"])

    @override
    async def delete_edges(self, edge_ids: Sequence[str]) -> int:
        rows = await self.run(
            "MATCH ()-[r]->() WHERE elementId(r) IN $ids WITH r, count(r) AS c DELETE r RETURN sum(c) AS n",
            ids=list(edge_ids),
        )
        return int(rows[0]["n"] or 0)

    # -- fault injection ---------------------------------------------------------------------------

    @override
    def failing_write_query(self, name: str) -> Query:
        # Two nodes with one key in one statement: the unique (group_id, uuid) index refuses the second.
        return Query.literal(
            name,
            "UNWIND $rows AS row WITH row WHERE $project_id IS NOT NULL "
            "CREATE (a:SpecNode {group_id: $project_id, uuid: '__duplicate__'}), "
            "(b:SpecNode {group_id: $project_id, uuid: '__duplicate__'}) RETURN 1 AS written, [] AS refs",
        )

    # -- schema ------------------------------------------------------------------------------------

    async def _types(self) -> list[dict[str, Any]]:
        return await self._admin.types(self.database or "specflow")

    @override
    async def schema_objects(self) -> list[SchemaObject]:
        objects: list[SchemaObject] = []
        for entry in await self._types():
            entity: Literal["node", "relationship"] = "relationship" if entry.get("type") == "edge" else "node"
            for index in entry.get("indexes", ()):
                properties = tuple(index.get("properties", ()))
                kind = index["type"]
                shape: tuple[str, Any, str | None]
                if kind == _VECTOR:
                    shape = (
                        "vector",
                        index.get("dimensions"),
                        str(index.get("scoring", "")).rsplit(":", 1)[-1].lower(),
                    )
                elif kind == _FULLTEXT:
                    shape = ("fulltext", None, None)
                elif index.get("unique"):
                    shape = ("unique", None, None)
                else:
                    shape = ("range", None, None)
                name = index["name"]
                if properties == (SPEC_KEY,):  # the logical (group_id, spec_id) uniqueness
                    name, properties = SPEC_KEY_INDEX, ("group_id", "spec_id")
                objects.append(
                    SchemaObject(
                        name=name,
                        kind=shape[0],
                        entity=entity,
                        label=entry["name"],
                        properties=properties,
                        online=True,  # an index is usable when its create returns
                        dimensions=int(shape[1]) if shape[1] is not None else None,
                        similarity=shape[2],
                    )
                )
        return objects

    @override
    async def drop_edge_key_index(self, relation: str) -> str | None:
        name = _LIBRARY_EDGE_KEY_INDEX.format(identifier(relation).lower())
        if not [o for o in await self.schema_objects() if o.name == name]:
            return None
        await self._admin.sql(self.database or "specflow", f"DROP INDEX `{name}`")
        return name

    @override
    async def vector_index_dimension(self, name: str) -> int | None:
        wanted = index_names().get(name, name)
        for entry in await self._types():
            for index in entry.get("indexes", ()):
                if index["name"] == wanted and index.get("dimensions") is not None:
                    return int(index["dimensions"])
        return None

    @override
    async def await_indexes(self, timeout_s: float = 60.0) -> None:
        del timeout_s  # index builds are synchronous: nothing to wait for

    @override
    async def server_edition(self) -> str:
        return "arcadedb"

    # -- cleanup and isolation ---------------------------------------------------------------------

    @override
    async def delete_projects(self, project_ids: Sequence[str]) -> int:
        ids = list(project_ids)
        await self.run("MATCH (n) WHERE n.group_id IN $ids DETACH DELETE n", ids=ids)
        rows = await self.run("MATCH (n) WHERE n.group_id IN $ids RETURN count(n) AS n", ids=ids)
        return int(rows[0]["n"])

    @override
    async def outside_counts(self, prefix: str) -> dict[str, int]:
        rows = await self.run(OUTSIDE_TEST_PROJECTS, prefix=prefix)
        return {key: int(value) for key, value in rows[0].items()}
