from __future__ import annotations

import json
from pathlib import Path

import httpx

from graphico_cli import sources
from graphico_cli.api import Api, ApiError

PID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def make_tree(tmp_path: Path) -> Path:
    (tmp_path / "docs" / ".git").mkdir(parents=True)
    (tmp_path / "docs" / "a.md").write_text("# a")
    (tmp_path / "docs" / "b.PDF").write_bytes(b"%PDF-1.4 x")
    (tmp_path / "docs" / "old.doc").write_bytes(b"x")
    (tmp_path / "docs" / "pic.png").write_bytes(b"x")
    (tmp_path / "docs" / "empty.md").write_text("")
    (tmp_path / "docs" / ".git" / "c.md").write_text("no")
    (tmp_path / "docs" / ".claude" / "skills").mkdir(parents=True)
    (tmp_path / "docs" / ".claude" / "skills" / "SKILL.md").write_text("skill")
    (tmp_path / "x.drawio.svg").write_text("<svg/>")
    return tmp_path


def test_collect_filters_by_extension_and_lists_skips(tmp_path: Path) -> None:
    root = make_tree(tmp_path)
    found = sources.collect([root / "docs", root / "x.drawio.svg", root / "missing"])
    names = sorted(p.name for p in found.files)
    assert names == ["a.md", "b.PDF", "x.drawio.svg"]
    reasons = {s.path.name: s.reason for s in found.skipped}
    assert reasons["old.doc"].startswith("legacy")
    assert reasons["empty.md"] == "empty"
    assert reasons["missing"] == "not found"
    assert "pic.png" not in reasons  # unsupported files inside a folder are ignored quietly


def test_collect_reports_an_unsupported_file_named_directly(tmp_path: Path) -> None:
    file = tmp_path / "a.png"
    file.write_bytes(b"x")
    assert sources.collect([file]).skipped[0].reason == "unsupported type"


def test_upload_batch_flow(tmp_path: Path) -> None:
    root = make_tree(tmp_path)
    found = sources.collect([root / "docs"])
    calls: list[tuple[str, str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls.append((request.method, path, dict(request.headers)))
        assert request.headers["authorization"] == "Bearer t"
        if path.endswith("/sources/uploads"):
            assert json.loads(request.content) == {"expected_files": 2, "name": "batch"}
            return httpx.Response(201, json={"source": {"id": "sid-1"}})
        if path.endswith("/files"):
            outcome = "added" if request.url.params["filename"] == "a.md" else "already_in_project"
            return httpx.Response(201, json={"outcome": outcome})
        return httpx.Response(200, json={"source": {"id": "sid-1"}})

    api = Api(token=lambda: "t", transport=httpx.MockTransport(handler))
    seen: list[str] = []
    result = sources.upload(api, PID, found.files, name="batch", on_file=lambda p, o: seen.append(f"{p.name}:{o}"))
    assert [(m, p.rsplit("/", 1)[-1]) for m, p, _ in calls] == [
        ("POST", "uploads"),
        ("POST", "files"),
        ("POST", "files"),
        ("POST", "end"),
    ]
    file_headers = calls[1][2]
    assert file_headers["content-type"] == "text/markdown"
    assert file_headers["content-length"] == "3"
    assert (result.added, result.already, result.source_id) == (1, 1, "sid-1")
    assert seen == ["a.md:added", "b.PDF:already_in_project"]


def test_upload_collects_a_failed_file_and_still_ends(tmp_path: Path) -> None:
    file = tmp_path / "a.md"
    file.write_text("x")
    ended: list[bool] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/sources/uploads"):
            return httpx.Response(201, json={"source": {"id": "s"}})
        if request.url.path.endswith("/files"):
            return httpx.Response(413, json={"error": {"code": "file_too_large", "message": "too big"}})
        ended.append(True)
        return httpx.Response(204)

    api = Api(token=lambda: "t", transport=httpx.MockTransport(handler))
    result = sources.upload(api, PID, [file])
    assert result.failed[0].reason.startswith("too big (file_too_large")
    assert ended == [True]


def test_api_error_carries_code() -> None:
    api = Api(
        token=lambda: "t",
        transport=httpx.MockTransport(
            lambda r: httpx.Response(404, json={"error": {"code": "project_not_found", "message": "No"}})
        ),
    )
    try:
        api.get_project(PID)
    except ApiError as error:
        assert error.code == "project_not_found"
        assert error.status == 404
