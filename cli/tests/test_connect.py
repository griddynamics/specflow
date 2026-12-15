from __future__ import annotations

import json
import subprocess
import tomllib
from pathlib import Path

import pytest

from graphico_cli import connect, proc


def test_claude_config_uses_http_and_a_headers_helper() -> None:
    config = json.loads(connect.claude_json())
    assert config["type"] == "http"
    assert config["url"] == "http://localhost:8102/mcp"
    assert config["headersHelper"].endswith("token --audience mcp --headers")
    assert "Bearer" not in connect.claude_json()  # no token is ever stored


def test_connect_claude_removes_then_adds_user_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(proc, "run", fake)
    monkeypatch.setattr(connect.shutil, "which", lambda _: "/usr/bin/claude")
    ok, _ = connect.connect_claude()
    assert ok
    assert calls[0][:4] == ["claude", "mcp", "remove", "--scope"]
    assert calls[1][:6] == ["claude", "mcp", "add-json", "--scope", "user", "graphico"]


def test_connect_claude_reports_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connect.shutil, "which", lambda _: "/usr/bin/claude")
    monkeypatch.setattr(proc, "run", lambda argv, **_: subprocess.CompletedProcess(argv, 1, "", "boom"))
    assert connect.connect_claude() == (False, "boom")


def test_connect_claude_without_the_binary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connect.shutil, "which", lambda _: None)
    ok, message = connect.connect_claude()
    assert not ok
    assert "graphico connect print" in message


def test_codex_table_is_written_once_and_keeps_other_tables(tmp_path: Path) -> None:
    config = tmp_path / ".codex" / "config.toml"
    config.parent.mkdir()
    config.write_text('model = "x"\n\n[mcp_servers.other]\nurl = "https://o"\n')
    connect.write_codex(config)
    connect.write_codex(config)
    data = tomllib.loads(config.read_text())
    assert data["model"] == "x"
    assert data["mcp_servers"]["other"]["url"] == "https://o"
    table = data["mcp_servers"]["graphico"]
    assert table["url"] == "http://localhost:8102/mcp"
    assert table["http_headers_helper"].endswith("token --audience mcp --headers")
    assert config.read_text().count("[mcp_servers.graphico]") == 1


def test_helper_keeps_graphico_home(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GRAPHICO_HOME", "/tmp/gh x")
    assert connect.headers_helper().startswith("GRAPHICO_HOME='/tmp/gh x' ")


def test_print_shows_both_snippets() -> None:
    text = connect.snippets()
    assert "claude mcp add-json --scope user graphico" in text
    assert "[mcp_servers.graphico]" in text
