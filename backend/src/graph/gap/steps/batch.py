"""Batched investigation, a mode of the step ``investigate`` (docs/graph/gap/investigation.md "Batched investigation").

With ``GapSettings.batch`` the run builds every site's pack as usual (no model call), groups the sites into partitions
of related text and investigates each partition in one call instead of one conversation per site:

- **Partitions.** A site's text is the sections its pack shows (its own sections, the sections they cite and the
  sections the graph links to its nodes). Sites are taken in document order; a partition grows by the site that shares
  the most section text with it, while its distinct sections stay within ``PARTITION_TOKENS`` and it holds at most
  ``PARTITION_SITES`` sites. A site whose own text is larger is a partition alone.
- **One call per partition.** Messages: the system text (``prompts/batch.md``) with the run's conventions or whole
  specification, then the partition's sections as untrusted blocks, then the task. The first two are the same for the
  partition's investigation and its verification, so the second call reads them from the prompt cache. The answer
  holds one report per site (and up to ``MORE_REPORTS`` more), checked later exactly as a site's own report.
- **Verification.** One call per partition (role ``gap_judge``, ``VERIFY_PROMPT``) asks for each reported gap whether
  the sections already settle it, with the answering line. A gap answered with at least the run's ``min_confidence``,
  by a line found in an active fragment that is none of its witness lines, becomes ``not_a_gap`` with that line as
  ``pointer``. A failed verification keeps every gap.
- **Fallback.** A partition whose call fails, and a site its answer leaves out, are investigated one by one as before.

Every site of a partition counts every id and fragment of the partition's packs as shown: the model saw them all.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, override

from pydantic import BaseModel, ConfigDict, ValidationError

from graph.core.errors import GraphError, LLMError
from graph.core.llm.gateway import estimate_tokens, untrusted
from graph.gap.models import GapReport, InvestigationResult, Quote, SitePack
from graph.gap.prompts import BATCH_PROMPT, VERIFY_PROMPT, prompt_text
from graph.gap.steps.check import JUDGE_CALL_CLASS, focus_of, focused, grounded, witness_lines
from graph.gap.steps.investigate import (
    CALL_CLASS,
    MORE_REPORTS,
    Blocks,
    Investigated,
    InvestigateRun,
    WireReport,
    report_of,
    seed_entries,
)
from graph.gap.steps.pack import PackRun, build_pack
from graph.gap.steps.reads import GraphSiteReads
from graph.gap.steps.sites import Site
from graph.gap.steps.snapshot import GraphSnapshot
from logger.logger import INFO, WARNING, get_logger, log_event

logger = get_logger(__name__)

PARTITION_TOKENS: Final = 25_000
"""The most distinct section text of one partition (estimated tokens)."""
PARTITION_SITES: Final = 5
"""The most sites of one partition: one answer holds a report (and up to four more) per site, so a larger partition
outruns a call's timeout (micro-saleor: 12-site calls timed out at 90 s)."""
_SECTIONS_HEADER: Final = (
    "The sections of this part of the specification, one data block each, with fragment ids and line numbers."
)
_WHOLE_HEADER: Final = "The sections of this part are in the specification above: "
_INVESTIGATE_HEADER: Final = (
    "Task: investigate. The sites (JSON); their quotes, node names and gap questions are in the data blocks named in "
    "the JSON. Answer with one report per site."
)
_VERIFY_HEADER: Final = (
    "Task: verify. The gaps reported for this part (JSON); their quotes are in the data blocks named in the JSON. "
    "Answer with one check per gap."
)


class _Wire(BaseModel):
    model_config = ConfigDict(extra="forbid")


class BatchReport(_Wire):
    site: str
    report: WireReport
    more: list[WireReport] = []


class BatchTurn(_Wire):
    """The answer of a partition's investigation: one report per site."""

    reports: list[BatchReport]


class VerifyCheck(_Wire):
    key: str
    answered: bool
    fragment_id: str | None = None
    quote: str | None = None
    confidence: float
    reason: str = ""


class VerifyTurn(_Wire):
    """The answer of a partition's verification: one check per gap."""

    checks: list[VerifyCheck]


@dataclass
class Prepared:
    """A site with its pack and read menu (which records what the pack showed)."""

    site: Site
    pack: SitePack
    reads: GraphSiteReads
    order: int

    @property
    def sections(self) -> dict[str, dict[str, Any]]:
        return {part["section"]: part for part in self.pack.context.get("sections", ())}


@dataclass
class Partition:
    """Sites investigated in one call and the distinct sections their packs show, in the order first shown."""

    members: list[Prepared]
    sections: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def tokens(self) -> int:
        return sum(estimate_tokens(part["text"]) for part in self.sections.values())

    def added(self, member: Prepared) -> tuple[int, int]:
        """The tokens of ``member``'s sections the partition already shows and those it would add."""

        shared = added = 0
        for label, part in member.sections.items():
            tokens = estimate_tokens(part["text"])
            if label in self.sections:
                shared += tokens
            else:
                added += tokens
        return shared, added

    def add(self, member: Prepared) -> None:
        self.members.append(member)
        for label, part in member.sections.items():
            self.sections.setdefault(label, part)


def partitions(
    prepared: Sequence[Prepared], *, limit: int = PARTITION_TOKENS, most: int = PARTITION_SITES
) -> list[Partition]:
    """The partitions of ``prepared`` (module docstring), each in the order its sites joined."""

    remaining = sorted(prepared, key=lambda member: member.order)
    found: list[Partition] = []
    while remaining:
        current = Partition([])
        current.add(remaining.pop(0))
        while remaining and len(current.members) < most:
            fitting = [
                (shared, -index, index)
                for index, member in enumerate(remaining)
                for shared, added in [current.added(member)]
                if current.tokens + added <= limit
            ]
            if not fitting:
                break
            current.add(remaining.pop(max(fitting)[2]))
        found.append(current)
    return found


def _order(snapshot: GraphSnapshot, pack: SitePack) -> int:
    """The document position of a pack's first own section (sites without one go last)."""

    position = {section.label: index for index, section in enumerate(snapshot.sections)}
    labels = [part["section"] for part in pack.context.get("sections", ()) if part["role"] == "own"]
    return min((position[label] for label in labels if label in position), default=len(position))


def prefix_messages(partition: Partition, pack: SitePack) -> list[dict[str, str]]:
    """The system message and the sections message, the same for the partition's two calls."""

    system = prompt_text("batch")
    if pack.spec:
        system = f"{system}\n\n{pack.spec}"
    if pack.spec and pack.spec_whole:
        sections = _WHOLE_HEADER + "; ".join(partition.sections)
    else:
        blocks = [untrusted(label, part["text"]) for label, part in partition.sections.items()]
        sections = "\n\n".join([_SECTIONS_HEADER, *blocks])
    return [{"role": "system", "content": system}, {"role": "user", "content": sections}]


class _KeyedBlocks(Blocks):
    """Blocks whose labels start with the site key, so two sites' ``Q1`` stay apart."""

    key: str = ""

    @override
    def add(self, label: str, text: str) -> str:
        return super().add(f"{self.key} {label}", text)


def sites_message(partition: Partition, keys: Sequence[str]) -> str:
    blocks = _KeyedBlocks()
    sites: list[dict[str, Any]] = []
    for key, member in zip(keys, partition.members, strict=True):
        blocks.key = key
        context = member.pack.context
        entry: dict[str, Any] = {
            "site": key,
            "seeds": seed_entries(member.pack, blocks),
            "anchors": [{"spec_id": item["spec_id"], "role": item["role"]} for item in context.get("anchors", ())],
            "own_sections": [part["section"] for part in context.get("sections", ()) if part["role"] == "own"],
        }
        anchors = context.get("anchors", ())
        if anchors:
            entry["nodes_block"] = blocks.add(
                "nodes", "\n".join(f"{item['spec_id']} [{item['label']}] {item['name']}" for item in anchors)
            )
        gaps = context.get("gaps", ())
        if gaps:
            entry["gaps_block"] = blocks.add(
                "gaps",
                "\n".join(f"{item['gap_id']} {item['kind']} {item['status']}: {item['question']}" for item in gaps),
            )
        sites.append(entry)
    head = json.dumps({"sites": sites}, ensure_ascii=False, sort_keys=True)
    return "\n\n".join([_INVESTIGATE_HEADER, head, *blocks.blocks])


def verify_message(gaps: Mapping[str, GapReport]) -> str:
    blocks = Blocks()
    listed: list[dict[str, Any]] = []
    for key, report in gaps.items():
        quotes = [
            blocks.add(f"{key} witness {number} {ref.fragment_id}", ref.quote)
            for number, ref in enumerate(report.witness, start=1)
            if ref.fragment_id and ref.quote
        ]
        listed.append(
            {
                "key": key,
                "kind": report.kind,
                "question_block": blocks.add(f"{key} question", report.question),
                "why_block": blocks.add(f"{key} why", report.why),
                "witness_blocks": quotes,
            }
        )
    head = json.dumps({"gaps": listed}, ensure_ascii=False, sort_keys=True)
    return "\n\n".join([_VERIFY_HEADER, head, *blocks.blocks])


@dataclass(frozen=True)
class BatchRun:
    """What the batched investigation needs of the run."""

    gateway: Any
    run: InvestigateRun
    min_confidence: float
    concurrency: int = 8


@dataclass
class BatchOutcome:
    """The investigations of the sites a partition answered, and the sites left to the per-site loop."""

    investigated: dict[str, Investigated] = field(default_factory=dict)
    left: list[Site] = field(default_factory=list)
    calls: int = 0


def _messages_tokens(messages: Sequence[Mapping[str, Any]]) -> int:
    return sum(estimate_tokens(str(message["content"])) for message in messages)


def _answered(report: GapReport, check: VerifyCheck, snapshot: GraphSnapshot, min_confidence: float) -> Quote | None:
    """The pointer that settles ``report`` (module docstring "Verification"), or None."""

    if not check.answered or check.confidence < min_confidence or check.fragment_id is None:
        return None
    quote = grounded(snapshot, check.fragment_id, check.quote)
    if quote is None:
        return None
    witness = {
        line
        for ref in report.witness
        if ref.fragment_id and ref.quote
        for line in witness_lines(snapshot, ref.fragment_id, ref.quote)
    }
    if witness_lines(snapshot, check.fragment_id, quote) & witness:
        return None
    return Quote(fragment_id=check.fragment_id, quote=focused(quote, focus_of(report)))


class BatchInvestigator:
    """Investigates sites partition by partition (module docstring)."""

    def __init__(self, batch: BatchRun, snapshot: GraphSnapshot) -> None:
        self.batch = batch
        self.snapshot = snapshot

    async def _prepare(self, site: Site) -> Prepared:
        run = self.batch.run
        reads = GraphSiteReads(run.reader, run.project_id, run_id=run.run_id)
        pack = await build_pack(
            site,
            self.snapshot,
            reads,
            PackRun(
                reader=run.reader,
                project_id=run.project_id,
                run_id=run.run_id,
                mode=run.mode,
                limits=run.limits,
                gaps=run.gaps,
                plan=run.plan,
                spec=run.spec,
            ),
        )
        return Prepared(site, pack, reads, _order(self.snapshot, pack))

    async def investigate(self, sites: Sequence[Site]) -> BatchOutcome:
        outcome = BatchOutcome()
        prepared: list[Prepared] = []
        for site in sites:
            try:
                prepared.append(await self._prepare(site))
            except GraphError:
                outcome.left.append(site)
        slots = asyncio.Semaphore(self.batch.concurrency)

        async def one(partition: Partition) -> None:
            async with slots:
                await self._partition(partition, outcome)

        found = partitions(prepared)
        await asyncio.gather(*(one(partition) for partition in found))
        log_event(
            logger,
            INFO,
            "graph.gap.investigate.batched",
            project_id=self.batch.run.project_id,
            run_id=self.batch.run.run_id,
            sites=len(sites),
            partitions=len(found),
            answered=len(outcome.investigated),
            left=len(outcome.left),
            calls=outcome.calls,
        )
        return outcome

    async def _partition(self, partition: Partition, outcome: BatchOutcome) -> None:
        keys = [f"S{number}" for number in range(1, len(partition.members) + 1)]
        prefix = prefix_messages(partition, partition.members[0].pack)
        messages = [*prefix, {"role": "user", "content": sites_message(partition, keys)}]
        tokens = _messages_tokens(messages)
        try:
            turn: BatchTurn = await self.batch.gateway.structured(
                CALL_CLASS, None, messages, BatchTurn, prompt=BATCH_PROMPT
            )
        except (LLMError, ValidationError, GraphError) as error:
            log_event(
                logger,
                WARNING,
                "graph.gap.investigate.batch_failed",
                run_id=self.batch.run.run_id,
                sites=len(keys),
                code=getattr(error, "code", None) or "llm_malformed",
            )
            outcome.left += [member.site for member in partition.members]
            return
        outcome.calls += 1
        by_key = {item.site: item for item in turn.reports}
        reports: dict[str, tuple[GapReport, tuple[GapReport, ...]]] = {}
        for key in keys:
            item = by_key.get(key)
            if item is not None:
                more = tuple(report_of(wire) for wire in item.more if wire.verdict == "gap")[:MORE_REPORTS]
                reports[key] = (report_of(item.report), more)
        calls, extra = 1, await self._verify(prefix, reports)
        if extra is not None:
            calls, tokens = 2, tokens + extra
        shown_ids = sorted({spec_id for member in partition.members for spec_id in member.reads.shown_spec_ids})
        shown_fragments = sorted(
            {fragment_id for member in partition.members for fragment_id in member.reads.shown_fragment_ids}
        )
        first = True
        for key, member in zip(keys, partition.members, strict=True):
            if key not in reports:
                outcome.left.append(member.site)
                continue
            report, more = reports[key]
            result = InvestigationResult(
                report=report,
                more=more if report.verdict == "gap" else (),
                rounds_used=1,
                model_calls=calls if first else 0,
                tokens=tokens if first else 0,
            )
            first = False
            outcome.investigated[member.site.site_id] = Investigated(result, tuple(shown_ids), tuple(shown_fragments))

    async def _verify(
        self, prefix: Sequence[Mapping[str, str]], reports: dict[str, tuple[GapReport, tuple[GapReport, ...]]]
    ) -> int | None:
        """Verify every gap of ``reports`` in one call and turn the settled ones into ``not_a_gap`` (in place); the
        call's tokens, or None when there was nothing to verify or the call failed (every gap kept)."""

        gaps: dict[str, GapReport] = {}
        for key, (report, more) in reports.items():
            if report.verdict == "gap":
                gaps[key] = report
            for number, extra in enumerate(more, start=1):
                gaps[f"{key}.{number}"] = extra
        if not gaps:
            return None
        messages = [*prefix, {"role": "user", "content": verify_message(gaps)}]
        try:
            turn: VerifyTurn = await self.batch.gateway.structured(
                JUDGE_CALL_CLASS, None, messages, VerifyTurn, prompt=VERIFY_PROMPT
            )
        except (LLMError, ValidationError, GraphError) as error:
            log_event(
                logger,
                WARNING,
                "graph.gap.investigate.verify_failed",
                run_id=self.batch.run.run_id,
                code=getattr(error, "code", None) or "llm_malformed",
            )
            return None
        settled = {
            check.key: pointer
            for check in turn.checks
            if check.key in gaps
            and (pointer := _answered(gaps[check.key], check, self.snapshot, self.batch.min_confidence)) is not None
        }
        for key, (report, more) in list(reports.items()):
            kept = tuple(extra for number, extra in enumerate(more, start=1) if f"{key}.{number}" not in settled)
            pointer = settled.get(key)
            settles = {"verdict": "not_a_gap", "options": (), "pointer": pointer}
            reports[key] = (report if pointer is None else report.model_copy(update=settles), kept)
        if settled:
            log_event(
                logger, INFO, "graph.gap.investigate.verified", run_id=self.batch.run.run_id, settled=len(settled)
            )
        return _messages_tokens(messages)
