"""Detectors of graph.gap: one test each that it fires, does not fire and skips tracking nodes (docs/graph/gap/
detection.md "Detector catalogue"; FR-GDET-01 to FR-GDET-05, FR-GDET-10, FR-GREL-03 to FR-GREL-05)."""

from __future__ import annotations

from collections.abc import Iterable
from functools import cache

import pytest

from gap_detection_support import MiniGraph
from graph.core import load_ontology
from graph.gap.answers import marker
from graph.gap.corpus import clarifications_lineage
from graph.gap.gaps import StoredGap
from graph.gap.models import BuildFacts, CutEdge, RefusedPair, Witness
from graph.gap.rules import GapRules, load_gap_rules
from graph.gap.steps.close import answer_lines
from graph.gap.steps.detect import (
    NOT_SHIPPED,
    RULES,
    DetectOutcome,
    Seed,
    detect,
    facts_of,
    question_text,
    same_question,
    seeds_by_section,
    witness_holds,
    witness_section,
)
from graph.gap.steps.relevance import RelevanceOutcome, SectionRelevance
from graph.gap.steps.snapshot import GraphSnapshot


@cache
def shipped_rules() -> GapRules:
    return load_gap_rules(ontology=load_ontology())


def run(
    graph: MiniGraph,
    *,
    tracking: Iterable[str] = (),
    mixed: Iterable[str] = (),
    build: BuildFacts | None = None,
    registry: dict | None = None,
    slice_: int = 1,
) -> tuple[DetectOutcome, GraphSnapshot]:
    """Detect on ``graph``; sections whose heading is in ``tracking``/``mixed`` are judged so, the rest spec."""

    snapshot = graph.snapshot()
    judged = {
        section.ident: SectionRelevance(section, "tracking", "rules")
        for section in snapshot.sections
        if section.heading_path[-1] in set(tracking)
    } | {
        section.ident: SectionRelevance(section, "mixed", "model")
        for section in snapshot.sections
        if section.heading_path[-1] in set(mixed)
    }
    kwargs: dict = {"slice_": slice_} if registry is None else {"registry": registry, "slice_": slice_}
    outcome = detect(snapshot, rules=shipped_rules(), relevance=RelevanceOutcome(judged), build=build, **kwargs)
    return outcome, snapshot


def by(outcome: DetectOutcome, code: str) -> list[Seed]:
    return [seed for seed in outcome.seeds if seed.detector == code]


def owned_module(graph: MiniGraph, spec_id: str = "MOD::ORDERS", **attributes: str) -> None:
    graph.node(spec_id, "Module", spec_id.split("::")[1].title(), **attributes)


# MS-OWNER


def test_ms_owner_fires_on_a_requirement_reaching_no_internal_module() -> None:
    graph = MiniGraph()
    graph.section("Export", "Customers can export orders.", "Admins can export customers.", "Staff see it.")
    owned_module(graph)
    graph.node("MOD::STRIPE", "Module", "Stripe", external="yes")
    graph.node("REQ::FR::EXPORT", "FunctionalRequirement", "Export", quote="Customers can export orders.")
    graph.node("REQ::FR::ADMIN", "FunctionalRequirement", "Admin export", quote="Admins can export customers.")
    graph.node("REQ::FR::STAFF", "FunctionalRequirement", "Staff", quote="Staff see it.")
    graph.edge("REQ::FR::ADMIN", "PART_OF", "MOD::ORDERS")
    graph.edge("REQ::FR::STAFF", "RELATES_TO", "MOD::STRIPE")

    outcome, _ = run(graph)

    seeds = by(outcome, "MS-OWNER")
    assert [seed.about for seed in seeds] == [("REQ::FR::EXPORT",), ("REQ::FR::STAFF",)]
    assert seeds[0].strength == "weak"
    assert seeds[0].witness[0].fact == "REQ::FR::EXPORT reaches no owner along the spine"
    assert seeds[0].witness[1].quote == "Customers can export orders."


def test_ms_owner_skips_out_of_scope_and_tracking_nodes() -> None:
    graph = MiniGraph()
    graph.section("Later", "Customers can trade in old cards.")
    graph.node(
        "REQ::FR::TRADE", "FunctionalRequirement", "Trade", quote="Customers can trade in old cards.", in_scope="no"
    )
    graph.section("Sprint scope", "SHOP-1 saved carts.")
    graph.node("REQ::FR::SAVED", "FunctionalRequirement", "Saved carts", quote="SHOP-1 saved carts.")

    outcome, snapshot = run(graph, tracking=["Sprint scope"])

    assert by(outcome, "MS-OWNER") == []
    assert outcome.by_detector["MS-OWNER"]["skipped_tracking"] == 1
    sprint = next(section for section in snapshot.sections if section.heading_path[-1] == "Sprint scope")
    assert outcome.removed[sprint.ident] == frozenset({"REQ::FR::SAVED"})


def test_a_structural_seed_in_a_mixed_section_needs_obligation_wording_and_becomes_weak() -> None:
    graph = MiniGraph()
    graph.section("Release plan", "R2 must support refunds.", "R3 hardening.")
    graph.node("IFC::REFUNDS", "Interface", "Refunds API", quote="R2 must support refunds.")
    graph.node("IFC::HARDENING", "Interface", "Hardening API", quote="R3 hardening.")
    graph.section("Interfaces", "The Orders API.")
    owned_module(graph)
    graph.node("IFC::ORDERS_API", "Interface", "Orders API", quote="The Orders API.")
    graph.edge("IFC::ORDERS_API", "PROVIDED_BY", "MOD::ORDERS")

    outcome, _ = run(graph, mixed=["Release plan"])

    seeds = by(outcome, "MS-PROVIDER")
    assert [(seed.about, seed.strength, seed.relevance) for seed in seeds] == [(("IFC::REFUNDS",), "weak", "mixed")]
    assert outcome.by_detector["MS-PROVIDER"]["skipped_tracking"] == 1


# MS-PROVIDER, MS-STORE


def test_ms_provider_and_ms_store_fire_on_a_missing_relation_only() -> None:
    graph = MiniGraph()
    graph.section("Interfaces", "The Orders API.", "The Refund API.", "Orders are stored.", "Refunds exist.")
    owned_module(graph)
    graph.node("IFC::ORDERS_API", "Interface", "Orders API", quote="The Orders API.")
    graph.node("IFC::REFUND_API", "Interface", "Refund API", quote="The Refund API.")
    graph.node("ENT::ORDER", "DataEntity", "Order", quote="Orders are stored.")
    graph.node("ENT::REFUND", "DataEntity", "Refund", quote="Refunds exist.")
    graph.edge("IFC::ORDERS_API", "PROVIDED_BY", "MOD::ORDERS")
    graph.edge("ENT::ORDER", "STORED_IN", "MOD::ORDERS")

    outcome, _ = run(graph)

    assert [seed.about for seed in by(outcome, "MS-PROVIDER")] == [("IFC::REFUND_API",)]
    assert [seed.about for seed in by(outcome, "MS-STORE")] == [("ENT::REFUND",)]
    assert by(outcome, "MS-STORE")[0].witness[0].fact == "ENT::REFUND has no outgoing STORED_IN relation"


def test_a_relation_the_spec_never_states_gives_one_note_not_a_seed_per_node() -> None:
    graph = MiniGraph()
    graph.section("Data", "Orders are kept.", "Refunds are kept.", "Carts are kept.")
    owned_module(graph)
    for name in ("ORDER", "REFUND", "CART"):
        graph.node(f"ENT::{name}", "DataEntity", name.title(), quote=f"{name.title()}s are kept.")

    outcome, _ = run(graph)

    assert by(outcome, "MS-STORE") == []
    (note,) = [note for note in outcome.notes if note.detector == "MS-STORE"]
    assert note.spec_ids == () and "STORED_IN" in note.text and outcome.by_detector["MS-STORE"]["notes"] == 1


def test_ms_provider_skips_a_tracking_interface() -> None:
    graph = MiniGraph()
    graph.section("Sprint scope", "SHOP-2 the Report API.")
    graph.node("IFC::REPORT_API", "Interface", "Report API", quote="SHOP-2 the Report API.")

    outcome, _ = run(graph, tracking=["Sprint scope"])

    assert by(outcome, "MS-PROVIDER") == []


# MS-CONTRACT


def test_ms_contract_fires_on_modules_joined_without_an_interface_between_them() -> None:
    graph = MiniGraph()
    graph.section("Integration", "Orders calls Billing to charge.", "Orders calls Stock.")
    owned_module(graph)
    owned_module(graph, "MOD::BILLING")
    owned_module(graph, "MOD::STOCK")
    graph.node("MOD::STRIPE", "Module", "Stripe", external="yes")
    graph.node("REQ::INT::CHARGE", "IntegrationRequirement", "Charge", quote="Orders calls Billing to charge.")
    graph.edge("REQ::INT::CHARGE", "PART_OF", "MOD::ORDERS")
    graph.edge("REQ::INT::CHARGE", "RELATES_TO", "MOD::BILLING")
    graph.edge("MOD::ORDERS", "INTEGRATES_WITH", "MOD::STOCK")
    graph.edge("MOD::ORDERS", "INTEGRATES_WITH", "MOD::STRIPE")
    graph.node("IFC::STOCK_API", "Interface", "Stock API")
    graph.edge("IFC::STOCK_API", "PROVIDED_BY", "MOD::STOCK")
    graph.edge("IFC::STOCK_API", "CONSUMED_BY", "MOD::ORDERS")

    outcome, _ = run(graph)

    seeds = by(outcome, "MS-CONTRACT")
    assert [(seed.about, seed.context) for seed in seeds] == [(("MOD::BILLING", "MOD::ORDERS"), ("REQ::INT::CHARGE",))]
    assert seeds[0].witness[1].quote == "Orders calls Billing to charge."


def test_ms_contract_reads_a_direct_integration_with_its_fact_only() -> None:
    graph = MiniGraph()
    owned_module(graph)
    owned_module(graph, "MOD::STOCK")
    graph.edge("MOD::ORDERS", "INTEGRATES_WITH", "MOD::STOCK")

    outcome, _ = run(graph)

    seeds = by(outcome, "MS-CONTRACT")
    assert [(seed.about, len(seed.witness), seed.context) for seed in seeds] == [(("MOD::ORDERS", "MOD::STOCK"), 1, ())]


# MS-CRITERIA, AM-IMPLIED, AS-FLAG


def test_ms_criteria_am_implied_and_as_flag_read_their_attributes() -> None:
    graph = MiniGraph()
    graph.section("Rules", "Customers can pay.", "Customers can refund.", "Every customer has an email.")
    graph.node("REQ::FR::PAY", "FunctionalRequirement", "Pay", quote="Customers can pay.")
    graph.node(
        "REQ::FR::REFUND",
        "FunctionalRequirement",
        "Refund",
        quote="Customers can refund.",
        acceptance_criteria=["Refunded within a day"],
        source_status="implied",
    )
    graph.node("REQ::CON::EMAIL", "Constraint", "Email", quote="Every customer has an email.", is_assumption="yes")

    outcome, _ = run(graph)

    assert [seed.about for seed in by(outcome, "MS-CRITERIA")] == [("REQ::FR::PAY",)]
    assert [seed.about for seed in by(outcome, "AM-IMPLIED")] == [("REQ::FR::REFUND",)]
    flag = by(outcome, "AS-FLAG")
    assert [(seed.about, seed.witness[0].quote) for seed in flag] == [
        (("REQ::CON::EMAIL",), "Every customer has an email.")
    ]


def test_attribute_detectors_fall_back_to_a_fact_and_skip_tracking() -> None:
    graph = MiniGraph()
    graph.node("REQ::CON::NO_LINE", "Constraint", "No line", is_assumption="yes")
    graph.section("Retrospective", "We assume the team stays.")
    graph.node("REQ::CON::TEAM", "Constraint", "Team", quote="We assume the team stays.", is_assumption="yes")

    outcome, _ = run(graph, tracking=["Retrospective"])

    assert [seed.witness[0].fact for seed in by(outcome, "AS-FLAG")] == ["REQ::CON::NO_LINE is_assumption yes"]


# MS-COVERAGE


def test_ms_coverage_notes_each_uncovered_topic_about_the_project() -> None:
    graph = MiniGraph()
    graph.section("Qualities", "Response time under 2 s.", "Uptime is 99.9 %.")
    graph.node("REQ::NFR::LATENCY", "QualityRequirement", "Latency", quote="Response time under 2 s.")
    graph.section("Sprint scope", "Add access control.")
    graph.node("REQ::NFR::ACCESS", "QualityRequirement", "Access", quote="Add access control.")
    graph.section("Ops", "Uptime is 99.9 %.")
    graph.node("REQ::CON::UPTIME", "Constraint", "Uptime", quote="Uptime is 99.9 %.")

    outcome, _ = run(graph, tracking=["Sprint scope"])

    topics = sorted(note.text.rsplit(" ", 1)[-1] for note in outcome.notes if note.detector == "MS-COVERAGE")
    assert topics == ["accessibility", "data_protection", "observability", "security"]
    assert by(outcome, "MS-COVERAGE") == []


# MS-REF


def test_ms_ref_fires_on_references_that_resolve_to_nothing() -> None:
    graph = MiniGraph()
    graph.section("1.2 Orders", "FR-12 Customers can order.", "See section 1.2 and section 4.1.", "See FR-99.")
    graph.section("Links", "See billing-spec.md and spec.md.", "Release 2.3 is planned.")
    graph.node(
        "REQ::FR::FR_12_ORDER",
        "FunctionalRequirement",
        "Order",
        quote="FR-12 Customers can order.",
        fragment=graph.fragments[0].fragment_id,
    )

    outcome, _ = run(graph)

    quotes = sorted(seed.witness[0].quote for seed in by(outcome, "MS-REF"))
    assert quotes == ["See FR-99.", "See billing-spec.md and spec.md.", "See section 1.2 and section 4.1."]


def test_ms_ref_names_the_nodes_on_the_citing_line_and_is_a_text_detector() -> None:
    graph = MiniGraph()
    graph.section("Sprint scope", "Customers can order, see FR-7.")
    graph.node("REQ::FR::ORDER", "FunctionalRequirement", "Order", quote="Customers can order, see FR-7.")

    outcome, _ = run(graph, tracking=["Sprint scope"])

    seeds = by(outcome, "MS-REF")
    assert [(seed.about, seed.relevance) for seed in seeds] == [(("REQ::FR::ORDER",), "tracking")]


def test_ms_ref_resolves_the_documents_own_rule_ids() -> None:
    graph = MiniGraph()
    graph.section("Orders", "ORD-020 Orders are fulfilled whole.", "ORD-021 Fulfilment decreases stock.")
    graph.section("Stock", "| Order fulfilled | stock decreases | orders.md ORD-025 |", "See ORD-021 and AB-1.")

    outcome, _ = run(graph)

    assert [seed.witness[0].quote for seed in by(outcome, "MS-REF")] == [
        "| Order fulfilled | stock decreases | orders.md ORD-025 |"
    ]
    (seed,) = by(outcome, "MS-REF")
    assert len(seed.witness) == 1 and seed.detail == (
        "the line cites ORD-025 (nearest defined: ORD-021, ORD-020); orders.md, which nothing in the specification"
        " defines"
    )


# AM-VAGUE, AM-MEASURE


def test_am_vague_fires_on_a_vague_term_without_a_measure_in_its_sentence() -> None:
    graph = MiniGraph()
    graph.section("Qualities", "The admin panel should be fast.", "Search is fast: under 2 s.", "Orders are kept.")
    graph.node("REQ::NFR::FAST", "QualityRequirement", "Fast", quote="The admin panel should be fast.")
    graph.node("REQ::NFR::SEARCH", "QualityRequirement", "Search", quote="Search is fast: under 2 s.")
    graph.node("REQ::FR::KEEP", "FunctionalRequirement", "Keep", quote="Orders are kept.")

    outcome, _ = run(graph, tracking=["Qualities"])

    assert [seed.about for seed in by(outcome, "AM-VAGUE")] == [("REQ::NFR::FAST",)]
    assert by(outcome, "AM-VAGUE")[0].relevance == "tracking"
    assert [seed.about for seed in by(outcome, "AM-MEASURE")] == [("REQ::NFR::FAST",)]


def test_am_measure_needs_text_and_ignores_numbers() -> None:
    graph = MiniGraph()
    graph.node("REQ::NFR::BLANK", "QualityRequirement", "Blank")
    graph.section("Qualities", "Pages load in 2 s.")
    graph.node("REQ::NFR::LOAD", "QualityRequirement", "Load", quote="Pages load in 2 s.")

    outcome, _ = run(graph)

    assert by(outcome, "AM-MEASURE") == []


# CT-VALUE


def test_ct_value_seeds_a_refused_pair_with_both_lines() -> None:
    graph = MiniGraph()
    graph.section("Review", "Orders over 1,000 EUR are reviewed.")
    graph.node("REQ::BR::ORDERS", "BusinessRule", "Orders", quote="Orders over 1,000 EUR are reviewed.")
    graph.section("Payments", "Payments over 500 EUR are held.")
    graph.node("REQ::BR::PAYMENTS", "BusinessRule", "Payments", quote="Payments over 500 EUR are held.")
    graph.node("MOD::ORDERS", "Module", "Orders")
    build = BuildFacts(
        refused_pairs=(
            RefusedPair(
                first_spec_id="REQ::BR::ORDERS",
                second_spec_id="REQ::BR::PAYMENTS",
                label="BusinessRule",
                guard="numbers",
            ),
            RefusedPair(
                first_spec_id="REQ::BR::ORDERS", second_spec_id="REQ::BR::GONE", label="BusinessRule", guard="numbers"
            ),
            RefusedPair(first_spec_id="REQ::BR::ORDERS", second_spec_id="MOD::ORDERS", label="Module", guard="numbers"),
        )
    )

    outcome, _ = run(graph, tracking=["Payments"], build=build)

    seeds = by(outcome, "CT-VALUE")
    assert [seed.about for seed in seeds] == [("REQ::BR::ORDERS", "REQ::BR::PAYMENTS")]
    assert [item.quote for item in seeds[0].witness] == [
        "Orders over 1,000 EUR are reviewed.",
        "Payments over 500 EUR are held.",
    ]


def test_ct_value_says_when_the_pair_is_two_parts_of_one_line() -> None:
    graph = MiniGraph()
    line = "A response 200-299 is success; 300-499 fails the delivery at once."
    graph.section("Delivery", line)
    graph.node("REQ::BR::SUCCESS", "BusinessRule", "Success", quote=line)
    graph.node("REQ::BR::FAILS", "BusinessRule", "Fails", quote=line)
    pair = RefusedPair(
        first_spec_id="REQ::BR::SUCCESS", second_spec_id="REQ::BR::FAILS", label="BusinessRule", guard="numbers"
    )

    outcome, _ = run(graph, build=BuildFacts(refused_pairs=(pair,)))

    (seed,) = by(outcome, "CT-VALUE")
    assert seed.detail == "the two statements are parts of the same source line"
    assert not [item.fact for item in seed.witness if item.fact]


# IN-SCOPE


def test_in_scope_fires_when_an_in_scope_node_uses_an_out_of_scope_one() -> None:
    graph = MiniGraph()
    graph.node("REQ::FR::PAY", "FunctionalRequirement", "Pay")
    graph.node("IFC::CRYPTO", "Interface", "Crypto API", in_scope="no")
    graph.node("IFC::CARDS", "Interface", "Cards API")
    graph.node("REQ::FR::LATER", "FunctionalRequirement", "Later", in_scope="no")
    graph.edge("REQ::FR::PAY", "RELATES_TO", "IFC::CRYPTO")
    graph.edge("REQ::FR::PAY", "RELATES_TO", "IFC::CARDS")
    graph.edge("REQ::FR::LATER", "RELATES_TO", "IFC::CRYPTO")
    graph.node("MOD::SHOP", "Module", "Shop")
    graph.edge("IFC::CARDS", "CONSUMED_BY", "MOD::SHOP")

    outcome, _ = run(graph)

    seeds = by(outcome, "IN-SCOPE")
    assert [(seed.about, seed.context) for seed in seeds] == [(("REQ::FR::PAY",), ("IFC::CRYPTO",))]


# IN-CYCLE


def test_in_cycle_finds_cycles_including_a_cut_edge() -> None:
    graph = MiniGraph()
    graph.section("Deps", "Checkout needs payment.", "Payment needs checkout.")
    fragment = graph.fragments[-1].fragment_id
    for name in ("CHECKOUT", "PAYMENT", "STOCK", "SHIPPING", "SELF"):
        graph.node(f"FEAT::{name}", "Feature", name.title())
    graph.edge("FEAT::CHECKOUT", "DEPENDS_ON", "FEAT::PAYMENT", evidence=[(fragment, "Checkout needs payment.")])
    graph.edge("FEAT::PAYMENT", "DEPENDS_ON", "FEAT::CHECKOUT", evidence=[(fragment, "Payment needs checkout.")])
    graph.edge("FEAT::STOCK", "DEPENDS_ON", "FEAT::SHIPPING")
    graph.edge("FEAT::SELF", "DEPENDS_ON", "FEAT::SELF")
    build = BuildFacts(
        cut_edges=(CutEdge(relation="DEPENDS_ON", source_spec_id="FEAT::SHIPPING", target_spec_id="FEAT::STOCK"),)
    )

    outcome, _ = run(graph, build=build)

    seeds = sorted(by(outcome, "IN-CYCLE"), key=lambda seed: seed.about)
    assert [seed.about for seed in seeds] == [
        ("FEAT::CHECKOUT", "FEAT::PAYMENT"),
        ("FEAT::SELF",),
        ("FEAT::SHIPPING", "FEAT::STOCK"),
    ]
    assert [item.quote for item in seeds[0].witness[1:]] == ["Checkout needs payment.", "Payment needs checkout."]


def test_in_cycle_does_not_fire_on_a_chain() -> None:
    graph = MiniGraph()
    for name in ("A", "B", "C"):
        graph.node(f"FEAT::{name}", "Feature", name)
    graph.edge("FEAT::A", "DEPENDS_ON", "FEAT::B")
    graph.edge("FEAT::B", "DEPENDS_ON", "FEAT::C")

    outcome, _ = run(graph)

    assert by(outcome, "IN-CYCLE") == []


# OQ-STATED, OQ-TBD


def test_oq_stated_seeds_every_question_about_itself_and_what_it_relates_to() -> None:
    graph = MiniGraph()
    graph.section("Place order", "Customers place orders.", "Can a customer cancel a paid order?")
    graph.node("REQ::FR::PLACE", "FunctionalRequirement", "Place", quote="Customers place orders.")
    graph.node("QST::CANCEL", "OpenQuestion", "Cancel?", quote="Can a customer cancel a paid order?")
    graph.edge("QST::CANCEL", "RELATES_TO", "REQ::FR::PLACE")
    graph.section("Sprint scope", "Who owns refunds?")
    graph.node("QST::OWNER", "OpenQuestion", "Owner?", quote="Who owns refunds?")

    outcome, snapshot = run(graph, tracking=["Sprint scope"])

    seeds = by(outcome, "OQ-STATED")
    assert [(seed.about, seed.strength) for seed in seeds] == [
        (("QST::CANCEL", "REQ::FR::PLACE"), "strong"),
        (("QST::OWNER",), "strong"),
    ]
    assert question_text(snapshot, seeds[0]) == "can a customer cancel a paid order?"


def test_a_stated_question_about_out_of_scope_nodes_only_is_an_info_note() -> None:
    graph = MiniGraph()
    graph.section("Later", "Crypto later.", "Which coins?")
    graph.node("REQ::FR::CRYPTO", "FunctionalRequirement", "Crypto", quote="Crypto later.", in_scope="no")
    graph.node("QST::COINS", "OpenQuestion", "Coins?", quote="Which coins?")
    graph.edge("QST::COINS", "RELATES_TO", "REQ::FR::CRYPTO")

    outcome, _ = run(graph)

    assert by(outcome, "OQ-STATED") == []
    assert [(note.detector, note.spec_ids) for note in outcome.notes if note.detector == "OQ-STATED"] == [
        ("OQ-STATED", ("QST::COINS", "REQ::FR::CRYPTO"))
    ]
    assert outcome.by_detector["OQ-STATED"]["notes"] == 1


def test_oq_tbd_fires_on_a_placeholder_no_question_grounds() -> None:
    graph = MiniGraph()
    graph.section("Limits", "The refund limit is TBD.", "Shipping cost: to be decided?", "Nothing open here.")
    graph.node("QST::SHIPPING", "OpenQuestion", "Shipping cost?", quote="Shipping cost: to be decided?")

    outcome, _ = run(graph)

    assert [seed.witness[0].quote for seed in by(outcome, "OQ-TBD")] == ["The refund limit is TBD."]


# CT-EXAMPLE, MS-TABLE, IN-STATES


EXAMPLE = (
    "POL-9 The interval is 10,080 / n minutes, lowered to 1,440 if above it.",
    "",
    "**Worked example (default settings).** Five feeds are refreshed at 10:00:",
    "",
    "| Feed | n | Interval |",
    "|---|---|---|",
    "| D | 5 | 2,016 |",
    "",
    "POL-10 A worker skips a disabled feed.",
)
FILTER = (
    "| # | Blocklist | Keeplist | Item is |",
    "|---|---|---|---|",
    "| 1 | not set | not set | stored |",
    "| 2 | matches | not set or matches | dropped |",
    "| 3 | set, does not match | matches | stored |",
)
LIMITS = ("| Check | Field |", "|---|---|", "| Quantity ≤ 50 | `quantity` |", "| Quantity > 0 | `quantity` |")
STATES = ("```mermaid", "stateDiagram-v2", "    unread --> read: marked read", "```")
FEED_STATES = (
    "| State | `disabled` | Error count |",
    "|---|---|---|",
    "| active | false | c = 0 |",
    "| failing | false | c ≥ 1 |",
    "| disabled | true | any |",
)


def test_ct_example_seeds_a_worked_example_with_its_table_and_says_what_to_check() -> None:
    graph = MiniGraph()
    graph.section("5 Scheduling", *EXAMPLE)
    graph.section("6 Errors", "| Status | Code |", "|---|---|", "| 400 | invalid |", "| 409 | duplicate |")

    outcome, _ = run(graph)

    (seed,) = by(outcome, "CT-EXAMPLE")
    (witness,) = seed.witness
    assert witness.quote is not None and witness.quote.splitlines() == list(EXAMPLE[2:7])
    assert (seed.kind, seed.strength) == ("contradiction", "strong") and "recompute every value" in seed.detail
    assert not by(outcome, "MS-TABLE") and not by(outcome, "IN-STATES")


def test_an_artifact_that_grounds_no_node_is_about_the_nodes_grounded_nearest_to_it() -> None:
    graph = MiniGraph()
    scheduling = graph.section("5 Scheduling", *EXAMPLE)
    graph.node("REQ::BR::POL_9", "BusinessRule", "Interval", quote=EXAMPLE[0], fragment=scheduling)
    graph.node("REQ::BR::POL_10", "BusinessRule", "Skip", quote=EXAMPLE[-1], fragment=scheduling)
    graph.section("6 Other", "OTH-1 Unrelated.")
    graph.node("REQ::BR::OTHER", "BusinessRule", "Other", quote="OTH-1 Unrelated.")

    outcome, _ = run(graph)

    (seed,) = by(outcome, "CT-EXAMPLE")
    assert seed.about == ("REQ::BR::POL_10", "REQ::BR::POL_9")


def test_ms_table_seeds_condition_tables_but_not_check_lists() -> None:
    graph = MiniGraph()
    graph.section("ENT-4 Filters", "The decision:", "", *FILTER, "", "Every combination matches exactly one row.")
    graph.section("Limits", *LIMITS)

    outcome, _ = run(graph)

    (seed,) = by(outcome, "MS-TABLE")
    assert seed.witness[0].quote == "\n".join(FILTER) and "every combination" in seed.detail


def test_in_states_seeds_state_diagrams_and_state_tables_and_skips_tracking_text() -> None:
    graph = MiniGraph()
    graph.section("Status", "ENT-6 Status follows this machine.", *STATES)
    graph.section("Feed states", *FEED_STATES)
    graph.section("Sprint 3", *STATES)

    outcome, _ = run(graph, tracking=["Sprint 3"])

    quotes = sorted(seed.witness[0].quote or "" for seed in by(outcome, "IN-STATES"))
    assert quotes == sorted(["\n".join(STATES), "\n".join(FEED_STATES)])
    assert not by(outcome, "MS-TABLE")


def test_am_term_seeds_one_site_with_every_phrase_whose_word_occurs_once() -> None:
    graph = MiniGraph()
    graph.section(
        "Fulfilment",
        "ORD-20 The store warehouse holds the stock of the order.",
        "| 7 | Every warehouse with stock is the fulfilment centre | `fulfilment` |",
        "The store warehouse holds the order stock for the fulfilment.",
        "Had the order been cancelled, see `the order zebra`.",
    )
    graph.section("Sprint 3", "the store kiosk opens")

    assert not by(run(graph, tracking=["Sprint 3"])[0], "AM-TERM")  # slice 2: not shipped
    outcome, _ = run(graph, tracking=["Sprint 3"], slice_=2)

    (seed,) = by(outcome, "AM-TERM")
    (witness,) = seed.witness
    assert witness.quote is not None and "fulfilment centre" in witness.quote
    assert '"the fulfilment centre"' in seed.detail and "kiosk" not in seed.detail and "zebra" not in seed.detail
    assert (seed.kind, seed.strength) == ("ambiguous", "strong")


def test_ct_criteria_seeds_each_acceptance_criteria_section_as_one_artifact() -> None:
    graph = MiniGraph()
    graph.section("Webhooks", "WHK-020 A failed delivery is retried after 10, 30 and 90 s.")
    graph.section(
        "Acceptance criteria",
        "| Id | Given | Then |",
        "|---|---|---|",
        "| WHK-AC-04 | A delivery fails three times. | Retries after 10, 20 and 40 s. |",
    )

    outcome, _ = run(graph)

    (seed,) = by(outcome, "CT-CRITERIA")
    quotes = "\n".join(witness.quote or "" for witness in seed.witness)
    assert "WHK-AC-04" in quotes and "|---|" not in quotes and "WHK-020" not in quotes
    assert "acceptance criteria" in seed.detail and (seed.kind, seed.strength) == ("contradiction", "strong")


def test_ms_code_seeds_the_listed_error_codes_no_other_line_names() -> None:
    graph = MiniGraph()
    graph.section(
        "Channels",
        "CHN-050 A channel with orders and no target fails with `CHANNEL_WITH_ORDERS`.",
        "",
        "`ChannelErrorCode`: `INVALID`, `NOT_FOUND`, `CHANNEL_WITH_ORDERS`,",
        "`CHANNELS_CURRENCY_MUST_BE_THE_SAME`, `DUPLICATED_INPUT_ITEM`.",
        "",
        "A repeated id fails with DUPLICATED_INPUT_ITEM; an unknown one with `NOT_FOUND` and a bad one `INVALID`.",
    )
    graph.section("Shop", "`ShopErrorCode`: `GRAPHQL_ERROR`, `INVALID`, `REQUIRED`.")
    graph.section("Sprint 3", "Ticket fixes `GRAPHQL_ERROR` and `REQUIRED`.")

    outcome, _ = run(graph, tracking=["Sprint 3"])

    seeds = by(outcome, "MS-CODE")
    assert len(seeds) == 2
    first, second = seeds
    assert [witness.quote for witness in first.witness] == [
        "`CHANNELS_CURRENCY_MUST_BE_THE_SAME`, `DUPLICATED_INPUT_ITEM`."
    ]
    assert "`CHANNELS_CURRENCY_MUST_BE_THE_SAME`" in first.detail and "DUPLICATED_INPUT_ITEM" not in first.detail
    assert "`GRAPHQL_ERROR`" in second.detail and "REQUIRED" not in second.detail  # tracking names no code; one word
    assert (first.kind, first.strength) == ("missing", "strong")


# The driver


def test_fr_gdet_10_a_failing_detector_is_named_and_the_others_still_seed() -> None:
    graph = MiniGraph()
    graph.section("Rules", "Every customer has an email.")
    graph.node("REQ::CON::EMAIL", "Constraint", "Email", quote="Every customer has an email.", is_assumption="yes")

    def broken(*_: object) -> list[Seed]:
        raise RuntimeError("boom")

    outcome, _ = run(graph, registry={**RULES, "missing_relation": broken})

    assert outcome.failures == {"MS-PROVIDER": "RuntimeError", "MS-STORE": "RuntimeError"}
    assert by(outcome, "AS-FLAG")


def test_a_rule_without_a_function_is_reported_as_not_shipped() -> None:
    rules = shipped_rules()
    snapshot = MiniGraph().snapshot()

    outcome = detect(snapshot, rules=rules, relevance=RelevanceOutcome({}), slice_=2)

    assert {code for code, reason in outcome.failures.items() if reason == NOT_SHIPPED} == {
        rule.code for rule in rules.detectors.values() if rule.slice == 2 and rule.rule not in RULES
    }


def provided_interface(graph: MiniGraph) -> None:
    """An interface with a provider: the graph models PROVIDED_BY, so MS-PROVIDER seeds per interface."""

    owned_module(graph)
    graph.node("IFC::PROVIDED", "Interface", "Provided")
    graph.edge("IFC::PROVIDED", "PROVIDED_BY", "MOD::ORDERS")


def test_witnesses_resolve_against_the_snapshot() -> None:
    graph = MiniGraph()
    fragment = graph.section("Rules", "Every “customer” has   an email.")
    graph.node("REQ::CON::EMAIL", "Constraint", "Email", quote="Every “customer” has   an email.", is_assumption="yes")
    graph.node("IFC::X", "Interface", "X")
    provided_interface(graph)
    outcome, snapshot = run(graph)

    assert witness_holds(snapshot, Witness(fragment_id=fragment, quote='Every "customer" has an email.'))
    assert not witness_holds(snapshot, Witness(fragment_id=fragment, quote="Every customer has a phone."))
    assert not witness_holds(snapshot, Witness(fragment_id="missing", quote="x"))
    facts = facts_of(outcome.seeds)
    assert witness_holds(snapshot, Witness(fact="IFC::X has no outgoing PROVIDED_BY relation"), facts)
    assert not witness_holds(snapshot, Witness(fact="IFC::Y has no outgoing PROVIDED_BY relation"), facts)


def test_seed_sections_and_signatures() -> None:
    graph = MiniGraph()
    graph.section("Rules", "Every customer has an email.")
    graph.node("REQ::CON::EMAIL", "Constraint", "Email", quote="Every customer has an email.", is_assumption="yes")
    graph.node("IFC::X", "Interface", "X")
    provided_interface(graph)
    outcome, snapshot = run(graph)

    flag, provider = by(outcome, "AS-FLAG")[0], by(outcome, "MS-PROVIDER")[0]
    assert witness_section(snapshot, flag) == snapshot.sections[0].ident
    assert witness_section(snapshot, provider) is None
    grouped = seeds_by_section(snapshot, [flag, provider])
    assert set(grouped) == {snapshot.sections[0].ident, None}
    assert len(flag.signature) == 64
    assert flag.signature != provider.signature
    assert same_question("can a customer cancel a paid order?", "can a customer cancel a paid order ?")
    assert not same_question("who owns refunds?", "can a customer cancel a paid order?")


@pytest.mark.parametrize("code", sorted({rule.code for rule in shipped_rules().detectors_of_slice(1)}))
def test_every_slice_one_detector_has_a_function(code: str) -> None:
    assert shipped_rules().detectors[code].rule in RULES


def test_am_vague_reads_quickly_and_short_lived_and_splits_sentences_at_semicolons() -> None:
    graph = MiniGraph()
    line = "The access token is short-lived; the refresh token expires after 30 days."
    graph.section("Tokens", line, "Each attempt must give up quickly on a slow receiver.")
    graph.node("REQ::FR::TOKEN", "FunctionalRequirement", "Token", quote=line)
    graph.node(
        "REQ::FR::GIVE_UP",
        "FunctionalRequirement",
        "Give up",
        quote="Each attempt must give up quickly on a slow receiver.",
    )

    outcome, _ = run(graph)

    assert sorted(seed.about for seed in by(outcome, "AM-VAGUE")) == [("REQ::FR::GIVE_UP",), ("REQ::FR::TOKEN",)]
    details = sorted(seed.detail for seed in by(outcome, "AM-VAGUE"))
    assert details == ["vague term without a number: quickly", "vague term without a number: short-lived"]


def test_am_measure_judges_a_quality_by_its_statement_not_the_numbers_on_its_line() -> None:
    graph = MiniGraph()
    line = "Each attempt gives up quickly. A response 200-299 is a success; up to 5 retries."
    graph.section("Webhooks", line)
    graph.node("REQ::NFR::GIVE_UP", "QualityRequirement", "Give up", quote=line, stmt="Each attempt gives up quickly.")
    graph.node(
        "REQ::NFR::RETRY", "QualityRequirement", "Retry", quote=line, stmt="A delivery is retried up to 5 times."
    )

    outcome, _ = run(graph)

    assert [seed.about for seed in by(outcome, "AM-MEASURE")] == [("REQ::NFR::GIVE_UP",)]


def test_text_detectors_skip_the_lines_an_applied_answer_wrote() -> None:
    project = "shop"
    gap = StoredGap(
        gap_id="GAP::0123456789AB",
        props={"gap_id": "GAP::0123456789AB"},
        clarifications=(
            {"clr_id": "CLR::1", "status": "applied", "placement": "amend", "text": "The fee is TBD, see FR-98."},
        ),
    )
    graph = MiniGraph()
    graph.section(
        "Limits",
        "The refund limit is TBD.",
        "See FR-99.",
        "The fee is TBD, see FR-98.",
        "",
        marker(gap.gap_id),
    )
    graph.section(
        f"Fee ({gap.gap_id})",
        "Answers name a TODO item, see FR-97.",
        document="clarifications.md",
        title="Clarifications",
        lineage=clarifications_lineage(project),
    )
    snapshot = graph.snapshot()

    outcome = detect(
        snapshot,
        rules=shipped_rules(),
        relevance=RelevanceOutcome({}),
        project_id=project,
        answers=answer_lines([gap]),
    )
    everything = detect(snapshot, rules=shipped_rules(), relevance=RelevanceOutcome({}), project_id=project)

    assert [seed.witness[0].quote for seed in by(outcome, "OQ-TBD")] == ["The refund limit is TBD."]
    assert [seed.witness[0].quote for seed in by(outcome, "MS-REF")] == ["See FR-99."]
    assert "The fee is TBD, see FR-98." in {seed.witness[0].quote for seed in by(everything, "OQ-TBD")}
