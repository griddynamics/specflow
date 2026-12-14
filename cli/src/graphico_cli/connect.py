"""`graphico connect`: register the local MCP server with Claude Code or Codex (short-lived tokens, no stored key)."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sys
from pathlib import Path
from typing import Any, Final

from graphico_cli import integrations, paths, proc
from graphico_cli.issuer import MCP_URL

SERVER_NAME: Final = "graphico"
CODEX_TABLE: Final = f"[mcp_servers.{SERVER_NAME}]"


def graphico_command() -> str:
    """Absolute command that runs this launcher (keeps ``GRAPHICO_HOME`` when it is set)."""

    found = shutil.which("graphico")
    base = shlex.quote(found) if found else f"{shlex.quote(sys.executable)} -m graphico_cli"
    prefix = f"{paths.HOME_ENV}={shlex.quote(os.environ[paths.HOME_ENV])} " if os.environ.get(paths.HOME_ENV) else ""
    return f"{prefix}{base}"


def headers_helper() -> str:
    return f"{graphico_command()} token --audience mcp --headers"


def claude_json() -> str:
    return json.dumps({"type": "http", "url": MCP_URL, "headersHelper": headers_helper()})


def claude_argv(scope: str = "user") -> list[str]:
    return ["claude", "mcp", "add-json", "--scope", scope, SERVER_NAME, claude_json()]


def claude_command(scope: str = "user") -> str:
    """The shell line that adds the server to Claude Code."""

    return shlex.join(claude_argv(scope))


def codex_table() -> str:
    helper = json.dumps(headers_helper())  # a TOML basic string is the JSON string
    return f'{CODEX_TABLE}\nurl = "{MCP_URL}"\nhttp_headers_helper = {helper}\n'


def path_warning() -> str:
    """Empty when ``graphico`` is on PATH; else why the saved helper may not work."""

    if shutil.which("graphico"):
        return ""
    return "graphico is not on PATH: the helper runs `python -m graphico_cli`; run `make cli-install` first"


def connect_claude(scope: str = "user") -> tuple[bool, str]:
    if shutil.which("claude") is None:
        return False, "claude not found on PATH; run `graphico connect print` and paste the command"
    proc.run(["claude", "mcp", "remove", "--scope", scope, SERVER_NAME], capture=True)  # a fresh add; may not exist
    done = proc.run(claude_argv(scope), capture=True)
    if done.returncode != 0:
        return False, (done.stderr or done.stdout).strip() or "claude mcp add-json failed"
    return True, f"Claude Code: added '{SERVER_NAME}' ({scope} scope)"


def write_codex(config: Path | None = None) -> tuple[bool, str]:
    """Add or replace the table in ``~/.codex/config.toml``. Codex asks its helper for a fresh token."""

    target = config or Path.home() / ".codex" / "config.toml"
    text = target.read_text(encoding="utf-8") if target.is_file() else ""
    block = re.compile(rf"^{re.escape(CODEX_TABLE)}\n(?:(?!\[).*\n?)*", re.MULTILINE)
    updated = block.sub("", text).rstrip("\n")
    updated = (updated + "\n\n" if updated else "") + codex_table()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(updated, encoding="utf-8")
    return True, f"Codex: wrote {CODEX_TABLE} in {target}"


def snippets() -> str:
    quoted = claude_command()
    return f"Claude Code (run once):\n  {quoted}\n\nCodex (~/.codex/config.toml):\n" + "".join(
        f"  {line}\n" for line in codex_table().splitlines()
    )


def clients() -> dict[str, bool]:
    """Which agent CLIs are on PATH."""

    return {name: shutil.which(name) is not None for name in ("claude", "codex")}


def claude_configured(folder: Path | None = None, config: Path | None = None) -> bool:
    """The graphico server in Claude Code's own config, read directly (``claude mcp list`` health-checks every
    server and can take longer than any sane timeout): user scope and this folder's local scope in
    ``~/.claude.json``, project scope in ``<folder>/.mcp.json``."""

    where = (folder or Path.cwd()).resolve()
    user = _json(config or Path.home() / ".claude.json")
    local = (user.get("projects") or {}).get(str(where)) or {}
    project = _json(where / ".mcp.json")
    return any(SERVER_NAME in (block.get("mcpServers") or {}) for block in (user, local, project))


def _json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def connected_clients(folder: Path | None = None) -> frozenset[str]:
    """Which agent CLIs (claude, codex) have the graphico server."""

    found = {"claude": claude_configured(folder), "codex": is_connected(None, integrations.codex_servers())}
    return frozenset(name for name, ok in found.items() if ok)


def is_connected(claude: list[integrations.Server] | None, codex: list[integrations.Server] | None) -> bool:
    return any(server.name == SERVER_NAME for server in [*(claude or []), *(codex or [])])


def connected(folder: Path | None = None) -> bool:
    return bool(connected_clients(folder))
