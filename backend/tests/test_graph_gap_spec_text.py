"""The specification text an investigator reads: the whole specification, or sections and the ones they cite
(docs/graph/gap/investigation.md "Specification text", "Context pack")."""

from __future__ import annotations

from gap_detection_support import MiniGraph
from graph.gap.steps.relevance import RelevanceOutcome, SectionRelevance
from graph.gap.steps.spec_text import SPEC_HEADER, section_parts, spec_text

RULE = "ORD-001 An order over the limit is rejected with the error of § 3.2."
ERROR = "ERR-001 A rejected request gets status 422 and the code `limit`."


def corpus() -> tuple[MiniGraph, str, str, str]:
    mini = MiniGraph()
    orders = mini.section("1 Orders", RULE, "ORD-002 Orders are shipped once paid.")
    errors = mini.section("3.2 Errors", ERROR, "See ERR-001 for every endpoint.", document="errors.md")
    sprint = mini.section("Sprint 4", "PROJ-12 Ship the order page.", document="plan.md")
    return mini, orders, errors, sprint


def test_the_whole_specification_shows_every_fragment_by_id_and_line_but_not_tracking_text() -> None:
    mini, orders, errors, sprint = corpus()
    snapshot = mini.snapshot()
    plan = snapshot.section_of_fragment[sprint]
    relevance = RelevanceOutcome({plan.ident: SectionRelevance(plan, "tracking", "rule")})

    shown = spec_text(snapshot, relevance, 20_000)

    assert shown is not None and shown.text.startswith(SPEC_HEADER)
    assert set(shown.fragment_ids) == {orders, errors}
    assert f"[fragment {orders}]" in shown.text and f"2: {RULE}" in shown.text
    assert "PROJ-12" not in shown.text
    assert spec_text(snapshot, relevance, 10) is None  # too large: the pack shows sections instead
    assert spec_text(snapshot, relevance, 0) is None


def test_a_section_brings_the_sections_it_cites_by_number_and_by_rule_id() -> None:
    mini, orders, errors, _ = corpus()
    snapshot = mini.snapshot()

    parts = section_parts(snapshot, [orders])

    assert [(part["role"], part["fragment_ids"]) for part in parts] == [("own", [orders]), ("cited", [errors])]
    assert ERROR in parts[1]["text"]
    by_rule = MiniGraph()
    asking = by_rule.section("Checkout", "A failed payment is handled as in ERR-001.")
    defining = by_rule.section("Failures", ERROR, document="errors.md")
    assert [part["fragment_ids"] for part in section_parts(by_rule.snapshot(), [asking])] == [[asking], [defining]]
