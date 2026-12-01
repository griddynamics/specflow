"""Graph-quality metrics of one build: how much of the corpus the graph holds and links, from the plan and the
conformed graph, with no model call (build.md "Graph quality").

- ``evidence_coverage``: the share of content lines (not blank, not a heading, a table rule or a code fence) that the
  evidence of some node covers. Evidence that is a whole fragment of more than ``WHOLE_FRAGMENT_LINES`` lines (a node
  grounded in no line) covers none.
- ``rule_lines_with_node``: of the lines that declare a rule (an id of the documents' own families or the ontology's
  at the start of the line or of a sentence in it, followed by its text: ``PAY-040 A refund ...``,
  ``... checkout. CHK-041 **Re-evaluation** ...``), the share some node's evidence covers.
- ``rule_mentions_resolved``: of the other ids of those families the text names, the share whose rule some line
  declares; the rest are dangling references.
- ``criteria_coverage``: the share of content lines in sections headed acceptance criteria, acceptance tests or test
  cases that node evidence covers; None without such sections.
- ``requirements_linked_to:<label>``: for each hub label of the ontology, the share of requirements (the owned spine
  sources) with a direct edge to a node of that label; None without requirements.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Final

from graph.build.models import FragmentRec, PlanArtifact, TargetGraph
from graph.build.prompts import requirement_labels
from graph.core.identity import LINE_LEAD, explicit_id_pattern, normalise_id
from graph.core.ontology import Ontology

WHOLE_FRAGMENT_LINES: Final = 3
_HEADING: Final = re.compile(r"^\s{0,3}#")
_TABLE_RULE: Final = re.compile(r"^\s*\|?[\s:|-]+\|?\s*$")
_FENCE: Final = re.compile(r"^\s*(```|~~~)")
_CRITERIA: Final = re.compile(r"\b(?:acceptance\s+(?:criteria|tests?)|test\s+cases)\b", re.IGNORECASE)

Line = tuple[str, int]
"""A fragment id and a source line number."""


def _content_lines(fragment: FragmentRec) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for index, text in enumerate(fragment.text.split("\n")):
        if text.strip() and not (_HEADING.match(text) or _TABLE_RULE.match(text) or _FENCE.match(text)):
            found.append((fragment.line_start + index, text))
    return found


def _covered(target: TargetGraph, fragments: dict[str, FragmentRec]) -> set[Line]:
    covered: set[Line] = set()
    for node in target.nodes:
        for item in node.evidence:
            fragment = fragments.get(item.fragment_id)
            if fragment is None:
                continue
            whole = item.line_start == fragment.line_start and item.line_end == fragment.line_end
            if whole and fragment.line_end - fragment.line_start + 1 > WHOLE_FRAGMENT_LINES:
                continue
            covered.update((item.fragment_id, line) for line in range(item.line_start, item.line_end + 1))
    return covered


def _share(part: int, whole: int) -> float | None:
    return round(part / whole, 4) if whole else None


def graph_quality(target: TargetGraph, plan: PlanArtifact, ontology: Ontology) -> dict[str, float | None]:
    """The graph-quality metrics of a build (module docstring), each a share in 0..1 or None when it has no base."""

    fragments = {fragment.fragment_id: fragment for fragment in plan.fragments if fragment.status == "active"}
    covered = _covered(target, fragments)
    families = ontology.with_local_id_families(plan.local_id_families).explicit_id_families
    ids = explicit_id_pattern(families)
    content = [(fragment, line, text) for fragment in fragments.values() for line, text in _content_lines(fragment)]
    rules: list[tuple[Line, str]] = []
    mentions: list[str] = []
    for fragment, line, text in content:
        lead = LINE_LEAD.sub("", text)
        for found in ids.finditer(lead) if ids is not None else ():
            rule = normalise_id(found[0])
            if _declares(lead, found.start(), found.end()):
                rules.append(((fragment.fragment_id, line), rule))
            else:
                mentions.append(rule)
    declared = {rule for _, rule in rules}
    criteria = [
        (fragment.fragment_id, line)
        for fragment, line, _ in content
        if fragment.heading_path and _CRITERIA.search(fragment.heading_path[-1])
    ]
    return {
        "evidence_coverage": _share(sum(1 for item in _lines(content) if item in covered), len(content)),
        "rule_lines_with_node": _share(sum(1 for line, _ in rules if line in covered), len(rules)),
        "rule_mentions_resolved": _share(sum(1 for rule in mentions if rule in declared), len(mentions)),
        "criteria_coverage": _share(sum(1 for line in criteria if line in covered), len(criteria)),
    } | _linked_to_hubs(target, ontology)


_SENTENCE_END: Final = re.compile(r"[.;:!?]\**\s+\**$")
_TEXT_AFTER: Final = re.compile(r"^\**\s*(?:\|\s*)?[*`(]*[A-Za-z]")
"""Text right after a declaring id: words, or the next cell of its table row (not a comma or "and" list)."""


def _declares(text: str, start: int, end: int) -> bool:
    """Whether the id at ``start:end`` of ``text`` (markup stripped from its start) declares a rule: it starts the line
    or a sentence, and text follows it."""

    before = text[:start]
    opens = not before.strip("* ") or _SENTENCE_END.search(before) is not None
    return opens and _TEXT_AFTER.match(text[end:]) is not None


def _lines(content: Iterable[tuple[FragmentRec, int, str]]) -> Iterable[Line]:
    return ((fragment.fragment_id, line) for fragment, line, _ in content)


def _linked_to_hubs(target: TargetGraph, ontology: Ontology) -> dict[str, float | None]:
    requirements = requirement_labels(ontology)
    labels = {node.identity_key: node.label for node in target.nodes}
    total = sum(1 for node in target.nodes if node.label in requirements)
    linked: dict[str, set[str]] = {label: set() for label in sorted(ontology.hub_labels)}
    for edge in target.edges:
        for key, other in ((edge.source_key, edge.target_key), (edge.target_key, edge.source_key)):
            hub = labels.get(other)
            if labels.get(key) in requirements and hub in linked:
                linked[hub].add(key)
    return {f"requirements_linked_to:{label}": _share(len(keys), total) for label, keys in linked.items()}
