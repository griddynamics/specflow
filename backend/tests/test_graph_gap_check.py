"""The check and route steps: report validation, repair, duplicates, the second check and routing
(docs/graph/gap/investigation.md "Checks", "Second check", "Pointer answers"; answers.md "Severity", "Routing";
FR-GINV-05 to FR-GINV-07, FR-GRTE-01, FR-GRTE-02)."""

from __future__ import annotations

import dataclasses
from datetime import datetime
from typing import Any

import pytest

from gap_acceptance_support import RecordedGapGateway
from gap_detection_support import PROJECT, MiniGraph
from gap_port_fakes import MemoryGapRecords
from graph.core import load_ontology
from graph.core.errors import GraphError, LLMError
from graph.gap.gaps import StoredCite, StoredGap, StoredLink
from graph.gap.models import (
    Edit,
    EditTarget,
    GapReport,
    InvestigationResult,
    Quote,
    ReadResult,
    ReportOption,
    SuppressionRow,
    Witness,
    WitnessRef,
)
from graph.gap.prompts import DUPLICATE_PROMPT, JUDGE_PROMPT, REFUTE_PROMPT, REPAIR_PROMPT
from graph.gap.rules import load_gap_rules
from graph.gap.steps.check import (
    Checked,
    Checker,
    CheckRun,
    SiteView,
    anchor_line,
    check_edit,
    cosine,
    fit,
    focused,
    grounded,
    judge_messages,
    kept_options,
    loose_match,
    refute_messages,
    snaps,
    validate_report,
    witness_lines,
)
from graph.gap.steps.detect import Seed
from graph.gap.steps.investigate import Investigated
from graph.gap.steps.record import report_signature
from graph.gap.steps.route import route_report, routed_payload
from graph.gap.steps.sites import Site
from graph.gap.steps.spec_text import SpecText
from graph_support import ScriptedRequest

LINE = "Orders over 1,000 EUR are reviewed."
OTHER = "Payments over 500 EUR are held for review."
AT = "2026-11-01T00:00:00+00:00"


def graph() -> tuple[MiniGraph, str, str]:
    mini = MiniGraph()
    orders = mini.section("Orders", LINE, "Orders are shipped once paid.")
    mini.node("REQ::BR::REVIEW", "BusinessRule", "Review", quote=LINE)
    payments = mini.section("Payments", OTHER, document="payments.md")
    mini.node("REQ::BR::HOLD", "BusinessRule", "Hold", quote=OTHER, fragment=payments)
    mini.node("REQ::FR::HIDDEN", "FunctionalRequirement", "Hidden")
    mini.node("MOD::LEGACY", "Module", "Legacy", in_scope="no")
    return mini, orders, payments


def site(orders: str, payments: str, *, gap_id: str | None = None) -> Site:
    seed = Seed(
        detector="CT-VALUE",
        kind="contradiction",
        family="contradiction",
        strength="strong",
        about=("REQ::BR::REVIEW", "REQ::BR::HOLD"),
        witness=(
            Witness(fragment_id=orders, quote=LINE),
            Witness(fragment_id=payments, quote=OTHER),
            Witness(fact="refused dedup"),
        ),
    )
    return Site("SITE::1", (seed,), seed.about, (), "hash-1", 1.0, 0, gap_id=gap_id)


def option(
    label: str, fragment: str, anchor: str, *, recommended: bool = False, operation: str = "replace"
) -> ReportOption:
    edit = Edit(
        placement="amend",
        target=EditTarget(fragment_id=fragment, anchor_quote=anchor),
        operation=operation,
        text="Orders over 500 EUR are reviewed.",
    )
    return ReportOption(label=label, recommended=recommended, edits=(edit,))


def report(orders: str, payments: str, **changes: Any) -> GapReport:
    base = GapReport(
        verdict="gap",
        kind="contradiction",
        severity="major",
        title="Two review limits",
        question="Which amount sends an order to review?",
        why="The two documents disagree.",
        about=("REQ::BR::REVIEW", "REQ::BR::HOLD"),
        witness=(WitnessRef(fragment_id=orders, quote=LINE), WitnessRef(fragment_id=payments, quote=OTHER)),
        options=(
            option("A: 500 EUR", orders, LINE, recommended=True),
            option("B: 1,000 EUR", payments, OTHER),
        ),
    )
    return base.model_copy(update=changes)


def view_of(mini: MiniGraph, orders: str, payments: str, **shown: Any) -> SiteView:
    limits = load_gap_rules(ontology=load_ontology()).limits
    investigated = Investigated(InvestigationResult(), shown_fragment_ids=(orders, payments), **shown)
    return SiteView.of(mini.snapshot(), site(orders, payments), investigated, limits)


def checker(mini: MiniGraph, gateway: Any = None, **fields: Any) -> Checker:
    return Checker(
        CheckRun(
            project_id=PROJECT,
            run_id="run-1",
            snapshot=mini.snapshot(),
            limits=load_gap_rules(ontology=load_ontology()).limits,
            records=fields.pop("records", MemoryGapRecords()),
            gateway=gateway or RecordedGapGateway(recordings={}),
            reader=mini.reader(),
            signature=report_signature,
            **fields,
        )
    )


def result(mini: MiniGraph, orders: str, payments: str, found: GapReport | None, **extra: Any) -> Investigated:
    del mini
    return Investigated(InvestigationResult(report=found, **extra), shown_fragment_ids=(orders, payments))


# Pure helpers


def test_fit_cuts_at_a_sentence_or_word_only_when_a_little_over() -> None:
    assert fit("  short  ", (1, 10)) == "short" and fit("ab", (3, 10)) is None
    assert fit("One two. Three four", (1, 18)) == "One two."
    assert fit("aaaa bbbbbbbbbb", (1, 14)) == "aaaa"
    assert fit("x" * 30, (1, 10)) is None and fit("abcdefghijk", (5, 10)) is None
    assert cosine([0.0, 0.0], [1.0, 0.0]) == 0.0 and cosine([1.0, 0.0], [1.0, 0.0]) == 1.0


def test_quotes_snap_and_anchors_name_one_line() -> None:
    mini, orders, _ = graph()
    snapshot = mini.snapshot()

    assert snaps(snapshot, orders, "  Orders over 1,000 EUR  are reviewed. ")
    assert (
        not snaps(snapshot, orders, "Not there.")
        and not snaps(snapshot, None, LINE)
        and not snaps(snapshot, orders, " ")
    )
    assert anchor_line(snapshot, orders, LINE) == LINE and anchor_line(snapshot, orders, "1,000 EUR") == LINE
    assert anchor_line(snapshot, orders, "Orders") is None and anchor_line(snapshot, orders, "  ") is None


LONG = (
    "Amounts are recomputed after every change and the order is locked while that happens. "
    "Each status is derived from the totals and stored with the order for the dashboard. "
    "Refund events are kept in the history but never change any of the stored amounts. "
    "Every recalculation is logged with the user who caused it and the time it ran. "
    "We assume the payment app reports the authorization before any charge arrives."
)


def test_a_copied_line_number_is_ignored_and_a_long_quote_keeps_its_focused_sentences() -> None:
    mini = MiniGraph()
    long = mini.section("Payments", LONG)
    snapshot = mini.snapshot()

    assert grounded(snapshot, long, f"12: {LONG}") == LONG and grounded(snapshot, long, LONG) == LONG
    assert grounded(snapshot, long, "12: Not in the text.") is None and grounded(snapshot, long, None) is None
    assert anchor_line(snapshot, long, f"12: {LONG}") == LONG
    assert len(LONG) > 400
    kept = focused(LONG, "What happens when a charge arrives before the authorization?")
    assert kept.endswith("before any charge arrives.") and len(kept) <= 400 and kept in LONG
    assert focused(LINE, "anything") == LINE
    assert focused("x" * 500, "") == "x" * 400 and focused("word " * 100, "") == ("word " * 80).strip()


def test_a_report_quoting_numbered_or_long_lines_keeps_its_witness_without_the_numbers() -> None:
    mini, orders, payments = graph()
    long = mini.section("Charges", LONG)
    limits = load_gap_rules(ontology=load_ontology()).limits
    investigated = Investigated(InvestigationResult(), shown_fragment_ids=(orders, payments, long))
    view = SiteView.of(mini.snapshot(), site(orders, payments), investigated, limits)
    gap = report(
        orders,
        payments,
        question="What happens when a charge arrives before the authorization?",
        witness=(WitnessRef(fragment_id=orders, quote=f"3: {LINE}"), WitnessRef(fragment_id=long, quote=LONG)),
        options=(
            option("A: 500 EUR", orders, f"3: {LINE}", recommended=True),
            option("B: 1,000 EUR", payments, OTHER),
        ),
    )

    checked = validate_report(view, gap)

    assert checked.failures == [] and checked.report is not None
    first, second = checked.report.witness
    assert first.quote == LINE and second.quote is not None and second.quote.endswith("before any charge arrives.")
    assert len(second.quote) <= 400 and second.quote in LONG
    assert checked.report.options[0].edits[0].target.anchor_quote == LINE
    assert "witness_dropped" not in checked.warnings


def test_edits_are_checked_against_their_target() -> None:
    mini, orders, payments = graph()
    view = view_of(mini, orders, payments)
    gap = report(orders, payments)

    def failed(**fields: Any) -> str | None:
        base = {
            "placement": "amend",
            "target": EditTarget(fragment_id=orders, anchor_quote=LINE),
            "operation": "replace",
            "text": "New text.",
        }
        return check_edit(view, Edit.model_validate({**base, **fields}), gap)[1]

    assert failed() is None
    assert failed(text="") == "edit_text_length" and failed(text="# Heading") == "edit_text_length"
    assert failed(text="## Limits\n\nOrders over 500 EUR are reviewed.") is None
    assert failed(text="Orders over 500 EUR are reviewed.\n## Limits") == "edit_text_heading"
    copied = Edit(
        placement="document",
        operation="append_section",
        target=EditTarget(heading="Limits"),
        text="## Limits\nOrders over 500 EUR are reviewed.",
    )
    assert check_edit(view, copied, gap)[0].text == "Orders over 500 EUR are reviewed."
    assert failed(placement="document", operation="append_section", target=EditTarget(heading="Limits")) is None
    assert failed(placement="document", operation="append_section", target=EditTarget()) == "edit_document_target"
    assert failed(operation="append_section") == "edit_operation"
    assert failed(target=EditTarget(fragment_id="FRG::NONE", anchor_quote=LINE)) == "edit_target"
    assert failed(target=EditTarget(fragment_id=orders, anchor_quote="No such line.")) == "edit_anchor"
    shipped = EditTarget(fragment_id=orders, anchor_quote="Orders are shipped once paid.")
    assert failed(target=shipped) == "edit_replace_outside_gap"
    assert failed(target=shipped, operation="insert_after") is None
    gap_about_only = gap.model_copy(update={"witness": (WitnessRef(fact=0),)})
    assert (
        check_edit(
            view,
            Edit(
                placement="amend",
                target=EditTarget(fragment_id=orders, anchor_quote=LINE),
                operation="replace",
                text="x",
            ),
            gap_about_only,
        )[1]
        is None
    )


def test_a_valid_report_keeps_what_holds_and_drops_the_rest() -> None:
    mini, orders, payments = graph()
    view = view_of(mini, orders, payments)
    loose = report(
        orders,
        payments,
        about=("REQ::BR::REVIEW", "REQ::BR::HOLD", "REQ::NONE", "REQ::FR::HIDDEN"),
        impacts=("REQ::BR::REVIEW", "MOD::LEGACY"),
        witness=(
            *report(orders, payments).witness,
            WitnessRef(fragment_id=orders, quote="Not in the text."),
            WitnessRef(fact=0),
            WitnessRef(fact=5),
        ),
        pointer=Quote(fragment_id=orders, quote="Not there."),
        kind="missing",
        title="Two limits " * 15,
    )

    checked = validate_report(view, loose)

    assert checked.failures == [] and checked.report is not None
    assert checked.report.about == ("REQ::BR::REVIEW", "REQ::BR::HOLD") and checked.report.impacts == ()
    assert len(checked.report.witness) == 3 and checked.report.pointer is None and len(checked.report.title) <= 160
    assert {"about_unresolved", "about_not_shown", "witness_dropped", "pointer_dropped", "kind_changed"} <= set(
        checked.warnings
    )


def test_a_document_rule_id_and_a_node_grounded_in_shown_text_resolve_and_a_broken_long_quote_keeps_a_line() -> None:
    mini, orders, payments = graph()
    stock = mini.section(
        "Stock", "CAT-032 A cancellation releases the allocation.", "Quantity stays.", document="stock.md"
    )
    mini.node("REQ::BR::RELEASE", "BusinessRule", "Release", quote="Quantity stays.", fragment=stock)
    limits = load_gap_rules(ontology=load_ontology()).limits
    investigated = Investigated(InvestigationResult(), shown_fragment_ids=(orders, payments, stock))
    view = SiteView.of(mini.snapshot(), site(orders, payments), investigated, limits)
    broken = "Stock rules:\nCAT-032 A cancellation releases the allocation.\nThe quantity is never changed by it."
    loose = report(
        orders,
        payments,
        about=("stock.md CAT-032",),
        impacts=("REQ::BR::HOLD",),
        witness=(WitnessRef(fragment_id=stock, quote=broken),),
    )

    checked = validate_report(view, loose)

    kept = checked.report or checked.fallback  # the options amend nodes this report is no longer about
    assert kept is not None and not {"about_empty", "witness_empty"} & set(checked.failures)
    assert kept.about == ("REQ::BR::RELEASE",) and "about_by_rule" in checked.warnings
    assert [ref.quote for ref in kept.witness] == ["CAT-032 A cancellation releases the allocation."]


def test_a_site_that_lists_lines_keeps_only_a_report_witnessed_by_one_of_them() -> None:
    mini, orders, payments = graph()
    term = Seed(
        detector="AM-TERM",
        kind="ambiguous",
        family="text",
        strength="strong",
        about=("REQ::BR::HOLD",),
        witness=(Witness(fragment_id=payments, quote=OTHER),),
        detail='each phrase "the review payments" uses a word the specification uses nowhere else',
    )
    lined = Site("SITE::2", (term,), term.about, (), "hash-2", 1.0, 0)
    limits = load_gap_rules(ontology=load_ontology()).limits
    investigated = Investigated(InvestigationResult(), shown_fragment_ids=(orders, payments))
    view = SiteView.of(mini.snapshot(), lined, investigated, limits)
    elsewhere = report(orders, payments, witness=(WitnessRef(fragment_id=orders, quote=LINE),))
    half = WitnessRef(fragment_id=payments, quote=OTHER[: len(OTHER) // 2])
    on_line = report(orders, payments, witness=(half,))

    assert validate_report(view, elsewhere).failures == ["witness_off_seed"]
    assert validate_report(view, on_line).failures == ["term_not_named"]
    named = on_line.model_copy(update={"title": "Which payments does the review hold?"})
    assert not {"witness_off_seed", "term_not_named"} & set(validate_report(view, named).failures)
    assert validate_report(view_of(mini, orders, payments), elsewhere).failures == []


def test_each_defect_fails_its_check() -> None:
    mini, orders, payments = graph()
    view = view_of(mini, orders, payments)
    good = report(orders, payments)

    def failures(**changes: Any) -> list[str]:
        return validate_report(view, good.model_copy(update=changes)).failures

    assert failures(kind=None) == ["kind_missing"]
    assert failures(about=tuple(f"REQ::BR::REVIEW{n}" for n in range(30))) == ["about_empty"]
    assert failures(witness=(WitnessRef(fragment_id=orders, quote="Nope."),)) == ["witness_empty"]
    assert failures(question="Which amount sends an order to review.") == ["question_form"]
    assert failures(title="short") == ["title_length"]
    assert failures(options=good.options[:1]) == ["options_count"]
    assert failures(options=tuple(item.model_copy(update={"recommended": True}) for item in good.options)) == [
        "options_recommended"
    ]
    assert failures(options=(good.options[0], good.options[1].model_copy(update={"label": "a: 500 eur"}))) == [
        "options_labels"
    ]
    twice = good.options[0].model_copy(update={"edits": good.options[0].edits * 2})
    assert failures(options=(twice, good.options[1])) == ["option_dropped", "options_count", "options_recommended"]
    long_label = good.options[1].model_copy(update={"label": "x" * 200})
    assert "option_dropped" in failures(options=(good.options[0], long_label))
    no_edits = good.options[1].model_copy(update={"edits": ()})
    assert "option_dropped" in failures(options=(good.options[0], no_edits))
    note = validate_report(
        view, good.model_copy(update={"severity": "info", "about": (), "witness": (), "options": ()})
    )
    assert note.failures == [] and note.report is not None
    many = view_of(mini, orders, payments, shown_spec_ids=tuple(f"REQ::BR::REVIEW{n}" for n in range(30)))
    assert validate_report(many, good.model_copy(update={"about": ("REQ::BR::REVIEW",) * 1})).failures == []


# The checker


async def test_the_checker_decides_verdicts_failures_and_duplicate_of() -> None:
    mini, orders, payments = graph()
    known = StoredGap(gap_id="GAP::1", props={"status": "open", "signature": "s"})
    check = checker(mini, gaps=[known])
    at = site(orders, payments)

    deferred = await check.check(at, Investigated(InvestigationResult(error="llm_exhausted")))
    not_spec = await check.check(
        at, result(mini, orders, payments, GapReport(verdict="not_spec", not_spec_reason="A ticket."))
    )
    duplicate = await check.check(
        at, result(mini, orders, payments, GapReport(verdict="duplicate_of", duplicate_of="GAP::1"))
    )
    unknown = await check.check(
        at, result(mini, orders, payments, GapReport(verdict="duplicate_of", duplicate_of="GAP::2"))
    )
    gap = await check.check(at, result(mini, orders, payments, report(orders, payments)))

    assert (deferred.outcome, deferred.warnings) == ("deferred", ("llm_exhausted",))
    assert (
        not_spec.outcome == "not_spec"
        and not_spec.report is not None
        and not_spec.report.not_spec_reason == "A ticket."
    )
    assert (duplicate.outcome, duplicate.gap_id) == ("duplicate", "GAP::1")
    assert (unknown.outcome, unknown.rejected) == ("not_a_gap", ("duplicate_of",))
    assert gap.outcome == "gap" and Checked.from_payload(gap.payload()) == gap


async def test_a_repairable_report_gets_one_repair_call() -> None:
    mini, orders, payments = graph()
    good, broken = report(orders, payments), report(orders, payments)
    broken = broken.model_copy(update={"options": broken.options[:1]})
    gateway = RecordedGapGateway(recordings={}).handle(
        REPAIR_PROMPT, lambda _request: {"action": "report", "report": good.model_dump(mode="json")}
    )
    check = checker(mini, gateway, refute=False)

    repaired = await check.check(site(orders, payments), result(mini, orders, payments, broken))

    assert repaired.outcome == "gap" and "repaired" in repaired.warnings
    (call,) = gateway.calls_of("gap_investigate")
    assert "options_count" in str(call.messages[1]["content"]) and check.usage.calls == {"gap_investigate": 1}

    failing = RecordedGapGateway(recordings={}).handle(REPAIR_PROMPT, _raise)
    deferred = await checker(mini, failing).check(site(orders, payments), result(mini, orders, payments, broken))
    assert deferred.outcome == "deferred" and "llm_exhausted" in deferred.warnings

    still = RecordedGapGateway(recordings={}).handle(
        REPAIR_PROMPT, lambda _request: {"action": "report", "report": broken.model_dump(mode="json")}
    )
    kept = await checker(mini, still).check(site(orders, payments), result(mini, orders, payments, broken))
    assert kept.outcome == "gap" and kept.report is not None and kept.report.options == ()
    assert "options_kept_without_failing" in kept.warnings and kept.rejected == ()


def test_options_that_fail_are_kept_when_they_still_pass_as_a_set() -> None:
    _, orders, payments = graph()
    base = report(orders, payments)
    third = option("C: 750 EUR", orders, LINE)

    assert kept_options(base.model_copy(update={"options": (*base.options, third)})) == (*base.options, third)
    assert kept_options(base.model_copy(update={"options": base.options[:1]})) == ()
    two_recommended = (base.options[0], base.options[0].model_copy(update={"label": "B", "recommended": True}))
    assert kept_options(base.model_copy(update={"options": two_recommended})) == ()


def test_a_quote_with_spaced_code_or_trailing_junk_is_found_by_its_words() -> None:
    text = "Errors are on `slug` ; a `name` longer than 250 characters fails with `INVALID` on the field name."

    assert loose_match(text, "a `name` longer than 250 characters fails with `INVALID` on the field name.") is not None
    assert loose_match(text, 'a name longer than 250 characters fails with INVALID on the field name."}],') == (
        "a `name` longer than 250 characters fails with `INVALID` on the field name."
    )
    assert loose_match(text, "a name longer than 250 characters is accepted without any error at all") is None
    assert loose_match(text, "Errors are on slug") is None


async def test_a_repair_that_drops_the_kind_keeps_the_investigated_kind() -> None:
    mini, orders, payments = graph()
    good, broken = report(orders, payments), report(orders, payments)
    broken = broken.model_copy(update={"options": broken.options[:1]})
    unclassified = good.model_copy(update={"kind": None, "severity": None}).model_dump(mode="json")
    gateway = RecordedGapGateway(recordings={}).handle(
        REPAIR_PROMPT, lambda _request: {"action": "report", "report": unclassified}
    )

    repaired = await checker(mini, gateway).check(site(orders, payments), result(mini, orders, payments, broken))

    assert repaired.outcome == "gap" and repaired.report is not None
    assert (repaired.report.kind, repaired.report.severity) == (good.kind, good.severity)


def _raise(request: ScriptedRequest) -> Any:
    raise LLMError("exhausted", prompt=request.prompt)


async def test_duplicates_by_suppression_and_by_a_similar_question() -> None:
    mini, orders, payments = graph()
    good = report(orders, payments)
    at = site(orders, payments)
    records = MemoryGapRecords()
    await records.suppress(
        PROJECT,
        SuppressionRow(
            signature=report_signature(at, good),
            question="q",
            reason="not a gap",
            dismissed_by="u",
            dismissed_at=datetime.fromisoformat(AT),
        ),
    )
    suppressed = await checker(mini, records=records).check(at, result(mini, orders, payments, good))
    assert (suppressed.outcome, suppressed.gap_id) == ("duplicate", None) and "suppressed" in suppressed.warnings

    link = StoredLink("ABOUT", "REQ::BR::REVIEW", "u", "BusinessRule", "Review", "k")
    open_gap = StoredGap(
        gap_id="GAP::OPEN", props={"status": "open", "question": "What is the review limit?"}, about=(link,)
    )
    gateway = RecordedGapGateway(recordings={}).relate(open_gap.props["question"], 0.95, texts=[good.question])
    similar = await checker(mini, gateway, gaps=[open_gap]).check(at, result(mini, orders, payments, good))
    assert (similar.outcome, similar.gap_id) == ("duplicate", "GAP::OPEN")

    distant = RecordedGapGateway(recordings={}).relate(open_gap.props["question"], 0.5, texts=[good.question])
    assert (
        await checker(mini, distant, gaps=[open_gap]).check(at, result(mini, orders, payments, good))
    ).outcome == "gap"

    class NoEmbeddings(RecordedGapGateway):
        async def embed(self, texts: Any) -> Any:
            del texts
            raise GraphError("llm_exhausted")

    failed = await checker(mini, NoEmbeddings(recordings={}), gaps=[open_gap]).check(
        at, result(mini, orders, payments, good)
    )
    assert failed.outcome == "gap"
    joined = await checker(mini, gateway, gaps=[open_gap]).check(
        site(orders, payments, gap_id="GAP::OPEN"), result(mini, orders, payments, good)
    )
    assert joined.outcome == "gap"


async def test_a_gap_quoting_the_same_line_is_asked_whether_it_is_the_same_decision() -> None:
    mini, orders, payments = graph()
    good = report(orders, payments)
    at = site(orders, payments)
    elsewhere = StoredLink("ABOUT", "REQ::FR::HIDDEN", "u", "FunctionalRequirement", "Hidden", "k")
    cite = StoredCite(fragment_id=orders, document_id=None, quote=LINE, edge_key="c")
    open_gap = StoredGap(
        gap_id="GAP::LINE",
        props={"status": "open", "question": "Which amount triggers a review?", "why": "Two limits."},
        about=(elsewhere,),
        cites=(cite,),
    )
    asked: list[ScriptedRequest] = []

    def answering(*, same: bool) -> Any:
        def answer(request: ScriptedRequest) -> Any:
            asked.append(request)
            return {"same": same, "confidence": 0.9, "reason": "One limit decides both."}

        return answer

    def gateway(score: float, *, same: bool) -> Any:
        return (
            RecordedGapGateway(recordings={})
            .relate(open_gap.props["question"], score, texts=[good.question])
            .handle(DUPLICATE_PROMPT, answering(same=same))
        )

    same = await checker(mini, gateway(0.7, same=True), gaps=[open_gap]).check(at, result(mini, orders, payments, good))
    other = await checker(mini, gateway(0.7, same=False), gaps=[open_gap]).check(
        at, result(mini, orders, payments, good)
    )
    asks_before = len(asked)
    far = await checker(mini, gateway(0.4, same=True), gaps=[open_gap]).check(at, result(mini, orders, payments, good))

    assert (same.outcome, same.gap_id) == ("duplicate", "GAP::LINE") and other.outcome == "gap"
    assert far.outcome == "gap" and len(asked) == asks_before == 2
    assert "Which amount triggers a review?" in str(asked[0].messages[1]["content"])
    assert witness_lines(mini.snapshot(), orders, LINE) == witness_lines(mini.snapshot(), orders, "1,000 EUR")
    assert witness_lines(mini.snapshot(), orders, "Not in the text.") == set()


async def test_a_pointer_goes_to_the_second_check() -> None:
    mini, orders, payments = graph()
    pointer = Quote(fragment_id=orders, quote=LINE)
    missing = report(orders, payments, kind="missing", pointer=pointer, options=())
    contradicted = site(orders, payments)
    at = dataclasses.replace(contradicted, seeds=(dataclasses.replace(contradicted.seeds[0], kind="missing"),))
    asks: list[ScriptedRequest] = []

    def judge(request: ScriptedRequest) -> Any:
        asks.append(request)
        if len(asks) == 1:
            return {"entailed": False, "consistent": False, "confidence": 0, "reason": "", "find_words": "review limit"}
        return {"entailed": True, "consistent": True, "confidence": 0.9, "reason": "Stated.", "find_words": None}

    gateway = RecordedGapGateway(recordings={}).handle(JUDGE_PROMPT, judge)
    check = checker(mini, gateway, refute=False)

    confirmed = await check.check(at, result(mini, orders, payments, missing))

    assert confirmed.pointer and confirmed.judge is not None and confirmed.judge["find_words"] == "review limit"
    assert len(asks) == 2 and "retrieved lines" in str(asks[1].messages[1]["content"])
    assert check.usage.calls == {"gap_judge": 2}
    low = RecordedGapGateway(recordings={}).handle(
        JUDGE_PROMPT,
        lambda _r: {"entailed": True, "consistent": True, "confidence": 0.84, "reason": "", "find_words": None},
    )
    unconfirmed = await checker(mini, low).check(at, result(mini, orders, payments, missing))
    assert not unconfirmed.pointer and "pointer_not_confirmed" in unconfirmed.warnings
    failing = RecordedGapGateway(recordings={}).handle(JUDGE_PROMPT, _raise)
    assert (await checker(mini, failing).check(at, result(mini, orders, payments, missing))).outcome == "deferred"
    contradiction = report(orders, payments, pointer=pointer)
    no_judge = RecordedGapGateway(recordings={})
    assert not (await checker(mini, no_judge).check(at, result(mini, orders, payments, contradiction))).pointer
    relabelled = await checker(mini, no_judge).check(contradicted, result(mini, orders, payments, missing))
    assert not relabelled.pointer  # a contradiction seed gets no pointer, whatever kind the report names
    assert [call.prompt for call in no_judge.calls_of("gap_judge")] == [REFUTE_PROMPT, REFUTE_PROMPT]
    found = ReadResult(read="find_fragments", items=({"text": LINE},))
    assert "retrieved lines" in str(judge_messages(missing, found)[1]["content"])


async def test_a_gap_the_specification_already_answers_becomes_not_a_gap_with_the_answering_line() -> None:
    mini, orders, payments = graph()
    missing = report(orders, payments, kind="missing")
    at = site(orders, payments)
    asked: list[ScriptedRequest] = []

    def answering(quote: str | None, confidence: float = 0.9) -> Any:
        def answer(request: ScriptedRequest) -> Any:
            asked.append(request)
            fragment = orders if quote else None
            return {"answered": True, "fragment_id": fragment, "quote": quote, "confidence": confidence, "reason": "x"}

        return answer

    def run(quote: str | None, confidence: float = 0.9, **fields: Any) -> Any:
        gateway = RecordedGapGateway(recordings={}).handle(REFUTE_PROMPT, answering(quote, confidence))
        return checker(mini, gateway, **fields).check(at, result(mini, orders, payments, missing))

    answered = await run("Orders are shipped once paid.")

    assert answered.outcome == "not_a_gap" and "answered_elsewhere" in answered.warnings
    assert answered.report is not None and answered.report.pointer == Quote(
        fragment_id=orders, quote="Orders are shipped once paid."
    )
    assert "Which amount sends an order to review?" in str(asked[0].messages[1]["content"])
    assert (await run("A line nobody wrote anywhere in the text.")).outcome == "gap"  # the line must be found
    assert (await run("Orders are shipped once paid.", 0.84)).outcome == "gap"  # below min_confidence
    assert (await run(LINE)).outcome == "gap"  # the gap's own witness line: two readings of one line
    asks = len(asked)
    assert (await run("Orders are shipped once paid.", refute=False)).outcome == "gap" and len(asked) == asks
    failing = RecordedGapGateway(recordings={}).handle(REFUTE_PROMPT, _raise)
    assert (await checker(mini, failing).check(at, result(mini, orders, payments, missing))).outcome == "gap"
    spec = SpecText("the whole specification", (orders, payments), 5)
    whole = refute_messages(missing, mini.snapshot(), spec)
    assert whole[0]["content"].endswith("the whole specification") and "section" not in whole[1]["content"]
    sections = refute_messages(missing, mini.snapshot(), None)
    assert OTHER in sections[1]["content"]  # without the specification: the witness's sections
    conventions = refute_messages(missing, mini.snapshot(), SpecText("the conventions", (payments,), 3, whole=False))
    assert conventions[0]["content"].endswith("the conventions")  # the conventions in front ...
    assert OTHER in conventions[1]["content"]  # ... and still the witness's sections


# Routing


def test_a_report_about_out_of_scope_nodes_routes_as_an_info_note() -> None:
    mini, orders, payments = graph()
    routed = route_report(report(orders, payments, severity="minor", about=("MOD::LEGACY",)), mini.snapshot())
    assert routed.route is None and routed.severity == "info"
    assert routed_payload(routed) == {
        "severity": "info",
        "route": None,
        "mode": None,
        "reasons": ["info"],
        "gates": {},
        "confidence": None,
    }


@pytest.mark.parametrize("resolution", ["answered", "ai_answered", "follow_up", "pointer"])
async def test_a_new_report_repeating_a_resolved_gap_is_its_duplicate(resolution: str) -> None:
    mini, orders, payments = graph()
    good = report(orders, payments)
    link = StoredLink("ABOUT", "REQ::BR::REVIEW", "u", "BusinessRule", "Review", "k")
    resolved = StoredGap(
        gap_id="GAP::DONE",
        props={"status": "resolved", "resolution": resolution, "question": "What is the review limit?"},
        about=(link,),
    )
    gateway = RecordedGapGateway(recordings={}).relate(resolved.props["question"], 0.95, texts=[good.question])

    repeated = await checker(mini, gateway, gaps=[resolved]).check(
        site(orders, payments), result(mini, orders, payments, good)
    )
    # A site that re-checks a gap (a follow-up's or a raised gap's) is never the duplicate of a resolved one.
    joined = await checker(mini, gateway, gaps=[resolved]).check(
        site(orders, payments, gap_id="GAP::FOLLOW"), result(mini, orders, payments, good)
    )

    assert (repeated.outcome, repeated.gap_id) == ("duplicate", "GAP::DONE")
    assert joined.outcome == "gap"
