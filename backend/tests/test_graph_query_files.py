"""Offline tests of the query-file templates (graph.core.query_files): ``__NAME__`` tokens and
``/*__NAME__*/default/*__NAME__*/`` slots are filled by ``render_query``, and every ``.sql`` file of the PostgreSQL
store is a complete statement as it stands (a slot's default keeps it one).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Final

import pytest

from graph.core.errors import ConformanceError
from graph.core.query_files import fragment, render_query
from graph.stores.postgres.sqlfiles import ADAPTER_ROOT

SLOT_MARKER: Final = re.compile(r"/\*(__[A-Z][A-Z_]*__)\*/")


def query_files() -> list[Path]:
    return sorted((ADAPTER_ROOT / "queries").rglob("*.sql"))


def test_a_slot_is_replaced_whole_and_a_token_by_its_name() -> None:
    template = "SELECT /*__COLUMN__*/a/*__COLUMN__*/ FROM __TABLE__"

    assert render_query(template, column="b", table="t") == "SELECT b FROM t"
    assert render_query(template, column="a, b", table="t") == "SELECT a, b FROM t"


def test_a_slot_may_be_rendered_empty_and_span_several_clauses() -> None:
    template = "SELECT k FROM x/*__TAIL__*/ WHERE k = :k ORDER BY k/*__TAIL__*/"

    assert render_query(template, tail="") == "SELECT k FROM x"


def test_each_slot_of_a_name_is_filled() -> None:
    template = (
        "{/*__MIN_HOPS__*/1/*__MIN_HOPS__*/,/*__MAX_HOPS__*/3/*__MAX_HOPS__*/} {/*__MIN_HOPS__*/1/*__MIN_HOPS__*/}"
    )

    assert render_query(template, min_hops="2", max_hops="5") == "{2,5} {2}"


@pytest.mark.parametrize(
    ("template", "names"),
    [
        ("SELECT a FROM __TABLE__", {}),
        ("SELECT /*__COLUMN__*/a/*__COLUMN__*/ FROM t", {}),
        ("SELECT /*__COLUMN__*/a/*__COLUMN__*/ FROM t", {"table": "t"}),
    ],
)
def test_an_unfilled_slot_or_token_is_refused(template: str, names: dict[str, str]) -> None:
    with pytest.raises(ConformanceError) as raised:
        render_query(template, **names)
    assert raised.value.code == "query_template_unfilled"


def test_a_fragment_is_the_default_of_its_slot() -> None:
    template = "SELECT /*__COLUMN__*/a, b/*__COLUMN__*/ FROM t"

    assert fragment(template, "column") == "a, b"
    with pytest.raises(ConformanceError) as raised:
        fragment(template, "table")
    assert raised.value.code == "query_fragment_missing"


@pytest.mark.parametrize("path", query_files(), ids=lambda path: path.relative_to(ADAPTER_ROOT).as_posix())
def test_a_query_file_pairs_every_slot_marker(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    for token in set(SLOT_MARKER.findall(text)):
        assert text.count(f"/*{token}*/") % 2 == 0, f"{path.name}: unpaired slot marker {token}"
