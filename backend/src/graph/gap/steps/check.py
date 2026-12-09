"""The check of a site, a phase of the step ``investigate``: validate the investigation's report in code before anything
is written (docs/graph/gap/investigation.md "Checks", "Second check", "Pointer answers"; FR-GINV-05, FR-GINV-06,
FR-GINV-07, FR-GRUN-04, NFR-GSEC-01). The run checks each site against the gaps in the graph at that moment, so a
gap an earlier site of the run recorded is matched like any other.

Per investigated site:

- A failed investigation (an error, or no report) defers the site to the next run (FR-GRUN-04).
- ``not_a_gap`` and ``not_spec`` become those outcomes; ``duplicate_of`` names an existing gap (else the report is
  rejected).
- A ``gap`` report passes ``validate_report``: ids resolve to active spec nodes and were shown by the pack or a read
  (no new ids), witness, basis and pointer quotes snap to their shown, active fragment, the text fields fit their
  limits (cut at a sentence boundary when over by at most 10 %), the options number ``options_min`` to
  ``options_max`` with exactly one recommended and distinct labels, and every edit's anchor resolves
  (``check_edit``). A failed id, quote or edit is dropped with a warning; a report left without an ``ABOUT`` node or
  a witness or with a text it cannot fit is rejected. An options or edit-anchor failure is repairable once: one
  repair call through ``gap_investigate`` (prompt ``gap.investigate.<rev>.repair``) with the failures and the
  fragments the report names, then the checks again; when the options still fail, the gap is kept with the options
  that pass as a set, or with none (``kept_options``). A quote is found as written, without a copied line number,
  or by its words (``loose_match``: the fragment's own span is kept).
- Duplicates: a signature some open or resolved gap has is that gap (the site's record re-checks it); a dismissed
  signature (``GapRecords.suppressed``) is dropped; a question whose embedding has cosine at least
  ``DUPLICATE_COSINE`` with the question of an open gap whose ``ABOUT`` set overlaps becomes ``duplicate`` of that gap
  (FR-GINV-06). A report that would be a new gap (its site joined none) is compared with the resolved gaps too, so
  a reworded repeat of an answered question is that gap's duplicate, not a new gap.
- A pointer (a stated line that already answers the gap) goes to the second check (gateway role ``gap_judge``),
  which sees only the question, the witness quotes and the pointer line; the pointer is confirmed when the judge
  finds it entailed and consistent with confidence at least ``routing.gates.min_confidence`` (FR-GINV-07). A
  contradiction never gets a pointer.
- A new gap that could be answered by AI (``route.ai_candidate``: ``minor``, a kind of ``routing.ai_kinds``, AI answers
  on, a recommended option with a basis quote, the local gate holding) goes to the second check of an AI answer
  (prompt ``AI_ANSWER_PROMPT``), which sees only the witness quotes, the recommended option's basis quotes and its
  edits (answers.md "Gates"); the site's route decides with its answer. A failed call is no answer: the gap is routed
  ``ask`` (``ai_judge_failed``), never deferred.

A rejected report gives the outcome ``not_a_gap`` with the failed checks (``rejected``); the site's record logs them
and caches the verdict, so the same inputs are not investigated again. A model failure in a repair or a judge call
defers the site. Only what passed is passed on: the record writes nothing the checks did not keep (NFR-GSEC-01).
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import cached_property
from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from graph.core.errors import GraphError, LLMError
from graph.core.llm.gateway import estimate_tokens, untrusted
from graph.gap.gaps import StoredGap
from graph.gap.identity import normalise_quote
from graph.gap.models import Edit, EditTarget, GapReport, Quote, ReadResult, ReportOption, WitnessRef
from graph.gap.names import SiteOutcome
from graph.gap.ports import GapRecords
from graph.gap.prompts import (
    AI_ANSWER_PROMPT,
    DUPLICATE_PROMPT,
    JUDGE_PROMPT,
    REFUTE_PROMPT,
    REPAIR_PROMPT,
    prompt_text,
)
from graph.gap.rules import Gates
from graph.gap.services.vector_similarity import cosine
from graph.gap.settings import GapLimits
from graph.gap.steps.investigate import FinalTurn, Investigated, report_of
from graph.gap.steps.reads import GraphSiteReads, cut_items
from graph.gap.steps.route import ai_candidate, recommended
from graph.gap.steps.sites import Site, line_bound, listed_terms
from graph.gap.steps.snapshot import GraphSnapshot
from graph.gap.steps.spec_text import SpecText, cited_rule, linked_parts, rule_nodes, section_parts, shown_fragments
from logger.logger import WARNING, get_logger, log_event

logger = get_logger(__name__)

TITLE_CHARS: Final = (8, 160)
QUESTION_CHARS: Final = (10, 1000)
WHY_CHARS: Final = (0, 2000)
AI_REASON_CHARS: Final = (0, 500)
NOT_SPEC_REASON_CHARS: Final = (0, 300)
LABEL_CHARS: Final = (3, 120)
DETAIL_CHARS: Final = (0, 600)
EDIT_TEXT_CHARS: Final = (1, 2000)
QUOTE_CHARS: Final = 400
ABOUT_MAX: Final = 20
IMPACTS_MAX: Final = 20
WITNESS_MAX: Final = 6
EDITS_MAX: Final = 6
BASIS_MAX: Final = 6
OVER_SHARE: Final = 0.10
"""A text over its limit by at most this share is cut at a sentence boundary; a longer one fails."""
DUPLICATE_COSINE: Final = 0.9
DUPLICATE_ASK_COSINE: Final = 0.6
"""A candidate with a question cosine at least this goes to the same-decision question."""
DUPLICATE_ASKS: Final = 2
"""At most this many same-decision questions per report."""
JUDGE_CALL_CLASS: Final = "judge"
REPAIR_CALL_CLASS: Final = "extraction"
INVESTIGATE_ROLE: Final = "gap_investigate"
JUDGE_ROLE: Final = "gap_judge"
OPEN_STATUSES: Final = frozenset({"open", "answered", "applying"})
RESOLVED: Final = "resolved"
REPAIRABLE: Final = frozenset({"options_count", "options_recommended", "options_labels", "option_dropped"})
OPTIONS_KEPT_MIN: Final = 2
"""The fewest options a report kept after failed option checks still offers (else it offers none)."""
_SENTENCE_END: Final = re.compile(r"[.!?](?=\s|$)")
_LINE_NUMBER: Final = re.compile(r"^[ \t]*(?:\d+|-):[ \t]", re.MULTILINE)
"""The line-number prefix the investigation shows before each fragment line (``investigate`` text blocks)."""
_WORD: Final = re.compile(r"\w{3,}")
_LOOSE_SPLIT: Final = re.compile(r"[\s`]+")
_LOOSE_GAP: Final = r"[\s`]*"
_TRAILING_JUNK: Final = " \t\n\"'}]),;/\\"
_LOOSE_MARKS: Final = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"'})
LOOSE_MIN_SHARE: Final = 0.8
"""A loose quote match keeps at least this share of the quote's words."""
LOOSE_MIN_CHARS: Final = 40
"""A loose quote match is at least this many characters long."""
_HEADING: Final = re.compile(r"^\s{0,3}#", re.MULTILINE)
_VERDICT_OUTCOMES: Final[dict[str, SiteOutcome]] = {"not_a_gap": "not_a_gap", "not_spec": "not_spec"}


def fit(text: str, limits: tuple[int, int]) -> str | None:
    """``text`` stripped and within ``limits`` (min, max characters): as it is, cut at the last sentence end (else word
    break) inside the maximum when it is over by at most ``OVER_SHARE``, or None."""

    low, high = limits
    clean = text.strip()
    if len(clean) < low:
        return None
    if len(clean) <= high:
        return clean
    if len(clean) > high * (1 + OVER_SHARE):
        return None
    head = clean[:high]
    ends = [match.end() for match in _SENTENCE_END.finditer(head)]
    cut = ends[-1] if ends else head.rfind(" ")
    found = head[:cut].strip() if cut > 0 else ""
    return found if len(found) >= low else None


def snaps(snapshot: GraphSnapshot, fragment_id: str | None, quote: str | None) -> bool:
    """The quote is found in the active fragment's text (whitespace and quote marks normalised)."""

    if fragment_id is None or not quote or not quote.strip():
        return False
    fragment = snapshot.fragments.get(fragment_id)
    return fragment is not None and normalise_quote(quote) in normalise_quote(fragment.text)


def unnumbered(text: str) -> str:
    """``text`` without the line-number prefixes the investigation input puts before each fragment line."""

    return _LINE_NUMBER.sub("", text)


def grounded(snapshot: GraphSnapshot, fragment_id: str | None, quote: str | None) -> str | None:
    """The quote as found in the fragment: as given, else without the line-number prefixes a model copied from the
    input, else the fragment's own text that the quote's words match (``loose_match``); None when none snaps."""

    if quote is None:
        return None
    if snaps(snapshot, fragment_id, quote):
        return quote.strip()
    bare = unnumbered(quote)
    if bare != quote and snaps(snapshot, fragment_id, bare):
        return bare.strip()
    fragment = snapshot.fragments.get(fragment_id) if fragment_id is not None else None
    return None if fragment is None else loose_match(fragment.text, bare)


def loose_match(text: str, quote: str) -> str | None:
    """The span of ``text`` the quote's words match in order, with any whitespace, backticks and quote marks between
    them (the parser spaces inline code differently from the source); when the whole quote is not found, its longest
    leading part of at least ``LOOSE_MIN_SHARE`` of its words and ``LOOSE_MIN_CHARS`` characters is (a model appends
    JSON or its own words). The span is the fragment's own text, so it snaps; None when nothing is found."""

    plain = text.translate(_LOOSE_MARKS)
    trimmed = quote.translate(_LOOSE_MARKS).rstrip(_TRAILING_JUNK)
    words = [word for word in _LOOSE_SPLIT.split(trimmed) if word]
    shortest = max(1, math.ceil(len(words) * LOOSE_MIN_SHARE))
    for count in range(len(words), shortest - 1, -1):
        head = words[:count]
        if sum(len(word) for word in head) + count - 1 < LOOSE_MIN_CHARS:
            return None
        found = re.search(_LOOSE_GAP.join(re.escape(word) for word in head), plain)
        if found is not None:
            return text[found.start() : found.end()].strip()
    return None


def focused(quote: str, focus: str) -> str:
    """A found quote within ``QUOTE_CHARS``: as it is, else the run of its whole sentences within the limit that shares
    the most words with ``focus`` (the gap's title, question and why; the earliest on a tie), else its start cut at a
    word break. Every result is a part of the quote, so it still snaps."""

    if len(quote) <= QUOTE_CHARS:
        return quote
    starts = [0, *(match.end() for match in _SENTENCE_END.finditer(quote) if match.end() < len(quote))]
    sentences = [quote[a:b].strip() for a, b in zip(starts, [*starts[1:], len(quote)], strict=True)]
    wanted = {word.casefold() for word in _WORD.findall(focus)}
    best, best_score = "", -1
    for first in range(len(sentences)):
        text = ""
        for sentence in sentences[first:]:
            joined = f"{text} {sentence}".strip()
            if len(joined) > QUOTE_CHARS:
                break
            text = joined
            score = len(wanted & {word.casefold() for word in _WORD.findall(text)})
            if score > best_score or (score == best_score and len(text) > len(best) and first == 0):
                best, best_score = text, score
    if best:
        return best
    head = quote[:QUOTE_CHARS]
    cut = head.rfind(" ")
    return head[:cut].rstrip() if cut > 0 else head


def anchor_line(snapshot: GraphSnapshot, fragment_id: str, anchor: str) -> str | None:
    """The one line of the fragment the anchor quote names (equal to it, or the only line containing it; a copied
    line-number prefix ignored), or None."""

    found = _anchor_line(snapshot, fragment_id, anchor)
    bare = unnumbered(anchor)
    return found if found is not None or bare == anchor else _anchor_line(snapshot, fragment_id, bare)


def _anchor_line(snapshot: GraphSnapshot, fragment_id: str, anchor: str) -> str | None:
    wanted = normalise_quote(anchor)
    if not wanted:
        return None
    lines = [normalise_quote(line.text) for line in snapshot.fragment_lines(fragment_id)]
    if wanted in lines:
        return wanted
    holding = [line for line in lines if wanted in line]
    return holding[0] if len(holding) == 1 else None


@dataclass
class SiteView:
    """What the checks know of one site: the snapshot, the ids shown to the investigator and the site's seeds."""

    snapshot: GraphSnapshot
    site: Site
    shown_spec_ids: frozenset[str]
    shown_fragment_ids: frozenset[str]
    limits: GapLimits

    @classmethod
    def of(cls, snapshot: GraphSnapshot, site: Site, investigated: Investigated, limits: GapLimits) -> SiteView:
        seeds_ids = {spec_id for seed in site.seeds for spec_id in (*seed.about, *seed.context)}
        seeds_fragments = {item.fragment_id for seed in site.seeds for item in seed.witness if item.fragment_id}
        return cls(
            snapshot=snapshot,
            site=site,
            shown_spec_ids=frozenset({*seeds_ids, *site.about, *site.context, *investigated.shown_spec_ids}),
            shown_fragment_ids=frozenset({*seeds_fragments, *investigated.shown_fragment_ids}),
            limits=limits,
        )

    @cached_property
    def rules(self) -> dict[str, tuple[str, ...]]:
        return rule_nodes(self.snapshot)

    def shown(self, spec_id: str, *, by_rule: bool = False) -> bool:
        """Whether the investigator saw the node: listed in its input; for a node named by its document rule id
        (``resolved``), also grounded in a fragment it was shown, since it read that rule's text."""

        node = self.snapshot.nodes.get(spec_id)
        if node is None:
            return False
        if spec_id in self.shown_spec_ids:
            return True
        return by_rule and any(line.fragment_id in self.shown_fragment_ids for line in self.snapshot.lines(node))

    def resolved(self, spec_id: str) -> tuple[str, ...]:
        """The node ids a reported id names: itself when it is a node, else the nodes of the document rule it cites
        (``feeds.md POL-7`` names the nodes grounded on POL-7's lines); empty when it names none."""

        if spec_id in self.snapshot.nodes:
            return (spec_id,)
        rule = cited_rule(spec_id)
        return self.rules.get(rule, ()) if rule is not None else ()

    def fragment_ok(self, fragment_id: str | None) -> bool:
        return (
            fragment_id is not None
            and fragment_id in self.shown_fragment_ids
            and fragment_id in self.snapshot.fragments
        )

    def quote(self, fragment_id: str | None, quote: str | None, focus: str = "") -> str | None:
        """The quote to keep: found in a shown, active fragment (``grounded``) and fitted to ``QUOTE_CHARS``
        (``focused``, the part that best matches ``focus``); None when it is not found."""

        if not self.fragment_ok(fragment_id):
            return None
        found = grounded(self.snapshot, fragment_id, quote)
        return None if found is None else focused(found, focus)


@dataclass
class Validation:
    """The outcome of ``validate_report``: the kept report, warnings, and the checks that failed."""

    report: GapReport | None
    warnings: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    fallback: GapReport | None = None
    """When only the options fail: the report with the options that pass as a set, or with none (``kept_options``)."""

    @property
    def repairable(self) -> bool:
        return bool(self.failures) and set(self.failures) <= REPAIRABLE


def _ids(view: SiteView, ids: Sequence[str], limit: int, name: str, warnings: list[str]) -> tuple[str, ...] | None:
    kept: list[str] = []
    for given in dict.fromkeys(ids):
        found = view.resolved(given)
        if not found:
            warnings.append(f"{name}_unresolved")
            continue
        by_rule = found != (given,)
        if by_rule:
            warnings.append(f"{name}_by_rule")
        shown = [spec_id for spec_id in found if view.shown(spec_id, by_rule=by_rule)]
        if not shown:
            warnings.append(f"{name}_not_shown")
        kept += [spec_id for spec_id in shown if spec_id not in kept]
    if len(kept) > limit:
        if len(kept) > limit * (1 + OVER_SHARE):
            return None
        warnings.append(f"{name}_cut")
        kept = kept[:limit]
    return tuple(kept)


def on_seed_lines(site: Site, witness: Sequence[WitnessRef]) -> bool:
    """Whether a report may stand on ``witness``: always, unless the site is ``line_bound``; then a witness quote
    shares a line with a seed's witness (a site that lists phrases reports one of them, not another problem of the
    sections it shows)."""

    if not line_bound(site.seeds):
        return True
    lines = {
        (item.fragment_id, normalise_quote(item.quote))
        for seed in site.seeds
        for item in seed.witness
        if item.fragment_id and item.quote
    }
    for ref in witness:
        quote = normalise_quote(ref.quote or "")
        if quote and any(fragment == ref.fragment_id and (quote in line or line in quote) for fragment, line in lines):
            return True
    return False


def names_a_term(site: Site, report: GapReport) -> bool:
    """Whether a report of a ``line_bound`` site names one of its listed words in its title or question (on the line
    of a phrase is not enough: the line may hold another problem, and its why may quote the phrase in passing)."""

    if not line_bound(site.seeds):
        return True
    text = f"{report.title} {report.question}".lower()
    return any(re.search(rf"\b{re.escape(word)}\b", text) for word in listed_terms(site.seeds))


def focus_of(report: GapReport) -> str:
    """The words a long quote is fitted around: the gap's title, question and why."""

    return f"{report.title} {report.question} {report.why}"


def _witness_ref(view: SiteView, ref: WitnessRef, focus: str) -> WitnessRef | None:
    """The entry as one kind of evidence: its quote when it snaps, else its fact when that names a seed's graph fact
    (a model may fill both fields of one entry); None when neither holds."""

    quote = view.quote(ref.fragment_id, ref.quote, focus)
    if quote is None and ref.quote is not None and "\n" in ref.quote.strip():
        # A quote over several lines that does not snap as a whole (a line changed, JSON appended): its longest line
        # that snaps.
        lines = sorted((line for line in ref.quote.strip().splitlines() if line.strip()), key=len, reverse=True)
        quote = next((found for line in lines if (found := view.quote(ref.fragment_id, line, focus))), None)
    if quote is not None:
        return WitnessRef(fragment_id=ref.fragment_id, quote=quote)
    fact = ref.fact
    if fact is not None and 0 <= fact < len(view.site.seeds) and any(i.fact for i in view.site.seeds[fact].witness):
        return WitnessRef(fact=fact)
    return None


def _witness(view: SiteView, report: GapReport, warnings: list[str]) -> tuple[WitnessRef, ...]:
    kept: list[WitnessRef] = []
    focus = focus_of(report)
    for ref in report.witness:
        found = _witness_ref(view, ref, focus)
        if found is None:
            warnings.append("witness_dropped")
        elif found not in kept:
            kept.append(found)
    return tuple(kept[:WITNESS_MAX])


def _quotes(view: SiteView, quotes: Sequence[Quote], warnings: list[str], name: str, focus: str) -> tuple[Quote, ...]:
    kept = []
    for item in quotes:
        quote = view.quote(item.fragment_id, item.quote, focus)
        if quote is not None:
            kept.append(item.model_copy(update={"quote": quote}))
        else:
            warnings.append(f"{name}_dropped")
    return tuple(kept[:BASIS_MAX])


def without_leading_headings(text: str) -> str:
    """``text`` without the Markdown heading lines it starts with: a model often repeats the section's heading (which
    belongs in ``target.heading``) as the first line of the text; a heading further down is still refused."""

    lines = text.strip().splitlines()
    while lines and (_HEADING.match(lines[0]) or not lines[0].strip()):
        lines.pop(0)
    return "\n".join(lines)


def check_edit(view: SiteView, edit: Edit, report: GapReport) -> tuple[Edit | None, str | None]:
    """One edit of an option against investigation.md "Options and edits" and answers.md "Edits": the kept edit (text
    fitted), or None and the failed rule."""

    text = fit(without_leading_headings(edit.text), EDIT_TEXT_CHARS)
    failed = "edit_text_length" if text is None else "edit_text_heading" if _HEADING.search(text) else None
    if failed is None:
        failed = _document_target(edit) if edit.placement == "document" else _amend_target(view, edit, report)
    if failed is not None:
        return None, failed
    return edit.model_copy(update={"text": text, "target": _bare_anchor(view, edit)}), None


def _bare_anchor(view: SiteView, edit: Edit) -> EditTarget:
    """The edit's target with an anchor quote that resolves as written: a copied line-number prefix removed, so the
    later steps (answers.py) find the line without it."""

    target = edit.target
    anchor = target.anchor_quote
    if edit.placement != "amend" or not anchor or target.fragment_id is None:
        return target
    if _anchor_line(view.snapshot, str(target.fragment_id), anchor) is not None:
        return target
    return target.model_copy(update={"anchor_quote": unnumbered(anchor).strip()})


def _document_target(edit: Edit) -> str | None:
    """A clarifications-document edit adds a section under a heading."""

    ok = edit.operation == "append_section" and bool((edit.target.heading or "").strip())
    return None if ok else "edit_document_target"


def _amend_target(view: SiteView, edit: Edit, report: GapReport) -> str | None:
    """An amendment names a shown, active fragment and one of its lines; a ``replace`` only a line of the gap."""

    target = edit.target
    if edit.operation == "append_section":
        return "edit_operation"
    if not view.fragment_ok(target.fragment_id) or not target.anchor_quote:
        return "edit_target"
    fragment_id = str(target.fragment_id)
    line = anchor_line(view.snapshot, fragment_id, target.anchor_quote)
    if line is None:
        return "edit_anchor"
    if edit.operation == "replace" and not _replaceable(view, report, fragment_id, line):
        return "edit_replace_outside_gap"
    return None


def _replaceable(view: SiteView, report: GapReport, fragment_id: str, line: str) -> bool:
    """A ``replace`` targets a line the gap cites or a line of a node it is ``ABOUT``."""

    cited = [normalise_quote(ref.quote) for ref in report.witness if ref.fragment_id == fragment_id and ref.quote]
    if any(quote and (quote in line or line in quote) for quote in cited):
        return True
    for spec_id in report.about:
        node = view.snapshot.nodes.get(spec_id)
        if node is None:
            continue
        for item in view.snapshot.lines(node):
            text = normalise_quote(item.text)
            if item.fragment_id == fragment_id and text and (text in line or line in text):
                return True
    return False


def _option(view: SiteView, option: ReportOption, report: GapReport, warnings: list[str]) -> ReportOption | None:
    label = fit(option.label, LABEL_CHARS)
    detail = fit(option.detail, DETAIL_CHARS)
    if label is None or detail is None:
        warnings.append("option_text_length")
        return None
    if not 1 <= len(option.edits) <= EDITS_MAX:
        warnings.append("option_edits_count")
        return None
    edits: list[Edit] = []
    anchors: set[tuple[str, str]] = set()
    for edit in option.edits:
        kept, failed = check_edit(view, edit, report)
        if kept is None:
            warnings.append(str(failed))
            return None
        if kept.placement == "amend":
            key = (str(kept.target.fragment_id), normalise_quote(str(kept.target.anchor_quote)))
            if key in anchors:
                warnings.append("edit_anchor_twice")
                return None
            anchors.add(key)
        edits.append(kept)
    basis = _quotes(view, option.basis, warnings, "basis", f"{option.label} {option.detail}")
    return option.model_copy(update={"label": label, "detail": detail, "edits": tuple(edits), "basis": basis})


def _options(view: SiteView, report: GapReport, warnings: list[str], failures: list[str]) -> tuple[ReportOption, ...]:
    kept = [found for option in report.options if (found := _option(view, option, report, warnings)) is not None]
    if len(kept) < len(report.options):
        failures.append("option_dropped")
    limits = view.limits
    if not limits.options_min <= len(kept) <= limits.options_max:
        failures.append("options_count")
    if sum(1 for option in kept if option.recommended) != 1:
        failures.append("options_recommended")
    if len({option.label.casefold() for option in kept}) != len(kept):
        failures.append("options_labels")
    return tuple(kept)


def kept_classification(original: GapReport, repaired: GapReport) -> GapReport:
    """The repaired report with the original's ``kind`` and ``severity`` where the repair left them out: a repair only
    fixes options and edit anchors, and a missing kind would otherwise reject a gap the investigation classified."""

    return repaired.model_copy(
        update={"kind": repaired.kind or original.kind, "severity": repaired.severity or original.severity}
    )


def validate_report(view: SiteView, report: GapReport) -> Validation:
    """The checks of a ``gap`` report (module docstring); ``failures`` empty means it passed."""

    warnings: list[str] = []
    if report.kind is None:
        return Validation(None, warnings, ["kind_missing"])
    about = _ids(view, report.about, ABOUT_MAX, "about", warnings)
    impacts = _ids(view, report.impacts, IMPACTS_MAX, "impacts", warnings)
    if about is None or impacts is None:
        return Validation(None, warnings, ["ids_length"])
    note = report.severity == "info"  # a run note needs no node and no witness (answers.md "Severity")
    if not about and not note:
        return Validation(None, warnings, ["about_empty"])
    impacts = tuple(spec_id for spec_id in impacts if spec_id not in about)
    witness = _witness(view, report, warnings)
    if (unwitnessed := _unwitnessed(view, report, witness, note=note)) is not None:
        return Validation(None, warnings, [unwitnessed])
    texts = {
        "title": fit(report.title, TITLE_CHARS),
        "question": fit(report.question, QUESTION_CHARS),
        "why": fit(report.why, WHY_CHARS),
        "ai_reason": fit(report.ai_reason, AI_REASON_CHARS),
    }
    failed = [f"{name}_length" for name, value in texts.items() if value is None]
    question = texts["question"]
    if question is not None and not question.endswith("?"):
        failed.append("question_form")
    if failed:
        return Validation(None, warnings, failed)
    pointer = _pointer(view, report, warnings)
    if report.kind not in {seed.kind for seed in view.site.seeds}:
        warnings.append("kind_changed")
    checked = report.model_copy(
        update={**texts, "about": about, "impacts": impacts, "witness": witness, "pointer": pointer, "options": ()}
    )
    return _with_options(view, report, checked, warnings)


def _pointer(view: SiteView, report: GapReport, warnings: list[str]) -> Quote | None:
    """The report's pointer with its quote snapped, None (warning ``pointer_dropped``) when it does not snap."""

    pointer = report.pointer
    if pointer is None:
        return None
    quote = view.quote(pointer.fragment_id, pointer.quote, focus_of(report))
    if quote is None:
        warnings.append("pointer_dropped")
        return None
    return pointer.model_copy(update={"quote": quote})


def _with_options(view: SiteView, report: GapReport, checked: GapReport, warnings: list[str]) -> Validation:
    """The validation of a checked report with its options checked (none for a run note, nor for a pointer that
    came without options); a report whose options fail falls back to the options it keeps."""

    failures: list[str] = []
    if report.severity != "info" and (report.options or checked.pointer is None):
        options = _options(view, checked.model_copy(update={"options": report.options}), warnings, failures)
        checked = checked.model_copy(update={"options": options})
    if not failures:
        return Validation(checked, warnings, failures)
    return Validation(None, warnings, failures, fallback=checked.model_copy(update={"options": kept_options(checked)}))


def _unwitnessed(view: SiteView, report: GapReport, witness: Sequence[WitnessRef], *, note: bool) -> str | None:
    """Why a report other than a run note is not witnessed where its site looks: no witness, a witness off a
    ``line_bound`` site's lines, or no listed word in its title and question; None when it is."""

    if note:
        return None
    if not witness:
        return "witness_empty"
    if not on_seed_lines(view.site, witness):
        return "witness_off_seed"
    if not names_a_term(view.site, report):
        return "term_not_named"
    return None


def kept_options(report: GapReport) -> tuple[ReportOption, ...]:
    """The options of a report whose option checks failed, kept when they still pass as a set (count, exactly one
    recommended, distinct labels: the last option dropped while one too many), else none: the gap is asked without
    proposed answers rather than lost."""

    options = list(report.options)
    while options:
        recommended = sum(1 for option in options if option.recommended)
        labels = {option.label.casefold() for option in options}
        if recommended == 1 and len(labels) == len(options) and len(options) >= OPTIONS_KEPT_MIN:
            return tuple(options)
        if len(options) <= OPTIONS_KEPT_MIN:
            return ()
        options.pop()
    return ()


# Model calls of a site's check: the repair call and the second check


class SameQuestion(BaseModel):
    """The answer of the same-decision question (``DUPLICATE_PROMPT``)."""

    model_config = ConfigDict(extra="forbid")

    same: bool = False
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    reason: str = ""


def witness_lines(snapshot: GraphSnapshot, fragment_id: str, quote: str) -> set[tuple[str, int]]:
    """The (fragment, line number) pairs a quote covers: the fragment's lines the quote holds or that hold it."""

    wanted = normalise_quote(quote)
    if not wanted:
        return set()
    found = set()
    for line in snapshot.fragment_lines(fragment_id):
        text = normalise_quote(line.text)
        if line.line_start is not None and text and (text in wanted or wanted in text):
            found.add((fragment_id, line.line_start))
    return found


def duplicate_messages(report: GapReport, gap: StoredGap) -> list[dict[str, str]]:
    """The same-decision question: the two questions, their reasons and their quotes as data blocks."""

    def side(name: str, question: str, why: str, quotes: Sequence[str]) -> list[str]:
        return [
            untrusted(f"{name} question", question),
            untrusted(f"{name} reason", why or "-"),
            untrusted(f"{name} quotes", "\n".join(quotes) or "-"),
        ]

    blocks = [
        *side("first", report.question, report.why, [ref.quote for ref in report.witness if ref.quote]),
        *side(
            "second",
            str(gap.props.get("question") or ""),
            str(gap.props.get("why") or ""),
            [c.quote for c in gap.cites],
        ),
    ]
    return [
        {"role": "system", "content": prompt_text("duplicate")},
        {"role": "user", "content": "Do these two questions ask for the same decision?\n\n" + "\n\n".join(blocks)},
    ]


class JudgeAnswer(BaseModel):
    """The second check's answer (investigation.md "Second check")."""

    model_config = ConfigDict(extra="forbid")

    entailed: bool = False
    consistent: bool = False
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    reason: str = ""
    find_words: str | None = None


class Refutation(BaseModel):
    """The answered-elsewhere check's answer: whether the specification already answers a gap's question, and the
    line that does."""

    model_config = ConfigDict(extra="forbid")

    answered: bool = False
    fragment_id: str | None = None
    quote: str | None = None
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    reason: str = ""


def refute_messages(report: GapReport, snapshot: GraphSnapshot, spec: SpecText | None) -> list[dict[str, str]]:
    """The answered-elsewhere question: the gap's question, reason, kind and witness quotes; the run's whole
    specification after the system text (the same for every gap of a run, so it is cached), else its conventions
    there (when any) and the witness's sections, the sections they cite and the sections the graph links to the
    gap's nodes."""

    blocks = [
        untrusted("question", report.question),
        untrusted("reason", report.why),
        *_witness_blocks(report),
    ]
    system = prompt_text("refute")
    if spec is not None:
        system = f"{system}\n\n{spec.text}"
    if spec is None or not spec.whole:
        witnessed = [ref.fragment_id for ref in report.witness if ref.fragment_id]
        parts = section_parts(snapshot, dict.fromkeys(witnessed))
        skip = shown_fragments(parts) | (set(spec.fragment_ids) if spec is not None else set())
        parts += linked_parts(snapshot, report.about, skip)
        blocks += [untrusted(f"section {part['section']}", part["text"]) for part in parts]
    head = json.dumps({"kind": report.kind}, sort_keys=True)
    user = "\n\n".join(["Is this gap answered by the specification? (JSON, then data blocks)", head, *blocks])
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


@dataclass
class Usage:
    """Model calls and estimated input tokens of a site's check, per gateway role."""

    calls: dict[str, int] = field(default_factory=dict)
    tokens: dict[str, int] = field(default_factory=dict)

    def add(self, role: str, messages: Sequence[Mapping[str, Any]]) -> None:
        self.calls[role] = self.calls.get(role, 0) + 1
        self.tokens[role] = self.tokens.get(role, 0) + sum(estimate_tokens(str(m["content"])) for m in messages)


def _fragment_blocks(view: SiteView, report: GapReport) -> list[str]:
    named = [ref.fragment_id for ref in report.witness if ref.fragment_id]
    named += [edit.target.fragment_id for option in report.options for edit in option.edits if edit.target.fragment_id]
    named += [item.fragment_id for option in report.options for item in option.basis]
    return [
        untrusted(f"fragment {fragment_id}", view.snapshot.fragments[fragment_id].text)
        for fragment_id in dict.fromkeys(named)
        if view.fragment_ok(fragment_id)
    ]


def repair_messages(
    view: SiteView, report: GapReport, failures: Sequence[str], warnings: Sequence[str]
) -> list[dict[str, Any]]:
    """The repair call: the failed checks, the fragments the report names (data blocks) and the report itself."""

    head = json.dumps(
        {
            "failed_checks": sorted(set(failures)),
            "dropped": sorted(set(warnings)),
            "options_min": view.limits.options_min,
            "options_max": view.limits.options_max,
        },
        sort_keys=True,
    )
    body = untrusted("your report", report.model_dump_json(exclude_none=True))
    user = "\n\n".join(
        [
            (
                "Your report failed these checks. Correct it: options need edits whose anchor_quote is one whole "
                "line of the target fragment, exactly one recommended option and distinct labels. Answer with the "
                "corrected report."
            ),
            head,
            body,
            *_fragment_blocks(view, report),
        ]
    )
    return [{"role": "system", "content": prompt_text("investigate")}, {"role": "user", "content": user}]


def _witness_blocks(report: GapReport) -> list[str]:
    return [
        untrusted(f"witness {number} {ref.fragment_id}", str(ref.quote))
        for number, ref in enumerate((ref for ref in report.witness if ref.quote), start=1)
    ]


def _judge_user(mode: str, blocks: list[str], found: ReadResult | None) -> str:
    if found is not None:
        items, _ = cut_items(found.items)
        blocks.append(untrusted("retrieved lines", json.dumps(list(items), ensure_ascii=False, default=str)))
    head = json.dumps({"mode": mode, "retrieved": found is not None}, sort_keys=True)
    return "\n\n".join(["Check this answer (JSON, then data blocks).", head, *blocks])


def judge_messages(report: GapReport, found: ReadResult | None = None) -> list[dict[str, Any]]:
    """The second check of a pointer: the question, the witness quotes and the pointer line, nothing else."""

    blocks = [untrusted("question", report.question), *_witness_blocks(report)]
    pointer = report.pointer
    if pointer is not None:
        blocks.append(untrusted(f"basis 1 {pointer.fragment_id}", pointer.quote))
        blocks.append(untrusted("answer", pointer.quote))
    user = _judge_user("pointer", blocks, found)
    return [{"role": "system", "content": prompt_text("judge")}, {"role": "user", "content": user}]


def ai_answer_messages(report: GapReport, found: ReadResult | None = None) -> list[dict[str, Any]]:
    """The second check of an AI answer (investigation.md "Second check"): the question, the witness quotes, the
    recommended option's basis quotes and its edits (placement, operation, text), nothing of the investigator's
    reasoning, labels or details."""

    option = recommended(report)
    blocks = [untrusted("question", report.question), *_witness_blocks(report)]
    if option is not None:
        blocks += [
            untrusted(f"basis {number} {item.fragment_id}", item.quote)
            for number, item in enumerate(option.basis, start=1)
        ]
        blocks += [
            untrusted(f"edit {number} {edit.placement} {edit.operation}", edit.text)
            for number, edit in enumerate(option.edits, start=1)
        ]
    user = _judge_user("ai", blocks, found)
    return [{"role": "system", "content": prompt_text("ai_answer")}, {"role": "user", "content": user}]


JudgeMessages = Callable[[GapReport, ReadResult | None], list[dict[str, Any]]]


@dataclass(frozen=True)
class CheckRun:
    """What the check of a site needs of the run."""

    project_id: str
    run_id: str
    snapshot: GraphSnapshot
    limits: GapLimits
    records: GapRecords
    gateway: Any
    reader: Any = None
    gaps: Sequence[StoredGap] = ()
    min_confidence: float = 0.85
    signature: Any = None
    """``(site, report) -> str``: the report's gap signature (the record's)."""
    gates: Gates | None = None
    """The routing gates; None asks no second check of an AI answer."""
    ai_kinds: Collection[str] = ()
    ai_answers: bool = False
    spec: SpecText | None = None
    """The run's whole specification (``steps.spec_text``); None shows the answered-elsewhere check sections."""
    refute: bool = True
    """Ask the answered-elsewhere check of every new gap."""


@dataclass(frozen=True)
class Checked:
    """A site's outcome after the check, the checked report, warnings and the failed checks of a rejected report;
    ``gap_id`` names the gap a duplicate repeats; ``judge`` holds the second check of a pointer, ``pointer`` whether it
    was confirmed; ``ai_judge`` holds the second check of an AI answer (``ai_judge_failed`` when its call failed);
    ``new`` is false for a report that re-checks a gap in the graph."""

    outcome: SiteOutcome
    report: GapReport | None = None
    warnings: tuple[str, ...] = ()
    rejected: tuple[str, ...] = ()
    gap_id: str | None = None
    judge: Mapping[str, Any] | None = None
    pointer: bool = False
    ai_judge: Mapping[str, Any] | None = None
    ai_judge_failed: bool = False
    new: bool = True

    def payload(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "report": None if self.report is None else self.report.model_dump(mode="json"),
            "warnings": list(self.warnings),
            "rejected": list(self.rejected),
            "gap_id": self.gap_id,
            "judge": None if self.judge is None else dict(self.judge),
            "pointer": self.pointer,
            "ai_judge": None if self.ai_judge is None else dict(self.ai_judge),
            "ai_judge_failed": self.ai_judge_failed,
            "new": self.new,
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> Checked:
        report = payload.get("report")
        return cls(
            outcome=payload["outcome"],
            report=None if report is None else GapReport.model_validate(report),
            warnings=tuple(payload.get("warnings", ())),
            rejected=tuple(payload.get("rejected", ())),
            gap_id=payload.get("gap_id"),
            judge=payload.get("judge"),
            pointer=bool(payload.get("pointer", False)),
            ai_judge=payload.get("ai_judge"),
            ai_judge_failed=bool(payload.get("ai_judge_failed", False)),
            new=bool(payload.get("new", True)),
        )


class Checker:
    """Checks the reports of one run (module docstring)."""

    def __init__(self, run: CheckRun) -> None:
        self.run = run
        self.usage = Usage()
        self.by_signature = {gap.signature: gap for gap in run.gaps if gap.signature}
        self.by_id = {gap.gap_id: gap for gap in run.gaps}

    async def check(self, site: Site, investigated: Investigated) -> Checked:
        result = investigated.result
        report = result.report
        if result.error is not None or report is None:
            return Checked("deferred", warnings=(result.error or "no_report",))
        if report.verdict != "gap":
            return self._verdict(report, site)
        view = SiteView.of(self.run.snapshot, site, investigated, self.run.limits)
        validation = validate_report(view, report)
        if validation.report is None and validation.repairable:
            fallback = validation.fallback
            try:
                repaired = await self._repair(view, report, validation)
            except (LLMError, ValidationError) as error:
                return Checked("deferred", warnings=(*validation.warnings, _code(error)))
            again = validate_report(view, repaired)
            validation = Validation(
                again.report,
                [*validation.warnings, "repaired", *again.warnings],
                again.failures,
                fallback=again.fallback if again.repairable else fallback,
            )
        if validation.report is None and validation.fallback is not None:
            validation = Validation(validation.fallback, [*validation.warnings, "options_kept_without_failing"], [])
        warnings = tuple(dict.fromkeys(validation.warnings))
        if validation.report is None:
            self._log_rejected(site, validation.failures)
            return Checked("not_a_gap", report, warnings, tuple(dict.fromkeys(validation.failures)))
        return await self._duplicates_and_pointer(site, validation.report, warnings)

    def _verdict(self, report: GapReport, site: Site) -> Checked:
        """A report that is not a gap: ``not_a_gap``, ``not_spec``, or ``duplicate`` of an existing gap."""

        if report.verdict in _VERDICT_OUTCOMES:
            reason = fit(report.not_spec_reason or "", NOT_SPEC_REASON_CHARS) or ""
            kept = report.model_copy(update={"options": (), "not_spec_reason": reason or None})
            return Checked(_VERDICT_OUTCOMES[report.verdict], kept)
        known = self.by_id.get(report.duplicate_of or "")
        if known is None or known.gap_id == site.gap_id:  # a raised gap is never a duplicate of itself
            return Checked("not_a_gap", report, ("duplicate_unknown",), ("duplicate_of",))
        return Checked("duplicate", report.model_copy(update={"options": ()}), gap_id=known.gap_id)

    async def _repair(self, view: SiteView, report: GapReport, validation: Validation) -> GapReport:
        messages = repair_messages(view, report, validation.failures, validation.warnings)
        self.usage.add(INVESTIGATE_ROLE, messages)
        turn: FinalTurn = await self.run.gateway.structured(
            REPAIR_CALL_CLASS, None, messages, FinalTurn, prompt=REPAIR_PROMPT
        )
        return kept_classification(report, report_of(turn.report))

    async def _duplicates_and_pointer(self, site: Site, report: GapReport, warnings: tuple[str, ...]) -> Checked:
        signature = self.run.signature(site, report) if self.run.signature is not None else ""
        if (
            signature
            and signature not in self.by_signature
            and signature in await self.run.records.suppressed(self.run.project_id, [signature])
        ):
            return Checked("duplicate", report, (*warnings, "suppressed"))
        if signature not in self.by_signature:
            similar = await self._similar(site, report)
            if similar is not None:
                return Checked("duplicate", report, warnings, gap_id=similar)
        new = site.gap_id is None and signature not in self.by_signature
        if new and self.run.refute:
            refuted = await self._refuted(report, warnings)
            if refuted is not None:
                return refuted
        seed_kinds = tuple(seed.kind for seed in site.seeds)
        if report.pointer is None or "contradiction" in {report.kind, *seed_kinds}:
            return await self._ai_answer(Checked("gap", report, warnings, new=new), seed_kinds)
        try:
            judge = await self._judge(report)
        except (LLMError, ValidationError) as error:
            return Checked("deferred", warnings=(*warnings, _code(error)))
        confirmed = judge.entailed and judge.consistent and judge.confidence >= self.run.min_confidence
        checked = Checked(
            "gap",
            report,
            warnings if confirmed else (*warnings, "pointer_not_confirmed"),
            judge=judge.model_dump(mode="json"),
            pointer=confirmed,
            new=new,
        )
        return checked if confirmed else await self._ai_answer(checked, seed_kinds)

    async def _refuted(self, report: GapReport, warnings: tuple[str, ...]) -> Checked | None:
        """``not_a_gap`` with the answering line as ``pointer`` when the answered-elsewhere check says the
        specification answers the gap with at least the run's ``min_confidence`` and its line is found in an active
        fragment (``grounded``) and is not one of the gap's witness lines; None otherwise. A failed call keeps the
        gap."""

        messages = refute_messages(report, self.run.snapshot, self.run.spec)
        self.usage.add(JUDGE_ROLE, messages)
        try:
            answer: Refutation = await self.run.gateway.structured(
                JUDGE_CALL_CLASS, None, messages, Refutation, prompt=REFUTE_PROMPT
            )
        except (LLMError, ValidationError) as error:
            log_event(logger, WARNING, "graph.gap.check.refute_failed", run_id=self.run.run_id, code=_code(error))
            return None
        if not answer.answered or answer.confidence < self.run.min_confidence:
            return None
        quote = grounded(self.run.snapshot, answer.fragment_id, answer.quote)
        if quote is None or answer.fragment_id is None:
            return None
        if witness_lines(self.run.snapshot, answer.fragment_id, quote) & self._report_lines(report):
            # The answer is a line the investigator quoted as raising the gap: two readings of one line, so unsure.
            log_event(logger, WARNING, "graph.gap.check.refute_on_witness", run_id=self.run.run_id)
            return None
        pointer = Quote(fragment_id=answer.fragment_id, quote=focused(quote, focus_of(report)))
        return Checked(
            "not_a_gap",
            report.model_copy(update={"options": (), "pointer": pointer}),
            (*warnings, "answered_elsewhere"),
            judge=answer.model_dump(mode="json"),
        )

    async def _ai_answer(self, checked: Checked, seed_kinds: Sequence[str]) -> Checked:
        """The second check of an AI answer when the gap is an AI candidate (module docstring); else ``checked``."""

        run, report = self.run, checked.report
        if (
            run.gates is None
            or report is None
            or not ai_candidate(
                report,
                run.snapshot,
                gates=run.gates,
                ai_kinds=run.ai_kinds,
                ai_answers=run.ai_answers,
                new=checked.new,
                seed_kinds=seed_kinds,
            )
        ):
            return checked
        try:
            answer = await self._ask_judge(report, ai_answer_messages, AI_ANSWER_PROMPT)
        except (LLMError, ValidationError) as error:
            return replace(checked, warnings=(*checked.warnings, _code(error)), ai_judge_failed=True)
        return replace(checked, ai_judge=answer.model_dump(mode="json"))

    async def _similar(self, site: Site, report: GapReport) -> str | None:
        """The open gap the report repeats, or None; an embedding or judge failure finds none. Candidates are the
        open gaps (and, for a site that joined no gap, the resolved ones) whose ``ABOUT`` overlaps or that quote a line
        the report quotes (``witness_lines``). An ``ABOUT``
        overlap with a question cosine of at least ``DUPLICATE_COSINE`` is a duplicate at once; otherwise the
        candidates with a cosine of at least ``DUPLICATE_ASK_COSINE``, best first and at most
        ``DUPLICATE_ASKS``, go to the same-decision question (``DUPLICATE_PROMPT``), which must say ``same`` with
        at least the run's ``min_confidence``."""

        about = set(report.about)
        lines = self._report_lines(report)
        candidates = [
            (gap, bool(set(gap.about_ids) & about))
            for gap in self.run.gaps
            if (gap.status in OPEN_STATUSES or (site.gap_id is None and gap.status == RESOLVED))
            and gap.gap_id != site.gap_id
            and str(gap.props.get("question") or "").strip()
            and (set(gap.about_ids) & about or lines & self._gap_lines(gap))
        ]
        if not candidates:
            return None
        texts = [report.question, *(str(gap.props["question"]) for gap, _ in candidates)]
        try:
            vectors = await self.run.gateway.embed(texts)
        except GraphError as error:
            log_event(logger, WARNING, "graph.gap.check.embedding_failed", run_id=self.run.run_id, code=error.code)
            return None
        scored = sorted(
            (
                (cosine(vectors[0], vector), gap, overlap)
                for vector, (gap, overlap) in zip(vectors[1:], candidates, strict=True)
            ),
            key=lambda item: -item[0],
        )
        for score, gap, overlap in scored:
            if overlap and score >= DUPLICATE_COSINE:
                return gap.gap_id
        for _, gap, _ in [item for item in scored if item[0] >= DUPLICATE_ASK_COSINE][:DUPLICATE_ASKS]:
            try:
                answer = await self._same_question(report, gap)
            except (LLMError, ValidationError) as error:
                log_event(
                    logger, WARNING, "graph.gap.check.duplicate_failed", run_id=self.run.run_id, code=_code(error)
                )
                return None
            if answer.same and answer.confidence >= self.run.min_confidence:
                return gap.gap_id
        return None

    def _report_lines(self, report: GapReport) -> set[tuple[str, int]]:
        return {
            line
            for ref in report.witness
            if ref.fragment_id and ref.quote
            for line in witness_lines(self.run.snapshot, ref.fragment_id, ref.quote)
        }

    def _gap_lines(self, gap: StoredGap) -> set[tuple[str, int]]:
        return {line for cite in gap.cites for line in witness_lines(self.run.snapshot, cite.fragment_id, cite.quote)}

    async def _same_question(self, report: GapReport, gap: StoredGap) -> SameQuestion:
        messages = duplicate_messages(report, gap)
        self.usage.add(JUDGE_ROLE, messages)
        answer: SameQuestion = await self.run.gateway.structured(
            JUDGE_CALL_CLASS, None, messages, SameQuestion, prompt=DUPLICATE_PROMPT
        )
        return answer

    async def _judge(self, report: GapReport) -> JudgeAnswer:
        return await self._ask_judge(report, judge_messages, JUDGE_PROMPT)

    async def _ask_judge(self, report: GapReport, build: JudgeMessages, prompt: str) -> JudgeAnswer:
        """One second check, and once more with the lines of its one ``find_fragments`` read when it asks for one."""

        messages = build(report, None)
        self.usage.add(JUDGE_ROLE, messages)
        answer: JudgeAnswer = await self.run.gateway.structured(
            JUDGE_CALL_CLASS, None, messages, JudgeAnswer, prompt=prompt
        )
        words = (answer.find_words or "").strip()
        if not words or self.run.reader is None:
            return answer
        found = await GraphSiteReads(self.run.reader, self.run.project_id, run_id=self.run.run_id).find_fragments(words)
        messages = build(report, found)
        self.usage.add(JUDGE_ROLE, messages)
        final: JudgeAnswer = await self.run.gateway.structured(
            JUDGE_CALL_CLASS, None, messages, JudgeAnswer, prompt=prompt
        )
        return final.model_copy(update={"find_words": words})

    def _log_rejected(self, site: Site, failures: Collection[str]) -> None:
        log_event(
            logger,
            WARNING,
            "graph.gap.check.rejected",
            project_id=self.run.project_id,
            run_id=self.run.run_id,
            site_id=site.site_id,
            checks=",".join(sorted(set(failures))),
        )


def _code(error: Exception) -> str:
    return error.code if isinstance(error, GraphError) and error.code else "llm_malformed"
