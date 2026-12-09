"""The close check of gaps whose detector reads the build's facts (``refused_merge``: CT-VALUE; ``cycle``: IN-CYCLE):
the re-check compares the gap's ``seed_signatures`` with the seeds of the build the run follows, as for every other
detector, whatever nodes the investigator's report named (docs/graph/gap/lifecycle.md "Close check"; FR-GCLS-01,
FR-GCLS-03).

The review-limit contradiction of the shop corpus is a CT-VALUE gap about both refused requirements; an investigator
often names only one of them, which ``_narrowed`` reproduces by removing one ``ABOUT`` relation.
"""

from __future__ import annotations

from gap_acceptance_support import Planted
from gap_answer_support import MEMBER, ORDERS_LINEAGE, AnswerWorld, amend, answer_world
from gap_close_support import PLACE_HEADING, apply_build, update_run
from graph.gap.gaps import StoredGap, read_gaps
from graph.gap.models import AnswerInput, GapView
from graph.gap.steps.close import still_fires
from graph.gap.steps.detect import detect
from graph.gap.steps.relevance import RelevanceOutcome
from graph.gap.steps.snapshot import read_snapshot


async def _narrowed() -> tuple[AnswerWorld, GapView]:
    """The answer world with the review contradiction ``ABOUT`` the orders-side requirement only."""

    rig = await answer_world()
    gap = await rig.review_gap()
    key = ("ABOUT", f"{gap.gap_id}|ABOUT|{Planted.REVIEW_LIMIT_PAYMENTS}")
    rig.world.executor.edges.pop(key)
    rig.world.executor.edge_props.pop(key)
    assert rig.world.about(gap.gap_id) == {Planted.REVIEW_LIMIT_ORDERS}
    return rig, gap


async def _answer_elsewhere(rig: AnswerWorld, gap: GapView) -> None:
    """An own answer that amends a line of the Place order section, which witnesses nothing of the contradiction:
    the build grounds it and the refused pair and its witness lines stay as they were."""

    snapshot = await read_snapshot(rig.world.reader, rig.project_id, rig.world.ontology)
    fragment = next(
        item
        for item in snapshot.fragments.values()
        if item.document_id == ORDERS_LINEAGE and PLACE_HEADING in (item.heading_path or ())
    )
    anchor = next(line for line in fragment.text.splitlines() if line.strip() and not line.startswith("#"))
    text = "Orders over 1,000 EUR are held for manual review before payment."
    edits = (amend(fragment.fragment_id, anchor, text, operation="insert_after"),)
    answer = AnswerInput(gap_id=gap.gap_id, own_text=text, edits=edits, answered_by=MEMBER)
    await rig.service.answer_gap(rig.project_id, answer)
    await rig.service.apply_now(rig.project_id, by=MEMBER)


async def test_an_open_contradiction_about_one_node_stays_while_its_seeds_fire() -> None:
    rig, gap = await _narrowed()

    run = await update_run(rig.world, await apply_build(rig.world))

    assert run.counts["close"]["obsolete"] == 0
    assert gap.gap_id in rig.world.gap_nodes()
    events = await rig.world.records.events(rig.project_id, gap.gap_id)
    assert "obsolete" not in {event.event for event in events}


async def test_an_open_contradiction_is_obsolete_once_the_build_refuses_its_pair_no_more() -> None:
    rig, gap = await _narrowed()

    run = await update_run(rig.world, await apply_build(rig.world, refused=()))

    assert run.counts["close"]["obsolete"] == 1
    assert gap.gap_id not in rig.world.gap_nodes()
    (event,) = [item for item in await rig.world.records.events(rig.project_id, gap.gap_id) if item.event == "obsolete"]
    assert event.detail["reason"] == "detector_silent"


async def test_an_answered_contradiction_whose_seeds_stopped_resolves_answered() -> None:
    rig = await answer_world()
    gap = await rig.review_gap()  # about both refused requirements
    await _answer_elsewhere(rig, gap)

    run = await update_run(rig.world, await apply_build(rig.world, refused=()))

    after = await rig.service.get_gap(rig.project_id, gap.gap_id)
    assert (after.status, after.resolution) == ("resolved", "answered")
    assert run.counts["close"]["follow_ups"] == 0


async def test_an_answered_contradiction_whose_seeds_still_fire_follows_up_once_and_stays() -> None:
    rig, gap = await _narrowed()
    await _answer_elsewhere(rig, gap)

    first = await update_run(rig.world, rebuilt := await apply_build(rig.world))
    after = await rig.service.get_gap(rig.project_id, gap.gap_id)
    assert (after.status, after.resolution) == ("resolved", "follow_up")
    assert first.counts["close"]["follow_ups"] == 1 and first.counts["close"]["obsolete"] == 0
    (follow,) = [item.gap_id for item in after.history.follow_ups if item.direction == "continued_by"]
    gaps = set(rig.world.gap_nodes())

    second = await update_run(rig.world, rebuilt)

    assert second.counts["close"]["obsolete"] == 0 and second.counts["close"]["follow_ups"] == 0
    assert set(rig.world.gap_nodes()) == gaps and follow in gaps
    assert rig.world.gap_nodes()[follow]["status"] == "open"
    assert sum(second.counts["gaps_new"]["by_kind"].values()) == 0


async def test_two_update_runs_over_an_unchanged_graph_write_and_delete_nothing() -> None:
    rig, gap = await _narrowed()
    before = rig.world.gap_nodes()
    rebuilt = await apply_build(rig.world)

    runs = [await update_run(rig.world, rebuilt), await update_run(rig.world, rebuilt)]

    for run in runs:
        close = run.counts["close"]
        assert (close["resolved"], close["follow_ups"], close["obsolete"]) == (0, 0, 0)
        assert sum(run.counts["gaps_new"]["by_kind"].values()) == 0
    assert set(rig.world.gap_nodes()) == set(before)
    assert rig.world.about(gap.gap_id) == {Planted.REVIEW_LIMIT_ORDERS}


async def test_still_fires_judges_a_build_fact_detector_by_the_seed_signatures_it_kept() -> None:
    rig = await answer_world()
    world = rig.world
    snapshot = await read_snapshot(world.reader, rig.project_id, world.ontology)
    facts = (await apply_build(world)).build
    seeds = detect(snapshot, rules=world.rules, relevance=RelevanceOutcome(sections={}), build=facts).seeds
    gap = await rig.review_gap()
    pair = next(
        item for item in await read_gaps(world.executor, rig.project_id, world.ontology) if item.gap_id == gap.gap_id
    )
    one = [link for link in pair.about if link.spec_id == Planted.REVIEW_LIMIT_ORDERS]
    narrowed = StoredGap(gap_id=pair.gap_id, props=pair.props, about=tuple(one))
    bare = StoredGap(gap_id="GAP::B", props={**pair.props, "seed_signatures": []}, about=tuple(one))
    other = StoredGap(gap_id="GAP::O", props={**pair.props, "seed_signatures": ["other"]}, about=tuple(one))

    assert pair.props["detector"] == "CT-VALUE" and pair.props["seed_signatures"]
    assert still_fires(narrowed, seeds, snapshot, world.rules) is True  # one node left, its seeds still fire
    assert still_fires(narrowed, (), snapshot, world.rules) is False
    assert still_fires(pair, (), snapshot, world.rules) is False  # both nodes left, but no seed of the gap fires
    assert still_fires(bare, seeds, snapshot, world.rules) is False  # no signatures: two nodes needed, one left
    assert still_fires(other, seeds, snapshot, world.rules) is True  # a seed about every node it is about (a rekey)
    # A run without the build's facts has no seeds of the detector to compare: the two-node rule decides.
    assert still_fires(narrowed, (), snapshot, world.rules, facts=False) is False
    assert still_fires(pair, (), snapshot, world.rules, facts=False) is True


async def _reported_as(rig: AnswerWorld, gap: GapView, kind: str) -> None:
    """The investigator reported another problem than the contradiction at the refused pair's site."""

    rig.world.gap_nodes()[gap.gap_id]["kind"] = kind


async def test_a_gap_of_another_kind_is_not_judged_by_the_build_fact_that_formed_its_site() -> None:
    rig, gap = await _narrowed()
    await _reported_as(rig, gap, "missing")
    await _answer_elsewhere(rig, gap)

    run = await update_run(rig.world, await apply_build(rig.world))  # the refused pair is still refused

    after = await rig.service.get_gap(rig.project_id, gap.gap_id)
    assert (after.status, after.resolution) == ("resolved", "answered")
    assert run.counts["close"]["follow_ups"] == 0


async def test_an_open_gap_of_another_kind_stays_when_the_build_fact_goes() -> None:
    rig, gap = await _narrowed()
    await _reported_as(rig, gap, "missing")

    run = await update_run(rig.world, await apply_build(rig.world, refused=()))

    assert run.counts["close"]["obsolete"] == 0 and gap.gap_id in rig.world.gap_nodes()
