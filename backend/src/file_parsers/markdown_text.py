"""Markdown text prepared for the parser: placeholders in angle brackets kept as text.

A specification writes placeholders as ``<id>``, ``<Type>`` or ``'<a>'``. A Markdown parser reads those as inline
HTML and drops them, so "Argument '<a>' cannot be combined with '<b>'" became "Argument ' ' cannot be combined with
' '". ``escape_placeholders`` turns every bracketed word that is not an HTML formatting tag into an escaped entity,
outside code spans and fenced code blocks (which keep their text anyway), so the parser keeps it as text.
"""

from __future__ import annotations

import re
from typing import Final

KEPT_TAGS: Final = frozenset(
    {
        "b", "blockquote", "br", "center", "code", "del", "details", "div", "em", "hr", "i", "img", "ins", "kbd",
        "li", "mark", "ol", "p", "pre", "s", "small", "span", "strong", "sub", "summary", "sup", "table", "tbody",
        "td", "th", "thead", "tr", "u", "ul",
    }
)  # fmt: skip
"""HTML formatting tags a Markdown document may use on purpose; they stay HTML when closed on the same line."""
VOID_TAGS: Final = frozenset({"br", "hr", "img"})
"""Tags without a closing tag; they always stay HTML."""
_PLACEHOLDER: Final = re.compile(r"<([^<>\n/=\"'@:]{1,60})>")
_FENCE: Final = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
_CODE_SPAN: Final = re.compile(r"(`+)(?:.+?)\1")


def escape_placeholders(text: str) -> str:
    """``text`` with bracketed placeholders outside code escaped as ``&lt;…&gt;`` (module docstring)."""

    lines: list[str] = []
    fence: str | None = None
    for line in text.splitlines(keepends=True):
        opened = _FENCE.match(line)
        if fence is not None:
            if opened is not None and opened.group(1)[0] == fence[0] and len(opened.group(1)) >= len(fence):
                fence = None
            lines.append(line)
        elif opened is not None:
            fence = opened.group(1)
            lines.append(line)
        else:
            lines.append(_outside_code(line))
    return "".join(lines)


def _outside_code(line: str) -> str:
    parts, last = [], 0
    for span in _CODE_SPAN.finditer(line):
        parts.append(_escaped(line[last : span.start()], line))
        parts.append(span.group(0))
        last = span.end()
    parts.append(_escaped(line[last:], line))
    return "".join(parts)


def _escaped(text: str, line: str) -> str:
    """``text`` (a part of ``line`` outside code) with its placeholders escaped. A formatting tag stays HTML when it
    is a void tag (``<br>``) or its closing tag is on the same line; a bare ``<b>`` is a placeholder."""

    closing = line.casefold()

    def replace(found: re.Match[str]) -> str:
        name = found.group(1).strip().casefold()
        if name in VOID_TAGS or (name in KEPT_TAGS and f"</{name}>" in closing):
            return found.group(0)
        return f"&lt;{found.group(1)}&gt;"

    return _PLACEHOLDER.sub(replace, text)
