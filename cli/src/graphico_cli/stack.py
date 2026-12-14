"""The `graphico` compose project: command construction, start/stop, health."""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import httpx

from graphico_cli import envfile, issuer, paths, proc

PROJECT: Final = "graphico"
SERVICES: Final = ("postgres", "issuer", "api", "mcp")
API_PORT: Final = 8100
MCP_PORT: Final = 8102
API_READY: Final = f"http://127.0.0.1:{API_PORT}/readyz"
MCP_READY: Final = f"http://127.0.0.1:{MCP_PORT}/readyz"
WAIT_TIMEOUT: Final = 600
API_LOG_LINES: Final = 3000  # how far back the activity of a project is read
DB_CONTAINER: Final = "graphico-postgres"
DB_USER: Final = "specflow"
VOLUMES: Final = ("graphico-postgres-data", "graphico-graph-state", "graphico-api-tmp")
MISMATCH: Final = (
    "the database was made with other passwords than .env.local now has (was .env.local regenerated?). "
    "Put the old .env.local back, or run `graphico reset` to delete local Graphico data and start fresh"
)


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


def prepare(root: Path) -> str:
    """Before every start: fresh issuer files in a fresh issuer container (it serves a bind mount, which goes stale
    when ``~/.graphico`` is deleted and made again); and, when a database volume exists, postgres up and its password
    checked against ``.env.local``. Empty when the start can go on, else what the user must do."""

    issuer.write_public()
    proc.run(compose_argv(root, "rm", "--stop", "--force", "issuer"), env=compose_env(), cwd=root, capture=True)
    if not volume_exists(VOLUMES[0]):
        return ""
    started = proc.run(
        compose_argv(root, "up", "-d", "--wait", "--wait-timeout", "120", "postgres"),
        env=compose_env(),
        cwd=root,
        capture=True,
    )
    if started.returncode != 0:
        return ""  # the full start reports it
    password = envfile.read(paths.env_file(root)).get("DATABASE_PASSWORD", "")
    return "" if database_password_ok(password) else MISMATCH


def volume_exists(name: str) -> bool:
    return proc.run(["docker", "volume", "inspect", name], capture=True).returncode == 0


def database_password_ok(password: str) -> bool:
    """Log in through the container's network address: the image trusts its socket and loopback without a
    password, and asks for one everywhere else (the api's path). The password goes by environment."""

    login = f'psql -h "$(hostname -i)" -U {DB_USER} -d {DB_USER} -tAc "select 1"'
    argv = ["docker", "exec", "-e", "PGPASSWORD", DB_CONTAINER, "sh", "-c", login]
    try:
        done = proc.run(argv, env={**os.environ, "PGPASSWORD": password}, capture=True, timeout=20)
    except subprocess.TimeoutExpired:
        return False
    return done.returncode == 0


def reset(root: Path) -> int:
    """Stop the stack and delete its data volumes. Never ``down -v``: the merged files also name ``specflow-*``
    volumes of the team stack."""

    down_code = proc.run(compose_argv(root, "down"), env=compose_env(), cwd=root, capture=True).returncode
    existing = [name for name in VOLUMES if volume_exists(name)]
    if not existing:
        return down_code
    return proc.run(["docker", "volume", "rm", *existing], capture=True).returncode or down_code


def up(root: Path, *, build: bool = False) -> int:
    return proc.run(up_argv(root, build=build), env=compose_env(), cwd=root).returncode


def down(root: Path) -> int:
    return run(root, "down")


def up_stream(root: Path, on_line: Callable[[str], None], *, build: bool = False) -> int:
    """Like :func:`up` (after :func:`prepare`) with the output handed to ``on_line`` and stdin closed."""

    problem = prepare(root)
    if problem:
        on_line(problem)
        return 1
    return proc.stream(up_argv(root, build=build), on_line, env=compose_env(), cwd=root)


def up_quiet(root: Path, *, build: bool = False) -> tuple[int, list[str]]:
    """Start the stack with compose's progress held back; the exit code and the last meaningful lines."""

    lines: list[str] = []
    code = proc.stream(up_argv(root, build=build), lines.append, env=compose_env(), cwd=root)
    noise = ("Waiting", "Running", "Created", "Creating", "Healthy", "Starting", "Started", "Pulling")
    tail = [line for line in lines if line.strip() and not line.strip().split(" ", 2)[-1].startswith(noise)]
    return code, (tail or lines)[-12:]


def restart(root: Path) -> int:
    return proc.run(compose_argv(root, "restart"), env=compose_env(), cwd=root, detached=True).returncode


def pull(root: Path) -> int:
    """Pull newer images, then recreate what changed."""

    code = proc.run(compose_argv(root, "pull", *SERVICES), env=compose_env(), cwd=root, detached=True).returncode
    return code or proc.run(up_argv(root), env=compose_env(), cwd=root, detached=True).returncode


def stop(root: Path) -> int:
    return proc.run(compose_argv(root, "down"), env=compose_env(), cwd=root, detached=True).returncode


def log_tail(root: Path, service: str | None, lines: int = 200) -> list[str]:
    """The last log lines (all services when ``service`` is None); empty when docker says nothing."""

    args = ("logs", "--no-color", "--tail", str(lines), *([service] if service else []))
    try:
        done = proc.run(compose_argv(root, *args), env=compose_env(), cwd=root, capture=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return []
    return (done.stdout + done.stderr).splitlines()


@dataclass(frozen=True, slots=True)
class ServiceState:
    name: str
    state: str  # compose state: running, exited, restarting, created, ...
    health: str  # healthy, unhealthy, starting or ""
    image: str = ""
    ports: str = ""
    uptime: str = ""


def parse_ps(output: str) -> list[ServiceState]:
    """``docker compose ps --format json`` prints one JSON object per line (older Compose: one array)."""

    text = output.strip()
    if not text:
        return []
    try:
        rows = json.loads(text) if text.startswith("[") else [json.loads(line) for line in text.splitlines() if line]
    except ValueError:
        return []
    found: dict[str, ServiceState] = {}
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        publishers = row.get("Publishers") or []
        ports = ", ".join(
            sorted({str(p["PublishedPort"]) for p in publishers if isinstance(p, dict) and p.get("PublishedPort")})
        )
        name = str(row.get("Service") or row.get("Name", ""))
        found[name] = ServiceState(
            name,
            str(row.get("State", "")),
            str(row.get("Health", "")),
            str(row.get("Image", "")),
            ports,
            str(row.get("RunningFor", "")),
        )
    return [found[name] for name in SERVICES if name in found]


def service_states(root: Path) -> list[ServiceState]:
    try:
        done = proc.run(
            compose_argv(root, "ps", "--all", "--format", "json"),
            env=compose_env(),
            cwd=root,
            capture=True,
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    return parse_ps(done.stdout) if done.returncode == 0 else []


def own_ports() -> set[int]:
    """Host ports our own containers publish: a half-started stack holds them, which is no conflict."""

    try:
        done = proc.run(
            ["docker", "ps", "--filter", "name=^graphico-", "--format", "{{.Ports}}"], capture=True, timeout=10
        )
    except (OSError, subprocess.TimeoutExpired):
        return set()
    return {int(port) for port in re.findall(r":(\d+)->", done.stdout)} if done.returncode == 0 else set()


def state_word(item: ServiceState | None) -> str:
    """One word for a service row."""

    if item is None or item.state in ("", "exited", "dead"):
        return "STOPPED"
    if item.state == "running":
        return {"unhealthy": "UNHEALTHY", "starting": "STARTING"}.get(item.health, "RUNNING")
    return "STARTING"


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
