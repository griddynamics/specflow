"""Placeholders in angle brackets survive Markdown parsing (file_parsers.markdown_text)."""

from __future__ import annotations

from file_parsers.markdown_text import escape_placeholders


def test_placeholders_are_escaped_and_code_and_formatting_tags_are_kept() -> None:
    text = (
        "both -> \"Argument '<a>' cannot be combined with '<b>'\", see `<code>` and <id>.\n"
        "A <b>bold</b> word, a line<br>break and <https://example.com> stay.\n"
        "```\n"
        "<raw> in a fence\n"
        "```\n"
        "| No such object | \"Couldn't resolve to a node: <id>\" |\n"
    )

    escaped = escape_placeholders(text)

    assert "'&lt;a&gt;'" in escaped and "'&lt;b&gt;'" in escaped and "and &lt;id&gt;." in escaped
    assert "`<code>`" in escaped and "<b>bold</b>" in escaped and "line<br>break" in escaped
    assert "<https://example.com>" in escaped and "<raw> in a fence" in escaped
    assert "node: &lt;id&gt;" in escaped
    assert escape_placeholders("No brackets here.\n") == "No brackets here.\n"
