"""Slot filling of the query files: the ``.sql`` files of the PostgreSQL store (``graph/stores/postgres/queries/``)
hold the pieces a renderer puts together as ``/*__<NAME>__*/default/*__<NAME>__*/`` slots and ``__<NAME>__`` tokens."""

from __future__ import annotations

import re
from typing import Final

from graph.core.errors import ConformanceError

_UNFILLED_TOKEN: Final = re.compile(r"__[A-Z][A-Z_]*__")
_SLOT: Final = re.compile(r"/\*__(?P<name>[A-Z][A-Z_]*)__\*/.*?/\*__(?P=name)__\*/", re.DOTALL)


def fragment(template: str, name: str) -> str:
    """The default text of the slot ``name`` of ``template``: a fragment file holds the pieces a renderer puts
    together (an arrow, a separator, one hop of a path) as the defaults of its slots, so no query text is written
    in code. Raises ``ConformanceError("query_fragment_missing")`` when the file has no such slot."""

    marker = f"/*__{name.upper()}__*/"
    start = template.find(marker)
    end = template.find(marker, start + len(marker)) if start >= 0 else -1
    if start < 0 or end < 0:
        raise ConformanceError("query_fragment_missing", fragment=name)
    return template[start + len(marker) : end]


def render_query(template: str, **names: str) -> str:
    """``template`` with each ``/*__<NAME>__*/default/*__<NAME>__*/`` slot, then each ``__<NAME>__``
    token, replaced by the (already validated) value; a slot or token left unfilled raises
    ``ConformanceError("query_template_unfilled")``."""

    values = {key.upper(): value for key, value in names.items()}

    def fill(slot: re.Match[str]) -> str:
        return values.get(slot["name"], slot[0])

    text = _SLOT.sub(fill, template)
    for key, value in names.items():
        text = text.replace(f"__{key.upper()}__", value)
    if _UNFILLED_TOKEN.search(text) is not None:
        raise ConformanceError("query_template_unfilled")
    return text
