"""Batched investigation (investigation.md "Batched investigation") offline."""

from __future__ import annotations

import json
from typing import Any

from gap_acceptance_support import RecordedGapGateway
from gap_detection_support import MiniGraph
from gap_run_support import CountingInvestigator
from graph.gap import run_gap
from graph.gap.models import SitePack
from graph.gap.prompts import BATCH_PROMPT, VERIFY_PROMPT
from graph.gap.settings import GapSettings
from graph.gap.steps.batch import Partition, Prepared, partitions, prefix_messages
from graph.gap.steps.reads import GraphSiteReads
from graph.gap.steps.sites import Site
from graph_support import ScriptedRequest
from test_graph_gap_run import mini_world


def prepared(name: str, sections: dict[str, int], order: int) -> Prepared:
    """A site whose pack shows ``sections`` (label: size; ``4 * size`` characters, about 1.1 tokens per size unit)."""

    parts = [
        {"section": label, "role": "own", "fragment_ids": [label], "text": "x" * (4 * size)}
        for label, size in sections.items()
    ]
    site = Site(site_id=name, seeds=(), about=(), context=(), input_hash=name, rank_score=0.0, reach=0)
    pack = SitePack(project_id="p", site_id=name, input_hash=name, mode="full", seeds=(), context={"sections": parts})
    return Prepared(site=site, pack=pack, reads=GraphSiteReads(None, "p"), order=order)


def names(found: list[Partition]) -> list[list[str]]:
    return [[member.site.site_id for member in partition.members] for partition in found]


def test_partitions_join_sites_that_share_sections_within_the_budget() -> None:
    sites = [
        prepared("a", {"orders": 400}, 0),
        prepared("b", {"payments": 400}, 1),
        prepared("c", {"orders": 400, "refunds": 300}, 2),
        prepared("d", {"huge": 2_000}, 3),
    ]
    assert names(partitions(sites, limit=1_300)) == [["a", "c", "b"], ["d"]]  # c shares "orders" with a
    assert names(partitions(sites, limit=1_300, most=2)) == [["a", "c"], ["b"], ["d"]]
    assert names(partitions(sites, limit=500)) == [["a"], ["b"], ["c"], ["d"]]


def _report(entry: dict[str, Any], fragment: str, quote: str, number: int) -> dict[str, Any]:
    spec_id = entry["anchors"][0]["spec_id"]
    edit = {
        "placement": "document",
        "target": {"fragment_id": None, "anchor_quote": None, "heading": f"Interface {number}"},
        "operation": "append_section",
        "text": f"Interface {number} is provided by the orders service.",
    }
    option = {
        "label": "Orders service",
        "detail": "The orders service provides it.",
        "recommended": True,
        "edits": [edit],
    }
    other = {**option, "label": "Billing service", "recommended": False}
    return {
        "verdict": "gap",
        "kind": "missing",
        "severity": "major",
        "title": f"Interface {number} names no provider",
        "question": f"Which service provides interface {number}?",
        "why": "No line names the service that provides it.",
        "about": [spec_id],
        "witness": [{"fragment_id": fragment, "quote": quote}],
        "options": [option, other],
    }


async def test_a_batched_run_investigates_a_partition_in_one_call_and_verifies_its_gaps() -> None:
    graph = MiniGraph()
    lines = [f"Interface number {index} carries events." for index in range(3)]
    seen: dict[str, Any] = {"fragment": graph.section("Interfaces", *lines)}
    for index, line in enumerate(lines):
        graph.node(f"IFC::N{index:02d}", "Interface", f"Interface {index}", quote=line)
    world = await mini_world(graph)
    world.investigator = counting = CountingInvestigator()

    def investigate(request: ScriptedRequest) -> Any:
        text = str(request.messages[-1]["content"])
        head = json.loads(text.split("\n\n")[1])
        seen["prefix"] = str(request.messages[0]["content"]) + str(request.messages[1]["content"])
        reports = []
        for entry in head["sites"]:
            number = int(entry["anchors"][0]["spec_id"][-2:])
            report = _report(entry, seen["fragment"], lines[number], number)
            reports.append({"site": entry["site"], "report": report, "more": []})
        return {"reports": reports}

    def verify(request: ScriptedRequest) -> Any:
        head = json.loads(str(request.messages[-1]["content"]).split("\n\n")[1])
        seen["verify_prefix"] = request.messages[:2]
        keys = [item["key"] for item in head["gaps"]]
        checks = [{"key": key, "answered": False, "confidence": 0.9} for key in keys]
        checks[-1] = {**checks[-1], "answered": True, "fragment_id": seen["fragment"], "quote": lines[0]}
        return {"checks": checks}

    gateway: RecordedGapGateway = world.gateway
    gateway.handle(BATCH_PROMPT, investigate).handle(VERIFY_PROMPT, verify)

    result = await run_gap(world.context(settings=GapSettings(batch=True, refute=False)), mode="full")

    assert counting.sites == []  # no per-site conversation
    assert len(gateway.calls_of("gap_investigate")) == 1 and len(gateway.calls_of("gap_judge")) == 1
    assert "Interface number 2 carries events." in seen["prefix"]
    assert seen["verify_prefix"] == gateway.calls_of("gap_investigate")[0].messages[:2]  # one cached prefix
    assert result.counts["gaps_new"]["total"] == 2 and result.counts["outcomes"]["not_a_gap"] == 1


def test_without_the_whole_specification_the_prefix_holds_the_partition_sections_once() -> None:
    first, second = prepared("a", {"orders": 10}, 0), prepared("b", {"orders": 10, "refunds": 10}, 1)
    (partition,) = partitions([first, second])
    pack = first.pack.model_copy(update={"spec": "CONVENTIONS", "spec_whole": False})
    system, sections = prefix_messages(partition, pack)
    assert system["content"].endswith("CONVENTIONS")
    assert sections["content"].count("<<<DOCUMENT orders>>>") == 1 and "<<<DOCUMENT refunds>>>" in sections["content"]
