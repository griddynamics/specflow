"""Pins of the Markdown reading the build keys its caches on.

``fixtures/graph/markdown_pins.json`` holds, for every Markdown fixture and the awkward documents below, the
line split, masked lines, first heading, section tree and fragments (ids, heading paths, line ranges, content
hashes) as the build produced them when the pins were recorded. Fragment ids and content hashes key stored
extraction caches, so any difference here is a breaking change, not a test to update.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from graph.build.corpus import first_heading, segment
from graph.build.options import BuildOptions, FragmentTokens
from graph.build.ports import CorpusRevision
from graph.core.markdown import (
    Section,
    comment_lines,
    fences,
    headings,
    masked_lines,
    section_tree,
    split_lines,
)

FIXTURES = Path(__file__).parent / "fixtures"
PINS = FIXTURES / "graph" / "markdown_pins.json"

OPTIONS = {
    "default": BuildOptions(),
    "small": BuildOptions(fragment_tokens=FragmentTokens(min=10, target=60, max=120)),
    "tiny": BuildOptions(fragment_tokens=FragmentTokens(min=1, target=1, max=1)),
}

SYNTHETIC = {
    "nested-fences": (
        "# Code\n\nIntro text.\n\n````md\n```js\n# not a heading\n```\n<!-- not a comment -->\n````\n\n"
        "## After\n\n~~~\n```\n# still code\n~~~~\n\n```js`x\n# heading after a bogus fence\n\n"
        "*```\ncode in italics\n```*\n\n### Deep ###\n\n    ```\n    # indented, no fence\n\n```\n# unclosed\n"
    ),
    "comments": (
        "<!-- source-page: 1 -->\n# Title\n\n<!-- one\ntwo\n# hidden heading\nthree -->\nbody\n\n"
        "<!-- a --> kept text\n<!-- open\nclose --> tail\n\n```\n<!-- in code\n```\nend -->\n\n## Same\n\nx\n\n"
        "## Same\n\nx\n\n  <!-- indented -->\n#\n\n#Not a heading\n\n## Trailing ## #\n\n<!-- never closed\n# gone?\n"
    ),
    "crlf": (
        "﻿# Windows\r\n\r\nLine one\r\nLine\rtwo\r\n<!-- c -->\r\n## Sub été / 4.2 _x_\r\n\r\n"
        "```\r\n# in fence\r\n```\r\ntext\r\n\r\n###### Six\r\n####### seven\r\n"
    ),
}


def documents() -> dict[str, str]:
    found = {
        path.relative_to(FIXTURES).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(FIXTURES.rglob("*.md"))
    }
    return {**found, **{f"synthetic/{name}": markdown for name, markdown in SYNTHETIC.items()}}


def tree(section: Section) -> list[Any]:
    return [
        section.level,
        list(section.path),
        section.start,
        section.end,
        section.own_end,
        [tree(child) for child in section.children],
    ]


def record(name: str, markdown: str) -> dict[str, Any]:
    lines = split_lines(markdown)
    fence_of = fences(lines)
    revision = CorpusRevision(lineage_id=name, revision_id="r", version=1, path=name, title=name, markdown=markdown)
    return {
        "lines": hashlib.sha256(json.dumps(lines).encode("utf-8")).hexdigest(),
        "line_count": len(lines),
        "masked": sorted(masked_lines(markdown)),
        "first_heading": first_heading(markdown),
        "tree": tree(section_tree(headings(lines, fence_of, comment_lines(lines, fence_of)), len(lines))),
        "fragments": {
            key: [
                [
                    fragment.fragment_id,
                    list(fragment.heading_path),
                    fragment.line_start,
                    fragment.line_end,
                    fragment.content_hash,
                    fragment.tokens,
                ]
                for fragment in segment(revision, options)
            ]
            for key, options in OPTIONS.items()
        },
    }


PINNED: dict[str, Any] = json.loads(PINS.read_text(encoding="utf-8"))


def test_every_document_is_pinned() -> None:
    assert sorted(PINNED) == sorted(documents())


@pytest.mark.parametrize("name", sorted(documents()))
def test_markdown_reading_matches_the_pins(name: str) -> None:
    assert record(name, documents()[name]) == PINNED[name]
