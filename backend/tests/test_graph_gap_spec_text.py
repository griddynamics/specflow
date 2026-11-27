"""The specification text an investigator reads: the whole specification, or sections and the ones they cite
(docs/graph/gap/investigation.md "Specification text", "Context pack")."""

from __future__ import annotations

from gap_detection_support import MiniGraph
from graph.gap.steps.relevance import RelevanceOutcome, SectionRelevance
from graph.gap.steps.spec_text import (
    CONVENTIONS_HEADER,
    SPEC_HEADER,
    conventions_text,
    linked_parts,
    section_parts,
    spec_text,
)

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


def test_a_section_number_resolves_in_the_citing_document_or_the_one_its_document_number_names() -> None:
    mini = MiniGraph()
    asking = mini.section(
        "2. Lines",
        "A missing line fails as in §3; the total is computed as in 05 §6.",
        document="04-orders.md",
        title="04. Orders",
    )
    own = mini.section("3. Errors", "Order errors.", document="04-orders.md", title="04. Orders")
    mini.section("3. Payments errors", "Payment errors.", document="05-checkout.md", title="05. Checkout")
    totals = mini.section("6. Totals", "The total is the sum.", document="05-checkout.md", title="05. Checkout")
    mini.section("6. Shipping", "Shipping.", document="04-orders.md", title="04. Orders")

    parts = section_parts(mini.snapshot(), [asking])

    assert [part["fragment_ids"] for part in parts] == [[asking], [totals], [own]]


def test_conventions_are_the_sections_a_convention_title_names_within_the_token_limit() -> None:
    mini = MiniGraph()
    mini.section("1. Orders", RULE, document="orders.md")
    mutations = mini.section(
        "2. Mutation conventions", "Updates are partial: omitted fields are kept.", document="orders.md"
    )
    errors = mini.section("1. Error model", ERROR, document="api.md", title="API Conventions")
    sprint = mini.section("Glossary of sprint 4", "PROJ-12 Ship the order page.", document="plan.md")
    snapshot = mini.snapshot()
    plan = next(section for section in snapshot.sections if sprint in section.fragment_ids)
    relevance = RelevanceOutcome({plan.ident: SectionRelevance(plan, "tracking", "rule")})

    found = conventions_text(snapshot, relevance, ["convention", "glossary"], 10_000)

    assert found is not None and not found.whole
    assert found.text.startswith(CONVENTIONS_HEADER)
    assert set(found.fragment_ids) == {errors, mutations}
    assert "Updates are partial" in found.text and "PROJ-12" not in found.text
    assert conventions_text(snapshot, relevance, ["convention"], 0) is None
    assert conventions_text(snapshot, relevance, [], 10_000) is None
    tight = conventions_text(snapshot, relevance, ["convention"], found.tokens - 5)
    assert tight is not None and len(tight.fragment_ids) == 1


def test_linked_sections_follow_domain_edges_from_the_anchors_but_never_outline_edges() -> None:
    mini = MiniGraph()
    asking = mini.section("1. Refunds", "REF-001 A refund needs a charged payment.", document="refunds.md")
    mini.node("REQ::FR::REFUND", "FunctionalRequirement", "Refund", quote="REF-001 A refund needs a charged payment.")
    charge = mini.section("4. Charges", "PAY-010 A payment is charged once captured.", document="payments.md")
    mini.node("REQ::BR::CHARGED", "BusinessRule", "Charged", quote="PAY-010 A payment is charged once captured.")
    sibling = mini.section("9. Payouts", "PAY-090 Payouts run nightly.", document="payments.md")
    mini.node("REQ::FR::PAYOUT", "FunctionalRequirement", "Payout", quote="PAY-090 Payouts run nightly.")
    mini.node("FEAT::PAYMENTS", "Feature", "Payments")
    mini.edge("REQ::FR::REFUND", "DEPENDS_ON", "REQ::BR::CHARGED")
    mini.edge("REQ::FR::REFUND", "PART_OF", "FEAT::PAYMENTS")
    mini.edge("REQ::FR::PAYOUT", "PART_OF", "FEAT::PAYMENTS")
    snapshot = mini.snapshot()

    parts = linked_parts(snapshot, ["REQ::FR::REFUND"], {asking})

    assert [(part["role"], part["fragment_ids"]) for part in parts] == [("linked", [charge])]
    assert sibling not in {fragment for part in parts for fragment in part["fragment_ids"]}
    assert linked_parts(snapshot, ["REQ::FR::REFUND"], {charge}) == []
