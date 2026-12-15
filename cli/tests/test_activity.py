"""The api log, cut to one project: selection, readable lines, and the explanation of a failed build."""

from __future__ import annotations

import json
from typing import Any

from graphico_cli import activity

PID = "p-1"


def row(event: str, rid: str = "r1", at: str = "2026-12-14T19:13:26.760Z", **fields: Any) -> str:
    base = {"asctime": at, "levelname": "INFO", "event": event, "message": event, "request_id": rid}
    return json.dumps({**base, **fields})


def test_parse_lines_joins_by_request_id_and_skips_foreign_and_bad_lines() -> None:
    raw = [
        row("api.graph_build.requested", project_id=PID, documents=2),
        row("graph.llm.retry", attempt=1, call_class="embedding", reason="connection", delay_ms=1983),
        row("graph.llm.retry", rid="r9", attempt=1),  # another request, no link to the project
        row("api.graph_build.requested", rid="r2", project_id="other", documents=5),
        row("graph.llm.retry", rid="r2", attempt=1),  # linked to the other project only
        "not json at all",
        "{broken json",
        '["a list"]',
        "graphico-api  | " + row("api.graph_build.started", rid="r3", at="2026-12-14T19:13:30.000Z", project_id=PID),
        row("parser.started", project_id=PID),  # process noise
    ]
    events = activity.parse_lines(raw, PID)
    assert [e.event for e in events] == ["api.graph_build.requested", "graph.llm.retry", "api.graph_build.started"]
    assert all(e.project_id in (PID, "") for e in events)


def test_parse_lines_keeps_a_shared_request_id_to_the_projects_own_documents() -> None:
    raw = [
        row("document.parse.completed", rid="parser", project_id=PID, document_id="d1", duration_s=0.1),
        row("document.parse.started", rid="parser", document_id="d1", media_type="text/markdown"),
        row("document.parse.started", rid="parser", document_id="d2", media_type="text/markdown"),
    ]
    events = activity.parse_lines(raw, PID)
    assert [e.fields.get("document_id") for e in events] == ["d1", "d1"]


def test_parse_lines_orders_by_time_and_converts_to_local_time() -> None:
    raw = [
        row("api.graph_build.finished", at="2026-12-14T19:20:00.000Z", project_id=PID, status="succeeded"),
        row("api.graph_build.started", at="2026-12-14T19:10:00.000Z", project_id=PID),
    ]
    events = activity.parse_lines(raw, PID)
    assert [e.event for e in events] == ["api.graph_build.started", "api.graph_build.finished"]
    first = activity.format_line(events[0])
    assert first[2] == ":"
    assert first[8:10] == "  "


def event(name: str, **fields: Any) -> activity.Event:
    return activity.parse_lines([row(name, project_id=PID, **fields)], PID)[0]


def test_describe_known_events_and_the_generic_fallback() -> None:
    assert activity.describe(event("api.graph_build.requested", documents=2)) == "Build requested, 2 documents"
    assert (
        activity.describe(
            event("graph.llm.retry", call_class="embedding", attempt=3, reason="connection", delay_ms=5899)
        )
        == "LLM call retried (embedding, attempt 3, connection), next in 5.9s"
    )
    finished = event(
        "api.graph_build.finished", status="succeeded", duration_s=41.2, llm_calls=12, spec_changes={"added": 40}
    )
    assert activity.describe(finished) == "Build succeeded in 41s, 40 added, 12 LLM calls"
    assert activity.describe(event("api.document.uploaded", size_bytes=21872)) == "File uploaded (21 KB)"
    generic = activity.describe(event("graph.consolidate.done", merged=3, notes={"a": 1}, empty=None))
    assert generic == 'consolidate done · merged=3 notes={"a":1}'
    assert "{" not in activity.describe(event("api.graph_build.requested"))  # missing fields: generic, never a crash


def test_explain_known_and_unknown_codes() -> None:
    sentence, fix = activity.explain(
        "llm_unreachable", {"call_class": "embedding", "model": "openai/text-embedding-3-large", "attempts": 4}
    )
    assert sentence == "The LLM gateway did not answer (embedding, openai/text-embedding-3-large, 4 attempts)."
    assert "LLM_GATEWAY_URL" in fix
    assert "graphico doctor" in fix
    assert activity.explain("graph_build_unavailable")[0] == "The graph build is not configured."
    sentence, fix = activity.explain("weird_code", {"error_type": "KeyError"})
    assert "weird_code" in sentence
    assert "KeyError" in sentence
    assert "docker logs" in fix


def test_failure_takes_details_from_the_failure_line() -> None:
    events = activity.parse_lines(
        [
            row(
                "api.graph_build.failed",
                project_id=PID,
                error_code="llm_unreachable",
                error_type="InfrastructureUnavailableError",
                error_fields={"call_class": "embedding", "model": "m", "attempts": 4},
            )
        ],
        PID,
    )
    why = activity.failure(None, events)
    assert why.code == "llm_unreachable"
    assert "(embedding, m, 4 attempts)" in why.sentence
    assert why.text().endswith("llm_unreachable · InfrastructureUnavailableError")
    assert activity.failure("store_unreachable", []).sentence == "The database did not answer."


def test_tail_hands_out_each_event_once() -> None:
    first = [row("api.graph_build.requested", project_id=PID, documents=1)]
    tail = activity.Tail(PID)
    tail.prime(first)
    assert tail.new(first) == []
    more = [*first, row("api.graph_build.started", rid="r2", project_id=PID)]
    assert [e.event for e in tail.new(more)] == ["api.graph_build.started"]
    assert tail.new(more) == []
