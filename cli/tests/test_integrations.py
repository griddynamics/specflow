from __future__ import annotations

from pathlib import Path

from graphico_cli import integrations as it

CLAUDE_LIST = """Checking MCP server health...

graphico: http://localhost:8102/mcp (HTTP) - ✓ Connected
claude.ai Notion: https://mcp.notion.com/mcp - ✓ Connected
atlassian: https://mcp.atlassian.com/v2/mcp (HTTP) - ! Needs authentication
local-fs: npx -y @modelcontextprotocol/server-filesystem /tmp - ✓ Connected
DropboxMCP: https://mcp.dropbox.com/mcp (HTTP) - ✓ Connected
"""

CODEX = """
[mcp_servers.linear]
url = "https://mcp.linear.app/mcp"

[mcp_servers.stdio]
command = "x"
"""


def test_parse_claude_list_reads_name_and_url() -> None:
    servers = it.parse_claude_list(CLAUDE_LIST)
    assert it.Server("claude.ai Notion", "https://mcp.notion.com/mcp", it.CONNECTED) in servers
    assert it.Server("atlassian", "https://mcp.atlassian.com/v2/mcp", it.NEEDS_AUTH) in servers
    assert all(s.name != "local-fs" for s in servers)


def test_parse_codex_config() -> None:
    assert it.parse_codex_config(CODEX) == [it.Server("linear", "https://mcp.linear.app/mcp"), it.Server("stdio", "")]
    assert it.parse_codex_config("not [toml") == []


def test_detect_ready_no_mcp_and_unknown() -> None:
    found = it.detect(it.parse_claude_list(CLAUDE_LIST), it.parse_codex_config(CODEX))
    assert found["notion"] == it.READY
    assert found["jira"] == found["confluence"] == it.SIGN_IN  # one Atlassian server, not signed in (BUG-20)
    assert found["linear"] == it.READY  # from Codex
    assert found["dropbox"] == it.READY
    assert found["box"] == it.NO_MCP  # "DropboxMCP" must not match Box
    assert found["github"] == it.NO_MCP
    unknown = it.detect(None, it.parse_codex_config(CODEX))
    assert unknown["linear"] == it.READY
    assert unknown["notion"] == it.UNKNOWN


def test_every_tool_has_a_verified_https_url_and_docs() -> None:
    for tool in it.TOOLS:
        assert tool.mcp_url is None or tool.mcp_url.startswith("https://")
        assert tool.docs_url.startswith("https://")
        assert tool.add_line is None or tool.add_line.startswith("claude mcp add")


def test_codex_servers_missing_file_is_unknown(tmp_path: Path) -> None:
    assert it.codex_servers(tmp_path / "none.toml") is None
