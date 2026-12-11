"""Markdown reading shared by the stages: numbered lines, fenced code, comments, ATX headings, the section tree.

Fragment ids and content hashes are derived from these rules and key stored caches: a change to them is a
breaking change (``tests/test_graph_markdown_pins.py``).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final

SLUG_PART_MAX_CHARS: Final = 48
EMPTY_PATH_SLUG: Final = "_"
EMPTY_PART_SLUG: Final = "section"

# An info string of only emphasis markers is no fence: docling writes italic inline code as "*```" / code / "```*".
FENCE_OPEN: Final = re.compile(r"^ {0,3}(`{3,}|~{3,})(?![`~]*[ \t]*[*_]+[ \t]*$)(.*)$")
FENCE_CLOSE: Final = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*$")
HEADING: Final = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))?[ \t]*$")
_CLOSING_HASHES: Final = re.compile(r"(?:^|[ \t]+)#+$")
_SLUG_SEPARATORS: Final = re.compile(r"[\W_]+")
_COMMENT_OPEN: Final = "<!--"
_COMMENT_CLOSE: Final = "-->"


def split_lines(markdown: str) -> list[str]:
    """The lines of a revision as numbered by the build (index ``i`` is line ``i + 1``)."""

    return [line.removesuffix("\r") for line in markdown.split("\n")]


def masked_lines(markdown: str) -> frozenset[int]:
    """Line numbers (1-based) of ``<!--...-->`` comment lines outside fenced code."""

    lines = split_lines(markdown)
    return comment_lines(lines, fences(lines))


def fences(lines: Sequence[str]) -> dict[int, tuple[int, int]]:
    """Line number -> (start, end) of the fenced code block holding it (delimiters included)."""

    blocks: list[tuple[int, int]] = []
    number = 1
    while number <= len(lines):
        match = FENCE_OPEN.match(lines[number - 1])
        if match is None or (match.group(1)[0] == "`" and "`" in match.group(2)):
            number += 1
            continue
        marker = match.group(1)
        close = len(lines)
        for candidate in range(number + 1, len(lines) + 1):
            closing = FENCE_CLOSE.match(lines[candidate - 1])
            if closing and closing.group(1)[0] == marker[0] and len(closing.group(1)) >= len(marker):
                close = candidate
                break
        blocks.append((number, close))
        number = close + 1
    return {line: block for block in blocks for line in range(block[0], block[1] + 1)}


def comment_lines(lines: Sequence[str], fence_of: Mapping[int, tuple[int, int]]) -> frozenset[int]:
    """Line numbers of whole-line ``<!--...-->`` comments outside the fenced lines ``fence_of``."""

    masked: set[int] = set()
    count = len(lines)
    number = 1
    while number <= count:
        line = lines[number - 1]
        body = line.lstrip()
        if number in fence_of or not body.startswith(_COMMENT_OPEN):
            number += 1
            continue
        close_line = number
        close_at = line.find(_COMMENT_CLOSE, len(line) - len(body) + len(_COMMENT_OPEN))
        while close_at == -1 and close_line < count:
            close_line += 1
            close_at = lines[close_line - 1].find(_COMMENT_CLOSE)
        if close_at == -1:
            break  # unclosed: no ``-->`` follows, so no later opening closes either
        tail_blank = not lines[close_line - 1][close_at + len(_COMMENT_CLOSE) :].strip()
        last = close_line if tail_blank else close_line - 1
        masked.update(masked_number for masked_number in range(number, last + 1) if masked_number not in fence_of)
        number = close_line + 1
    return frozenset(masked)


def headings(
    lines: Sequence[str], fence_of: Mapping[int, tuple[int, int]], masked: frozenset[int]
) -> dict[int, tuple[int, str]]:
    """Line number -> (level, text) of every ATX heading outside fenced code and comments."""

    found: dict[int, tuple[int, str]] = {}
    for number, line in enumerate(lines, start=1):
        if number in fence_of or number in masked:
            continue
        match = HEADING.match(line)
        if match:
            title = _CLOSING_HASHES.sub("", (match.group(2) or "").strip()).strip()
            found[number] = (len(match.group(1)), title)
    return found


# Heading tree


@dataclass
class Section:
    level: int
    path: tuple[str, ...]
    start: int
    end: int
    children: list[Section] = field(default_factory=list)

    @property
    def own_end(self) -> int:
        """Last line of the section's own text: the line before its first child's heading."""

        return self.children[0].start - 1 if self.children else self.end


def section_tree(heading_of: Mapping[int, tuple[int, str]], line_count: int) -> Section:
    """The sections of a document of ``line_count`` lines under a level-0 root, from its ``headings``."""

    root = Section(level=0, path=(), start=1, end=line_count)
    stack = [root]
    for number in sorted(heading_of):
        level, title = heading_of[number]
        while stack[-1].level >= level:
            closed = stack.pop()
            closed.end = number - 1
        parent = stack[-1]
        section = Section(level=level, path=(*parent.path, title), start=number, end=line_count)
        parent.children.append(section)
        stack.append(section)
    return root


def line_paths(root: Section, count: int) -> list[tuple[str, ...]]:
    """Heading path of every line (index = line number; index 0 unused)."""

    paths: list[tuple[str, ...]] = [()] * (count + 1)

    def visit(section: Section) -> None:
        for number in range(section.start, section.own_end + 1):
            paths[number] = section.path
        for child in section.children:
            visit(child)

    visit(root)
    return paths


def common_prefix(paths: Sequence[tuple[str, ...]]) -> tuple[str, ...]:
    """The longest heading path every one of ``paths`` starts with."""

    if not paths:
        return ()
    prefix = paths[0]
    for path in paths[1:]:
        size = 0
        while size < min(len(prefix), len(path)) and prefix[size] == path[size]:
            size += 1
        prefix = prefix[:size]
    return prefix


def path_slug(path: tuple[str, ...]) -> str:
    """The heading path as it appears in a fragment id: casefolded, dash-separated parts joined by ``/``."""

    if not path:
        return EMPTY_PATH_SLUG
    parts = []
    for part in path:
        slug = _SLUG_SEPARATORS.sub("-", part.casefold()).strip("-")[:SLUG_PART_MAX_CHARS].strip("-")
        parts.append(slug or EMPTY_PART_SLUG)
    return "/".join(parts)
