"""The tools an agent can import from or export to, their official remote MCPs, and detection of which the
user's agents already have. URLs were checked against each vendor's own documentation; ``None`` means not verified."""

from __future__ import annotations

import re
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

from graphico_cli import proc

READY: Final = "READY"
SIGN_IN: Final = "SIGN IN"  # the MCP is added but the agent is not signed in to it yet
ERROR: Final = "ERROR"  # the MCP is added but the agent could not connect to it
NO_MCP: Final = "NO MCP"
UNKNOWN: Final = "UNKNOWN"
# Health of a server as `claude mcp list` reports it after " - " ("" when unknown, as for Codex servers).
CONNECTED: Final = "connected"
NEEDS_AUTH: Final = "needs_auth"
FAILED: Final = "failed"
LIST_TIMEOUT: Final = 10.0


@dataclass(frozen=True, slots=True)
class Tool:
    key: str
    name: str
    kinds: tuple[str, ...]
    mcp_url: str | None
    add_line: str | None
    docs_url: str
    note: str = ""
    name_hints: tuple[str, ...] = ()


TOOLS: Final = (
    Tool(
        "notion",
        "Notion",
        ("import",),
        "https://mcp.notion.com/mcp",
        "claude mcp add --transport http notion https://mcp.notion.com/mcp",
        "https://developers.notion.com/guides/mcp/get-started-with-mcp",
        name_hints=("notion",),
    ),
    Tool(
        "confluence",
        "Confluence",
        ("import",),
        "https://mcp.atlassian.com/v2/mcp",
        "claude mcp add --transport http atlassian https://mcp.atlassian.com/v2/mcp",
        "https://support.atlassian.com/atlassian-rovo-mcp-server/docs/getting-started-with-the-atlassian-remote-mcp-server/",
        "Atlassian Rovo MCP: one server for Jira and Confluence",
        ("atlassian", "confluence"),
    ),
    Tool(
        "jira",
        "Jira",
        ("export", "import"),
        "https://mcp.atlassian.com/v2/mcp",
        "claude mcp add --transport http atlassian https://mcp.atlassian.com/v2/mcp",
        "https://support.atlassian.com/atlassian-rovo-mcp-server/docs/getting-started-with-the-atlassian-remote-mcp-server/",
        "Atlassian Rovo MCP: one server for Jira and Confluence",
        ("atlassian", "jira"),
    ),
    Tool(
        "linear",
        "Linear",
        ("export", "import"),
        "https://mcp.linear.app/mcp",
        "claude mcp add --transport http linear https://mcp.linear.app/mcp",
        "https://linear.app/docs/mcp",
        name_hints=("linear",),
    ),
    Tool(
        "google-drive",
        "Google Drive",
        ("import",),
        "https://drivemcp.googleapis.com/mcp/v1",
        "claude mcp add --transport http --client-id <OAUTH_CLIENT_ID> --client-secret google-drive "
        "https://drivemcp.googleapis.com/mcp/v1",
        "https://developers.google.com/workspace/drive/api/guides/configure-mcp-server",
        "Needs your own Google Cloud OAuth client",
        ("drive", "gdrive"),
    ),
    Tool(
        "github",
        "GitHub",
        ("import",),
        "https://api.githubcopilot.com/mcp/",
        "claude mcp add --transport http github https://api.githubcopilot.com/mcp/ "
        '--header "Authorization: Bearer <GITHUB_PAT>"',
        "https://github.com/github/github-mcp-server",
        "Needs a personal access token",
        ("github",),
    ),
    Tool(
        "box",
        "Box",
        ("import",),
        "https://mcp.box.com",
        "claude mcp add --transport http box https://mcp.box.com",
        "https://developer.box.com/guides/box-mcp/setup",
        "An admin enables Box MCP first",
        ("box",),
    ),
    Tool(
        "dropbox",
        "Dropbox",
        ("import",),
        "https://mcp.dropbox.com/mcp",
        "claude mcp add --transport http dropbox https://mcp.dropbox.com/mcp",
        "https://help.dropbox.com/integrations/connect-dropbox-mcp-server",
        name_hints=("dropbox",),
    ),
)

_URL: Final = re.compile(r"https?://\S+")


@dataclass(frozen=True, slots=True)
class Server:
    name: str
    url: str
    health: str = ""


def parse_health(status: str) -> str:
    lowered = status.lower()
    if "needs authentication" in lowered or "auth" in lowered:
        return NEEDS_AUTH
    if "connected" in lowered and "not connected" not in lowered:
        return CONNECTED
    if "fail" in lowered or "✗" in status or "error" in lowered:
        return FAILED
    return ""


def parse_claude_list(output: str) -> list[Server]:
    """Servers of `claude mcp list`: a line is ``<name>: <url or command> - <status>``."""

    servers: list[Server] = []
    for line in output.splitlines():
        match = _URL.search(line)
        if not match:
            continue
        name = line[: match.start()].rstrip().removesuffix(":").strip()
        status = line[match.end() :].rpartition(" - ")[2] if " - " in line[match.end() :] else ""
        servers.append(Server(name, match.group(0).rstrip(")"), parse_health(status)))
    return servers


def parse_codex_config(text: str) -> list[Server]:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return []
    table = data.get("mcp_servers", {})
    return [Server(str(name), str(cfg.get("url", ""))) for name, cfg in table.items() if isinstance(cfg, dict)]


def claude_servers(timeout: float = LIST_TIMEOUT) -> list[Server] | None:
    """``None`` when claude is missing, slow or failing: the answer is then unknown."""

    try:
        done = proc.run(["claude", "mcp", "list"], capture=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return parse_claude_list(done.stdout) if done.returncode == 0 else None


def codex_servers(path: Path | None = None) -> list[Server] | None:
    config = path or Path.home() / ".codex" / "config.toml"
    try:
        return parse_codex_config(config.read_text(encoding="utf-8"))
    except OSError:
        return None


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def matches(tool: Tool, server: Server) -> bool:
    if tool.mcp_url and _host(server.url) == _host(tool.mcp_url):
        return True
    words = set(re.split(r"[^a-z0-9]+", server.name.lower()))
    return any(hint in words for hint in tool.name_hints)


def detect(claude: list[Server] | None, codex: list[Server] | None) -> dict[str, str]:
    """READY when an agent has a matching server it can use (connected, or of unknown health as Codex servers are);
    SIGN IN when the only matches need authentication, ERROR when they fail to connect; NO MCP when claude answered
    and none matches; else UNKNOWN."""

    result: dict[str, str] = {}
    known = [*(claude or []), *(codex or [])]
    for tool in TOOLS:
        health = {server.health for server in known if matches(tool, server)}
        if health & {CONNECTED, ""}:
            result[tool.key] = READY
        elif NEEDS_AUTH in health:
            result[tool.key] = SIGN_IN
        elif health:
            result[tool.key] = ERROR
        elif claude is not None:
            result[tool.key] = NO_MCP
        else:
            result[tool.key] = UNKNOWN
    return result


def detect_installed() -> dict[str, str]:
    return detect(claude_servers(), codex_servers())


IMPORT_PROMPTS: Final = {
    "notion": "Import the Notion page <link> and its subpages into Graphico",
    "confluence": "Import the Confluence space or page <link> into Graphico",
    "jira": "Import the Jira epic <KEY> and its issues into Graphico",
    "linear": "Import the Linear project <link> into Graphico",
    "google-drive": "Import the Google Drive folder <link> into Graphico",
    "github": "Import the docs of the GitHub repository <owner/repo> into Graphico",
    "box": "Import the Box folder <link> into Graphico",
    "dropbox": "Import the Dropbox folder <link> into Graphico",
}
EXPORT_PROMPTS: Final = {
    "jira": "Export the Graphico plan to Jira project <KEY>",
    "linear": "Export the Graphico plan to Linear team <KEY>",
}


def prompt_for(tool: Tool) -> str:
    """The sentence to give the agent (its first kind decides: import or export)."""

    table = EXPORT_PROMPTS if tool.kinds[0] == "export" else IMPORT_PROMPTS
    return table[tool.key]


def runnable(tool: Tool) -> bool:
    """The add line has no ``<placeholder>`` left for the user to fill in."""

    return bool(tool.add_line) and "<" not in str(tool.add_line)
