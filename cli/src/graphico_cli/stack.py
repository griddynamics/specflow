"""The `graphico` compose project: command construction, start/stop, health."""

from __future__ import annotations

import os
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import httpx

from graphico_cli import issuer, paths, proc

PROJECT: Final = "graphico"
SERVICES: Final = ("postgres", "issuer", "api", "mcp")
API_PORT: Final = 8100
MCP_PORT: Final = 8102
API_READY: Final = f"http://127.0.0.1:{API_PORT}/readyz"
MCP_READY: Final = f"http://127.0.0.1:{MCP_PORT}/readyz"
WAIT_TIMEOUT: Final = 600


def compose_argv(root: Path, *args: str) -> list[str]:
    """``docker compose -p graphico`` over the repo compose file, the issuer override and ``.env.local``."""

    return [
        "docker",
        "compose",
        "-p",
        PROJECT,
        "--project-directory",
        str(root),
        "--env-file",
        str(paths.env_file(root)),
        "-f",
        str(root / paths.COMPOSE_FILE),
        "-f",
        str(root / paths.OVERRIDE_FILE),
        *args,
    ]


def compose_env() -> dict[str, str]:
    return {**os.environ, "GRAPHICO_ISSUER_PUBLIC": str(paths.public_dir())}


def up_argv(root: Path, *, build: bool = False) -> list[str]:
    extra = ["--build"] if build else []
    return compose_argv(root, "up", "-d", "--wait", "--wait-timeout", str(WAIT_TIMEOUT), *extra, *SERVICES)


def run(root: Path, *args: str) -> int:
    """Run a compose command with the terminal attached; the exit code."""

    return proc.run(compose_argv(root, *args), env=compose_env(), cwd=root).returncode


def up(root: Path, *, build: bool = False) -> int:
    issuer.write_public()
    return proc.run(up_argv(root, build=build), env=compose_env(), cwd=root).returncode


def down(root: Path) -> int:
    return run(root, "down")


def logs(root: Path, service: str | None, *, follow: bool) -> int:
    args = ["logs", "--tail", "200", *(["-f"] if follow else []), *([service] if service else [])]
    return run(root, *args)


@dataclass(frozen=True, slots=True)
class Health:
    api: bool
    mcp: bool

    @property
    def running(self) -> bool:
        return self.api and self.mcp


def _ready(url: str, client: httpx.Client) -> bool:
    try:
        return client.get(url).status_code == httpx.codes.OK
    except httpx.HTTPError:
        return False


def health(client: httpx.Client | None = None) -> Health:
    with nullcontext(client) if client else httpx.Client(timeout=2.0) as http:
        return Health(api=_ready(API_READY, http), mcp=_ready(MCP_READY, http))
