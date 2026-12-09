"""Tier 1: the API's gap wiring: the in-process gap runner (``api.gap.runner``) and the plan view adapter.

The runner (with its site runs and its recovery) is checked on a stub ``run_gap``, a stub gateway, a memory run
store and a real file build store under ``tmp_path``. No graph store, no database, no model.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from api.gap.plan_view import PlanReaderView
from api.gap.runner import RunnerClosedError
from api.plan.state import NoGraphBuildError
from gap_host_support import (
    NOISE,
    OTHER,
    PROJECT,
    T0,
    StubGapRun,
    StubGateway,
    drained,
    make_gap_runner,
    make_pipeline,
    store_build,
)
from graph.build import open_file_stores
from graph.build.models import ChangedNode, ChangeReport, DedupRefusal, QuarantinedEdge, Settlement
from graph.core import ConfigurationError
from graph.core.reader import GraphNode
from graph.gap import ApplyResult, GapRunResult, GapSettings, PendingAnswers, TaskRef
from graph.gap.corpus import clarifications_lineage
from graph.gap.run_store import GapRunRecord, MemoryGapRunStore
from logger_harness import events, fields

REPORT = ChangeReport(nodes=(ChangedNode(spec_id="REQ-1", label="Requirement", classes=("changed_meaning",)),))


# One run at a time, polled status (FR-GWEB-01) -------------------------------------------------------------------


async def test_two_builds_in_quick_succession_run_one_gap_run_after_the_other(tmp_path, caplog):
    await store_build(tmp_path, "build-1", minutes=0)
    await store_build(tmp_path, "build-2", minutes=5, report=REPORT)
    run = StubGapRun(block=True)
    runner = make_gap_runner(tmp_path, run)

    with caplog.at_level("INFO"):
        await runner.after_build(PROJECT, "build-1")
        await asyncio.wait_for(run.started.wait(), 5)
        await runner.after_build(PROJECT, "build-2")
        running = await runner.status(PROJECT)
        run.release.set()
        await drained(runner)
    done = await runner.status(PROJECT)

    assert run.max_active == 1
    assert [context.build.build_id for context in run.contexts] == ["build-1", "build-2"]
    assert run.modes == ["update", "update"]
    assert run.contexts[0].changes == ()  # the project's first gap run
    [report] = run.contexts[1].changes  # the builds after the first gap run's build
    assert (report.build_id, report.changed_meaning) == ("build-2", ("REQ-1",))
    assert (running.status, running.build_id, running.queued) == ("running", "build-1", 1)
    assert (running.step, running.steps_done, running.step_items_done, running.step_items_total) == ("close", 1, 2, 5)
    assert (done.status, done.build_id, done.queued, done.counts) == ("completed", "build-2", 0, {"gaps_new": 1})
    assert done.result is not None and done.result.noise == NOISE
    assert [fields(event)["build_id"] for event in events(caplog, "api.gap.finished")] == ["build-1", "build-2"]
    assert all(gateway.closed for gateway in StubGateway.instances)


async def test_fr_gweb_04_a_running_run_keeps_the_latest_finished_result_readable(tmp_path):
    await store_build(tmp_path, "build-1", minutes=0)
    await store_build(tmp_path, "build-2", minutes=5, report=REPORT)
    run = StubGapRun()
    runner = make_gap_runner(tmp_path, run)
    await runner.after_build(PROJECT, "build-1")
    await drained(runner)
    run.release.clear()
    run.started.clear()

    await runner.after_build(PROJECT, "build-2")
    await asyncio.wait_for(run.started.wait(), 5)
    running = await runner.status(PROJECT)
    run.release.set()
    await drained(runner)

    assert running.status == "running" and running.build_id == "build-2"
    assert running.result is not None and running.result.build_id == "build-1" and running.result.noise == NOISE


async def test_a_waiting_update_is_replaced_by_the_newer_build(tmp_path):
    for index in range(3):
        await store_build(tmp_path, f"build-{index}", minutes=index * 5)
    run = StubGapRun(block=True)
    runner = make_gap_runner(tmp_path, run)

    await runner.after_build(PROJECT, "build-0")
    await asyncio.wait_for(run.started.wait(), 5)
    await runner.after_build(PROJECT, "build-1")
    await runner.after_build(PROJECT, "build-2")
    queued = await runner.status(PROJECT)
    run.release.set()
    await drained(runner)

    assert queued.queued == 1
    assert [context.build.build_id for context in run.contexts] == ["build-0", "build-2"]


async def test_projects_have_their_own_queues(tmp_path):
    await store_build(tmp_path, "build-a", minutes=0)
    await store_build(tmp_path, "build-b", minutes=0, project_id=OTHER)
    run = StubGapRun()
    runner = make_gap_runner(tmp_path, run)

    await runner.after_build(PROJECT, "build-a")
    await runner.after_build(OTHER, "build-b")
    await drained(runner, PROJECT)
    await drained(runner, OTHER)

    assert sorted((context.project_id, context.build.build_id) for context in run.contexts) == [
        (PROJECT, "build-a"),
        (OTHER, "build-b"),
    ]
    assert (await runner.status(OTHER)).build_id == "build-b"


async def test_status_is_idle_before_the_first_run_and_wait_idle_returns_at_once(tmp_path):
    runner = make_gap_runner(tmp_path)

    await asyncio.wait_for(runner.wait_idle(PROJECT), 1)

    assert (await runner.status(PROJECT)).status == "idle"


# Context -------------------------------------------------------------------------------------------------------------


async def test_the_context_carries_the_build_facts_ports_and_settings(tmp_path):
    await store_build(
        tmp_path,
        "build-1",
        minutes=0,
        dedup_refused=(
            DedupRefusal(
                first_spec_id="REQ-1", second_spec_id="REQ-2", label="Requirement", guard="numbers", name_cosine=0.9
            ),
        ),
        quarantine=(
            QuarantinedEdge(
                reason="cycle_broken",
                relation="DEPENDS_ON",
                source_label="A",
                target_label="B",
                basis="stated",
                source_spec_id="A-1",
                target_spec_id="B-1",
                fragment_ids=("f1",),
            ),
        ),
    )
    gap = GapSettings(ai_answers=False)
    ensured: list = []
    run = StubGapRun()
    runner = make_gap_runner(tmp_path, run, gap=gap, ensured=ensured)

    await runner.after_build(PROJECT, "build-1")
    await drained(runner)

    [context] = run.contexts
    assert (context.records, context.amendments, context.investigator) == ("records", "amendments", "investigator")
    assert (context.executor, context.reader, context.plan, context.settings) == ("executor", "reader", "plan", gap)
    assert [(pair.first_spec_id, pair.second_spec_id) for pair in context.build.refused_pairs] == [("REQ-1", "REQ-2")]
    assert [(edge.source_spec_id, edge.target_spec_id) for edge in context.build.cut_edges] == [("A-1", "B-1")]
    assert len(ensured) == 1


# Skips and failures ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("gap", "build", "reason"),
    [
        pytest.param(GapSettings(auto_run_after_build=False), {}, "auto_run_off", id="auto-run-off"),
        pytest.param(GapSettings(enabled=False), {}, "disabled", id="disabled"),
        pytest.param(GapSettings(), {"status": "failed"}, "build_failed", id="failed-build"),
        pytest.param(
            GapSettings(),
            {"settlement": Settlement(state="not_settled", reasons=("documents_incomplete",))},
            "documents_incomplete",
            id="documents-incomplete",
        ),
    ],
)
async def test_a_build_that_needs_no_gap_run_queues_none(tmp_path, caplog, gap, build, reason):
    await store_build(tmp_path, "build-1", minutes=0, **build)
    run = StubGapRun()
    runner = make_gap_runner(tmp_path, run, gap=gap)

    with caplog.at_level("INFO"):
        await runner.after_build(PROJECT, "build-1")
        await drained(runner)

    assert run.contexts == []
    [skipped] = events(caplog, "api.gap.skipped")
    assert fields(skipped)["reason"] == reason
    assert (await runner.status(PROJECT)).status == "idle"


async def test_a_build_not_settled_for_another_reason_still_queues_its_run(tmp_path):
    await store_build(
        tmp_path, "build-1", minutes=0, settlement=Settlement(state="not_settled", reasons=("inference_backlog",))
    )
    run = StubGapRun()
    runner = make_gap_runner(tmp_path, run)

    await runner.after_build(PROJECT, "build-1")
    await drained(runner)

    assert len(run.contexts) == 1


async def test_a_failed_gap_run_is_logged_reported_and_never_raised(tmp_path, caplog):
    await store_build(tmp_path, "build-1", minutes=0)
    run = StubGapRun(fail=ConfigurationError("invalid_gap_settings", variable="GAP_INVESTIGATOR"))
    runner = make_gap_runner(tmp_path, run)

    with caplog.at_level("INFO"):
        await runner.after_build(PROJECT, "build-1")
        await drained(runner)
    state = await runner.status(PROJECT)

    assert (state.status, state.error_code) == ("failed", "invalid_gap_settings")
    assert state.run_id is not None  # the run's record stays unfinished: the next run resumes it
    [failed] = events(caplog, "api.gap.failed")
    assert fields(failed)["error_code"] == "invalid_gap_settings"
    assert fields(failed)["error_fields"] == {"variable": "GAP_INVESTIGATOR"}


async def test_a_failing_hook_never_fails_the_build(tmp_path, caplog):
    class BrokenBuilds:
        async def get_result(self, _project_id, _build_id):
            raise OSError("disk")

    runner = make_gap_runner(tmp_path, builds=BrokenBuilds())

    with caplog.at_level("INFO"):
        await runner.after_build(PROJECT, "build-1")

    [failed] = events(caplog, "api.gap.after_build_failed")
    assert (fields(failed)["error_code"], fields(failed)["error_type"]) == ("unexpected_error", "OSError")


# Resume and change reports ---------------------------------------------------------------------------------------


async def test_an_unfinished_run_is_resumed_first_with_its_own_mode_and_build(tmp_path):
    await store_build(tmp_path, "build-1", minutes=0)
    await store_build(tmp_path, "build-2", minutes=5, report=REPORT)
    runs = MemoryGapRunStore()
    await runs.create_run(
        GapRunRecord(
            project_id=PROJECT,
            run_id="run-old",
            mode="full",
            build_id="build-1",
            started_at=datetime(2026, 11, 1, tzinfo=UTC),
            progress={"scope": "done", "close": "running"},
        )
    )
    run = StubGapRun()
    runner = make_gap_runner(tmp_path, run, runs=runs)

    interrupted = await runner.status(PROJECT)
    await runner.after_build(PROJECT, "build-2")
    await drained(runner)

    assert (interrupted.status, interrupted.error_code, interrupted.step) == ("failed", "interrupted", "close")
    assert [(c.run_id, c.build.build_id) for c in run.contexts] == [("run-old", "build-1"), (None, "build-2")]
    assert run.modes == ["full", "update"]
    assert [report.build_id for report in run.contexts[1].changes] == ["build-2"]
    assert (await runs.get_run(PROJECT, "run-old")).finished


class QuietNextRun(StubGapRun):
    """The resumed run reports its items (``close``: 2 of 5); the run after it reports none, sets ``waiting`` and waits
    for ``release``."""

    def __init__(self) -> None:
        super().__init__()
        self.waiting = asyncio.Event()

    async def _run(self, ctx: Any, mode: str) -> GapRunResult:
        if ctx.run_id is None:  # the requested run, after the resumed one
            self.release.clear()
            ctx = replace(ctx, on_progress=lambda *_: self.waiting.set())
        return await super()._run(ctx, mode)


async def test_the_item_counts_of_a_resumed_run_are_not_shown_for_the_run_after_it(tmp_path):
    await store_build(tmp_path, "build-1", minutes=0)
    await store_build(tmp_path, "build-2", minutes=5, report=REPORT)
    runs = MemoryGapRunStore()
    await runs.create_run(
        GapRunRecord(
            project_id=PROJECT,
            run_id="run-old",
            mode="full",
            build_id="build-1",
            started_at=datetime(2026, 11, 1, tzinfo=UTC),
            progress={"scope": "done", "close": "running"},
        )
    )
    run = QuietNextRun()
    runner = make_gap_runner(tmp_path, run, runs=runs)

    await runner.after_build(PROJECT, "build-2")
    await asyncio.wait_for(run.waiting.wait(), 5)
    state = await runner.status(PROJECT)
    run.release.set()
    await drained(runner)

    assert (state.status, state.build_id, state.step) == ("running", "build-2", "close")
    assert (state.step_items_done, state.step_items_total) == (None, None)


async def test_resuming_the_run_of_the_same_build_runs_once(tmp_path):
    await store_build(tmp_path, "build-1", minutes=0)
    runs = MemoryGapRunStore()
    await runs.create_run(
        GapRunRecord(
            project_id=PROJECT,
            run_id="run-old",
            mode="update",
            build_id="build-1",
            started_at=datetime(2026, 11, 1, tzinfo=UTC),
        )
    )
    run = StubGapRun()
    runner = make_gap_runner(tmp_path, run, runs=runs)

    await runner.after_build(PROJECT, "build-1")
    await drained(runner)

    assert [context.run_id for context in run.contexts] == ["run-old"]


async def test_a_broken_chain_gives_no_change_reports_and_says_why(tmp_path, caplog):
    await store_build(tmp_path, "build-2", minutes=5)
    runs = MemoryGapRunStore()
    await finished_run(runs, "run-1", "build-gone")
    run = StubGapRun()
    runner = make_gap_runner(tmp_path, run, runs=runs)

    with caplog.at_level("INFO"):
        await runner.after_build(PROJECT, "build-2")
        await drained(runner)

    assert run.contexts[0].changes == ()
    [missing] = events(caplog, "api.gap.change_reports_missing")
    logged = fields(missing)
    assert {name: logged[name] for name in ("build_id", "last_build_id", "reason", "missing_build_id")} == {
        "build_id": "build-2",
        "last_build_id": "build-gone",
        "reason": "since_build_unknown",
        "missing_build_id": "build-gone",
    }


async def test_after_a_failed_gap_run_the_next_run_gets_no_change_reports(tmp_path, caplog):
    await store_build(tmp_path, "build-1", minutes=0)
    await store_build(tmp_path, "build-2", minutes=5, report=REPORT)
    runs = MemoryGapRunStore()
    await finished_run(runs, "run-1", "build-1", status="failed")
    run = StubGapRun()
    runner = make_gap_runner(tmp_path, run, runs=runs)

    with caplog.at_level("INFO"):
        await runner.after_build(PROJECT, "build-2")
        await drained(runner)

    assert run.contexts[0].changes == ()
    [missing] = events(caplog, "api.gap.change_reports_missing")
    assert fields(missing)["reason"] == "last_gap_run_failed"


async def finished_run(runs: MemoryGapRunStore, run_id: str, build_id: str, *, status: str = "completed") -> None:
    await runs.create_run(
        GapRunRecord(project_id=PROJECT, run_id=run_id, mode="update", build_id=build_id, started_at=datetime.now(UTC))
    )
    await runs.finish_run(PROJECT, GapRunResult(run_id=run_id, mode="update", build_id=build_id, status=status))


# Full runs, noise reports, closing ---------------------------------------------------------------------------------


async def test_a_full_run_needs_a_finished_build(tmp_path):
    runner = make_gap_runner(tmp_path)

    with pytest.raises(NoGraphBuildError):
        await runner.start_full(PROJECT)


async def test_a_full_run_runs_on_the_latest_build_and_a_second_start_joins_it(tmp_path):
    await store_build(tmp_path, "build-1", minutes=0)
    await store_build(tmp_path, "build-2", minutes=5)
    run = StubGapRun(block=True)
    runner = make_gap_runner(tmp_path, run)

    first = await runner.start_full(PROJECT)
    await asyncio.wait_for(run.started.wait(), 5)
    second = await runner.start_full(PROJECT)
    run.release.set()
    await drained(runner)

    assert first.status in {"queued", "running"} and second.status == "running"
    assert run.modes == ["full"]
    assert run.contexts[0].build.build_id == "build-2"


async def test_the_noise_report_of_a_finished_run(tmp_path):
    await store_build(tmp_path, "build-1", minutes=0)
    runner = make_gap_runner(tmp_path)
    await runner.after_build(PROJECT, "build-1")
    await drained(runner)
    run_id = (await runner.status(PROJECT)).run_id
    assert run_id is not None

    assert await runner.noise(PROJECT, run_id) == NOISE
    assert await runner.noise(OTHER, run_id) is None
    assert await runner.noise(PROJECT, "unknown") is None
    assert await runner.noise(PROJECT, "../escape") is None


async def test_closing_cancels_the_running_run_and_refuses_new_ones(tmp_path):
    await store_build(tmp_path, "build-1", minutes=0)
    run = StubGapRun(block=True)
    runner = make_gap_runner(tmp_path, run)
    await runner.after_build(PROJECT, "build-1")
    await asyncio.wait_for(run.started.wait(), 5)

    await runner.aclose()
    await runner.after_build(PROJECT, "build-1")

    with pytest.raises(RunnerClosedError):
        await runner.start_site(PROJECT, "GAP::1")
    with pytest.raises(RunnerClosedError):
        await runner.start_full(PROJECT)
    assert len(run.contexts) == 1
    assert (await runner.status(PROJECT)).error_code == "interrupted"


async def test_the_service_is_built_once_from_the_runner_resources(tmp_path):
    gap = GapSettings(ai_answers=False)
    runner = make_gap_runner(tmp_path, gap=gap)
    builds = object()
    runner.use_builds(builds)

    first = await runner.service()
    again = await runner.service()

    args, kwargs = first
    assert first is again
    assert args[0] == "executor" and args[1] == "reader" and args[4:] == ("records", "amendments")
    gateway = kwargs.pop("gateway")
    assert kwargs == {"settings": gap, "plan": "plan", "builds": builds, "holds": "holds"}
    await runner.aclose()
    assert gateway.closed  # the gap_edits gateway closes with the runner


# Site runs and staged answers ------------------------------------------------------------------------------------


class ApplyService:
    """A ``GapService`` with ``apply_now`` and ``pending_answers``: records each apply; ``pending`` is what
    ``pending_answers`` finds."""

    def __init__(self, *, pending: PendingAnswers | None = None) -> None:
        self.calls: list[tuple[str, str]] = []
        self.pending = pending or PendingAnswers()
        self.recovered: list[str] = []

    async def pending_answers(self, project_id: str) -> PendingAnswers:
        self.recovered.append(project_id)
        return self.pending

    async def apply_now(self, project_id: str, *, by: str) -> ApplyResult:
        self.calls.append((project_id, by))
        return ApplyResult(gap_ids=("GAP::A",), build="started")


async def test_a_raised_gap_queues_a_site_run_at_the_head_on_the_build_of_the_last_gap_run_when_it_starts(tmp_path):
    await store_build(tmp_path, "build-1", minutes=0)
    await store_build(tmp_path, "build-2", minutes=5, report=REPORT)
    await store_build(tmp_path, "build-3", minutes=10)
    runs = MemoryGapRunStore()
    await finished_run(runs, "run-1", "build-1")
    run = StubGapRun(block=True)
    runner = make_gap_runner(tmp_path, run, runs=runs)

    await runner.after_build(PROJECT, "build-2")
    await asyncio.wait_for(run.started.wait(), 5)
    await runner.after_build(PROJECT, "build-3")
    await runner.start_site(PROJECT, "GAP::NEW")
    queued = await runner.status(PROJECT)
    run.release.set()
    await drained(runner)

    assert queued.queued == 2
    assert run.modes == ["update", "site", "update"]  # the site run goes before the waiting update run
    assert run.site_ids == [(), ("GAP::NEW",), ()]
    # The site run reads the build of the latest finished gap run when it starts: the update run on build-2.
    assert [context.build.build_id for context in run.contexts] == ["build-2", "build-2", "build-3"]


async def test_a_site_run_without_a_gap_run_runs_on_the_latest_build(tmp_path):
    await store_build(tmp_path, "build-1", minutes=0)
    run = StubGapRun()
    runner = make_gap_runner(tmp_path, run)

    await runner.start_site(PROJECT, "GAP::NEW")
    await drained(runner)

    assert (run.modes, run.site_ids) == (["site"], [("GAP::NEW",)])
    assert run.contexts[0].build.build_id == "build-1"


async def test_a_closed_runner_refuses_a_site_run(tmp_path):
    runner = make_gap_runner(tmp_path)
    await runner.aclose()

    with pytest.raises(RunnerClosedError):
        await runner.start_site(PROJECT, "GAP::NEW")


async def test_a_run_with_ai_answers_leaves_them_staged_for_resolve_gaps(tmp_path):
    await store_build(tmp_path, "build-1", minutes=0)
    run = StubGapRun()
    run.counts = {"gaps_new": 2, "ai_answered": 2}
    service = ApplyService()
    runner = make_gap_runner(tmp_path, run, service=service)
    builds = BuildPort()
    runner.use_builds(builds)

    await runner.after_build(PROJECT, "build-1")
    await drained(runner)

    assert (await runner.status(PROJECT)).counts["ai_answered"] == 2
    assert service.calls == [] and builds.requests == []
    await runner.aclose()


class BuildPort:
    """The build runner as ``BuildRequests``: whether a build runs, and the update builds requested."""

    def __init__(self, *, running: bool = False) -> None:
        self.is_running = running
        self.requests: list[tuple[str, str, bool]] = []

    def running(self, project_id: str) -> bool:
        del project_id
        return self.is_running

    async def request_update_build(self, project_id: str, reason: str, *, immediate: bool) -> str:
        self.requests.append((project_id, reason, immediate))
        return "started"


async def test_recovery_applies_no_staged_answer_and_reports_the_deleted_orphans(tmp_path, caplog):
    service = ApplyService(pending=PendingAnswers(orphans=2))
    runner = make_gap_runner(tmp_path, service=service)
    builds = BuildPort()
    runner.use_builds(builds)

    with caplog.at_level("INFO"):
        runner.start_recovery()
        await asyncio.wait_for(runner._recovery, 5)

    assert service.recovered == [PROJECT] and service.calls == [] and builds.requests == []
    [recovered] = events(caplog, "api.gap.recovered")
    assert (fields(recovered)["build"], fields(recovered)["gap_run"], fields(recovered)["orphans"]) == (None, False, 2)
    await runner.aclose()


async def test_recovery_requests_the_build_an_apply_never_got(tmp_path):
    await store_build(tmp_path, "build-1", minutes=0)  # before the apply
    service = ApplyService(pending=PendingAnswers(apply_requested_at=T0 + timedelta(minutes=5)))
    runner = make_gap_runner(tmp_path, service=service)
    builds = BuildPort()
    runner.use_builds(builds)

    await runner.recover(PROJECT)

    assert builds.requests == [(PROJECT, "gap_answers", False)]
    await runner.aclose()


async def test_recovery_leaves_an_apply_whose_build_runs(tmp_path):
    service = ApplyService(pending=PendingAnswers(apply_requested_at=T0))
    runner = make_gap_runner(tmp_path, service=service)
    builds = BuildPort(running=True)
    runner.use_builds(builds)

    await runner.recover(PROJECT)

    assert builds.requests == []
    await runner.aclose()


async def test_recovery_queues_the_gap_run_a_finished_apply_build_missed(tmp_path):
    await store_build(tmp_path, "build-1", minutes=0)
    await store_build(tmp_path, "build-2", minutes=10)  # the apply build
    runs = MemoryGapRunStore()
    await finished_run(runs, "run-1", "build-1")
    run = StubGapRun()
    service = ApplyService(pending=PendingAnswers(apply_requested_at=T0 + timedelta(minutes=5)))
    runner = make_gap_runner(tmp_path, run, runs=runs, service=service)
    builds = BuildPort()
    runner.use_builds(builds)

    await runner.recover(PROJECT)
    await drained(runner)

    assert builds.requests == [] and run.modes == ["update"]
    assert run.contexts[0].build.build_id == "build-2"
    await runner.aclose()


async def test_recovery_does_nothing_when_the_apply_build_had_its_gap_run(tmp_path):
    await store_build(tmp_path, "build-2", minutes=10)
    runs = MemoryGapRunStore()
    await finished_run(runs, "run-2", "build-2")
    run = StubGapRun()
    service = ApplyService(pending=PendingAnswers(apply_requested_at=T0 + timedelta(minutes=5)))
    runner = make_gap_runner(tmp_path, run, runs=runs, service=service)
    builds = BuildPort()
    runner.use_builds(builds)

    await runner.recover(PROJECT)

    assert builds.requests == [] and run.modes == []
    await runner.aclose()


async def test_a_failure_of_recovery_is_logged_and_never_raised(tmp_path, caplog):
    service = ApplyService()

    async def broken(_project_id: str) -> PendingAnswers:
        raise ConnectionError("down")

    service.pending_answers = broken
    runner = make_gap_runner(tmp_path, service=service)

    with caplog.at_level("INFO"):
        await runner.recover(PROJECT)

    [failed] = events(caplog, "api.gap.recover_failed")
    assert fields(failed)["error_type"] == "ConnectionError"
    await runner.aclose()


# Plan view -------------------------------------------------------------------------------------------------------


class Task:
    def __init__(self, task_id: str, story_id: str, status: str, *implements: str) -> None:
        self.task_id, self.story_id, self.status, self.implements = task_id, story_id, status, implements


class TaskReader:
    async def tasks(self, _project_id):
        return [
            Task("T-1", "S-1", "pending", "REQ-1"),
            Task("T-2", "S-2", "completed", "REQ-1", "REQ-2"),
            Task("T-3", "S-2", "pending", "REQ-OLD"),
        ]


class NodeReader:
    async def nodes(self, _project_id):
        return [
            GraphNode(spec_id="REQ-1", uuid="1", label="Requirement", name="One", spec_id_aliases=("REQ-OLD",)),
            GraphNode(spec_id="REQ-2", uuid="2", label="Requirement", name="Two"),
        ]


async def test_the_plan_view_lists_tasks_and_stories_per_spec_id_through_aliases():
    view = PlanReaderView(TaskReader(), NodeReader())

    tasks = await view.tasks_for(PROJECT, ["REQ-OLD", "REQ-2", "REQ-9"])
    stories = await view.stories_for(PROJECT, ["REQ-1"])

    assert [ref.task_id for ref in tasks["REQ-OLD"]] == ["T-1", "T-2", "T-3"]
    assert tasks["REQ-2"] == (TaskRef(task_id="T-2", story_id="S-2", status="completed"),)
    assert tasks["REQ-9"] == ()
    assert stories == {"REQ-1": ("S-1", "S-2")}
    assert await view.tasks_for(PROJECT, []) == {}


# Plan link -------------------------------------------------------------------------------------------------------


async def test_a_failed_gap_run_never_stops_the_plan_run(tmp_path, caplog):
    log: list[str] = []
    run = StubGapRun(fail=ConfigurationError("unfinished_gap_run", run_id="r"), log=log)
    pipeline = make_pipeline(tmp_path, log, run)

    with caplog.at_level("INFO"):
        await pipeline.build()
        await pipeline.plans.start(PROJECT)
        await asyncio.wait_for(pipeline.plans._runs[PROJECT].task, 5)
    await pipeline.aclose()

    assert log == ["build:build-1", "gap:build-1", "plan:build-1"]
    assert len(events(caplog, "api.gap.failed")) == 1
    assert events(caplog, "api.plan.gap_wait_failed") == []


async def test_a_plan_run_without_a_gap_run_queued_starts_at_once(tmp_path):
    log: list[str] = []
    pipeline = make_pipeline(tmp_path, log, StubGapRun(log=log))
    await pipeline.build()
    await drained(pipeline.gaps)

    await pipeline.plans.start(PROJECT)
    await asyncio.wait_for(pipeline.plans._runs[PROJECT].task, 5)
    await pipeline.aclose()

    assert log == ["build:build-1", "gap:build-1", "plan:build-1"]


# Builds that only applied answers ----------------------------------------------------------------------------------


async def store_plan(root: Any, build_id: str, versions: dict[str, int]) -> None:
    """The plan artifact of a stored build: its documents (lineage to the version the build read)."""

    documents = [
        {"document_id": lineage, "revision_id": f"{lineage}@{version}", "version": version, "path": f"{lineage}.md"}
        | {"title": lineage}
        for lineage, version in versions.items()
    ]
    payload = {"mode": "update", "change_set": {}, "documents": documents, "fragments": []}
    await open_file_stores(root).builds.put_artifact(PROJECT, build_id, "plan", payload)


@pytest.mark.parametrize(
    ("after", "answers_only"),
    [
        pytest.param({"doc:a": 1, "doc:b": 3, clarifications_lineage(PROJECT): 1}, True, id="answers-only"),
        pytest.param({"doc:a": 2, "doc:b": 3}, False, id="a-new-upload"),
        pytest.param({"doc:a": 1, "doc:b": 3, "doc:c": 1}, False, id="a-new-document"),
        pytest.param({"doc:a": 1}, False, id="a-removed-document"),
        pytest.param(None, False, id="no-plan"),
    ],
)
async def test_an_update_run_after_builds_that_only_applied_answers_investigates_no_new_site(
    tmp_path, after, answers_only
):
    await store_build(tmp_path, "build-1", minutes=0)
    await store_build(tmp_path, "build-2", minutes=5, report=REPORT)
    await store_plan(tmp_path, "build-1", {"doc:a": 1, "doc:b": 3})
    if after is not None:
        await store_plan(tmp_path, "build-2", after)
    runs = MemoryGapRunStore()
    await finished_run(runs, "run-1", "build-1")
    run = StubGapRun()
    runner = make_gap_runner(tmp_path, run, runs=runs)

    await runner.after_build(PROJECT, "build-2")
    await drained(runner)

    assert [context.answers_only for context in run.contexts] == [answers_only]


async def test_the_first_gap_run_and_a_full_run_are_never_answers_only(tmp_path):
    await store_build(tmp_path, "build-1", minutes=0)
    await store_plan(tmp_path, "build-1", {"doc:a": 1})
    run = StubGapRun()
    runner = make_gap_runner(tmp_path, run)

    await runner.after_build(PROJECT, "build-1")
    await drained(runner)
    await store_build(tmp_path, "build-2", minutes=5)
    await store_plan(tmp_path, "build-2", {"doc:a": 1})
    await runner.start_full(PROJECT)
    await drained(runner)

    assert [(context.answers_only, mode) for context, mode in zip(run.contexts, run.modes, strict=True)] == [
        (False, "update"),
        (False, "full"),
    ]
