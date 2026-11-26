"""The read menu of one investigation: ``GraphSiteReads`` (docs/graph/gap/investigation.md "Read menu"; FR-GINV-03).

Each read maps to one core ``GraphReader`` call, bound to the project the run belongs to: no read takes a project id
from its caller, and the model never sees one. A read naming an id that does not resolve, or a read the store
refuses, returns an empty result with the reason (never an error to the model). Each result is cut to
``READ_TOKENS`` tokens. Reads never write.

The reads remember every spec id and fragment id they showed (``shown_spec_ids``, ``shown_fragment_ids``): the
check of the site drops any id a report names that neither the context pack nor a read showed ("No new ids").
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any, Final, Literal

from pydantic import BaseModel

from graph.core.errors import GraphError
from graph.core.llm.gateway import estimate_tokens
from graph.gap.models import ReadResult
from logger.logger import WARNING, get_logger, log_event

logger = get_logger(__name__)

READ_TOKENS: Final = 2000
TRACE_MAX_DEPTH: Final = 3
SIMILAR_MAX: Final = 10
PATH_MAX_HOPS: Final = 4
SEARCH_LIMIT: Final = 10
UNKNOWN_ID: Final = "unknown_id"
UNKNOWN_RELATION: Final = "unknown_relation"
EMPTY_ARGUMENT: Final = "empty_argument"
READ_NAMES: Final = (
    "node",
    "evidence",
    "neighbours",
    "trace",
    "paths",
    "similar",
    "find_nodes",
    "find_fragments",
    "section",
)
_ID_KEYS: Final = frozenset({"spec_id", "source", "target", "parent", "like"})


def _plain(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json", exclude_none=True, exclude_defaults=True)
    return value


def cut_items(
    items: Iterable[Mapping[str, Any]], budget: int = READ_TOKENS
) -> tuple[tuple[Mapping[str, Any], ...], bool]:
    """The items that fit in ``budget`` tokens (as compact JSON), in order, and whether any was left out. A first item
    alone over the budget is kept with its longest text cut to fit, so a read never comes back empty for size."""

    kept: list[Mapping[str, Any]] = []
    used = 0
    for item in items:
        cost = _cost(item)
        if used + cost > budget:
            if not kept:
                kept.append(_shortened(item, budget))
            return tuple(kept), True
        kept.append(item)
        used += cost
    return tuple(kept), False


def _cost(item: Mapping[str, Any]) -> int:
    return estimate_tokens(json.dumps(item, ensure_ascii=False, separators=(",", ":"), default=str))


def _shortened(item: Mapping[str, Any], budget: int) -> Mapping[str, Any]:
    """``item`` with its longest string value cut (at a line end where possible) until it fits ``budget``."""

    texts = [(key, value) for key, value in item.items() if isinstance(value, str)]
    if not texts:
        return item
    key, text = max(texts, key=lambda pair: len(pair[1]))
    over = _cost(item) - budget
    keep = max(0, len(text) - over * 4 - 16)
    cut = text[:keep]
    line_end = cut.rfind("\n")
    return {**item, key: (cut[:line_end] if line_end > keep // 2 else cut) + " …"}


def _collect(value: Any, spec_ids: set[str], fragment_ids: set[str]) -> None:
    """Every spec id and fragment id a read result shows (nested dicts and lists)."""

    if isinstance(value, Mapping):
        for key, item in value.items():
            if key in _ID_KEYS and isinstance(item, str):
                spec_ids.add(item)
            elif key == "fragment_id" and isinstance(item, str):
                fragment_ids.add(item)
            elif key == "source_fragment_ids" and isinstance(item, list | tuple):
                fragment_ids.update(str(entry) for entry in item)
            else:
                _collect(item, spec_ids, fragment_ids)
    elif isinstance(value, list | tuple):
        for item in value:
            _collect(item, spec_ids, fragment_ids)


class GraphSiteReads:
    """``SiteReads`` over a core ``GraphReader`` for one project (module docstring)."""

    def __init__(self, reader: Any, project_id: str, *, run_id: str = "") -> None:
        self._reader = reader
        self._project_id = project_id
        self._run_id = run_id
        self.shown_spec_ids: set[str] = set()
        self.shown_fragment_ids: set[str] = set()

    def show(self, *, spec_ids: Iterable[str] = (), fragment_ids: Iterable[str] = ()) -> None:
        """Mark ids as shown to the investigator (the context pack calls this)."""

        self.shown_spec_ids.update(spec_ids)
        self.shown_fragment_ids.update(fragment_ids)

    async def _read(self, read: str, call: Callable[[], Any]) -> ReadResult:
        try:
            found = await call()
        except GraphError as error:
            log_event(logger, WARNING, "graph.gap.read.failed", run_id=self._run_id, read=read, code=error.code)
            return ReadResult(read=read, reason=error.code or "read_failed")
        if found is None:
            return ReadResult(read=read, reason=UNKNOWN_ID)
        raw = found if isinstance(found, list | tuple) else [found]
        items, truncated = cut_items([_plain(item) for item in raw])
        _collect(items, self.shown_spec_ids, self.shown_fragment_ids)
        return ReadResult(read=read, items=items, truncated=truncated)

    async def node(self, spec_id: str) -> ReadResult:
        return await self._read("node", lambda: self._reader.node(self._project_id, spec_id))

    async def evidence(self, spec_id: str) -> ReadResult:
        return await self._read("evidence", lambda: self._reader.evidence(self._project_id, spec_id, context_lines=2))

    async def neighbours(self, spec_id: str, relations: Sequence[str] = ()) -> ReadResult:
        """The node's domain edges, of ``relations`` (any case) when given; a relation name the graph does not know
        reads every relation instead of failing the read."""

        names = [name.strip().upper() for name in relations if name.strip()]
        known = getattr(self._reader, "domain_relations", None)
        if known is not None:
            names = [name for name in names if name in known]

        async def call() -> Any:
            if await self._reader.node(self._project_id, spec_id) is None:
                return None
            try:
                return await self._reader.neighbours(self._project_id, spec_id, names or None)
            except GraphError as error:
                if error.code != UNKNOWN_RELATION:
                    raise
                return await self._reader.neighbours(self._project_id, spec_id, None)

        return await self._read("neighbours", call)

    async def trace(self, spec_id: str, direction: Literal["based_on", "affects"], depth: int) -> ReadResult:
        async def call() -> Any:
            result = await self._reader.trace(
                self._project_id, [spec_id], direction=direction, depth=max(1, min(depth, TRACE_MAX_DEPTH))
            )
            return None if spec_id in result.unknown else list(result.nodes)

        return await self._read("trace", call)

    async def paths(self, source: str, target: str) -> ReadResult:
        return await self._read(
            "paths", lambda: self._reader.paths(self._project_id, source, target, max_hops=PATH_MAX_HOPS)
        )

    async def similar(self, query: str, limit: int) -> ReadResult:
        """Near statements of a spec id (stored vectors); a text that names no node is searched as words."""

        wanted = max(1, min(limit, SIMILAR_MAX))
        if not query.strip():
            return ReadResult(read="similar", reason=EMPTY_ARGUMENT)

        async def call() -> Any:
            if await self._reader.node(self._project_id, query) is not None:
                return list((await self._reader.similar(self._project_id, [query], limit=wanted)).items)
            return await self._reader.find_nodes(self._project_id, query, limit=wanted)

        return await self._read("similar", call)

    async def find_nodes(self, words: str, labels: Sequence[str] = ()) -> ReadResult:
        """Nodes matching the words (of ``labels`` when given); with labels and no words, the nodes of those labels
        by name."""

        if not words.strip():
            if not labels:
                return ReadResult(read="find_nodes", reason=EMPTY_ARGUMENT)

            async def listed() -> Any:
                found = await self._reader.nodes(self._project_id, list(labels))
                return [{"spec_id": node.spec_id, "label": node.label, "name": node.name} for node in found]

            return await self._read("find_nodes", listed)
        return await self._read(
            "find_nodes",
            lambda: self._reader.find_nodes(self._project_id, words, list(labels) or None, limit=SEARCH_LIMIT),
        )

    async def section(self, ident: str) -> ReadResult:
        """The whole text of a section, with its line numbers: the fragment ``ident`` names, or the fragments that
        hold the evidence of the spec node ``ident`` names."""

        if not ident.strip():
            return ReadResult(read="section", reason=EMPTY_ARGUMENT)

        async def call() -> Any:
            fragments = {item.fragment_id: item for item in await self._reader.fragments(self._project_id)}
            wanted = [ident] if ident in fragments else []
            if not wanted:
                evidence = await self._reader.evidence(self._project_id, ident, context_lines=0)
                if evidence is None:
                    return None
                wanted = list(dict.fromkeys(item.fragment_id for item in evidence if item.fragment_id in fragments))
            return [section_item(fragments[fragment_id]) for fragment_id in wanted] or None

        return await self._read("section", call)

    async def find_fragments(self, words: str) -> ReadResult:
        if not words.strip():
            return ReadResult(read="find_fragments", reason=EMPTY_ARGUMENT)
        return await self._read(
            "find_fragments", lambda: self._reader.find_fragments(self._project_id, words, limit=SEARCH_LIMIT)
        )


def section_item(fragment: Any) -> dict[str, Any]:
    """A fragment as a read item: its id, heading and text with each line's number."""

    start = fragment.line_start
    lines = fragment.text.splitlines()
    numbered = "\n".join(
        f"{start + offset if start is not None else '-'}: {line}" for offset, line in enumerate(lines)
    )
    heading = fragment.heading_path
    return {
        "fragment_id": fragment.fragment_id,
        "heading": " > ".join(heading) if isinstance(heading, tuple | list) else (heading or ""),
        "text": numbered,
    }
