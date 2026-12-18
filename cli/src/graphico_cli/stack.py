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
STOPPED_STATES: Final = ("exited", "dead", "restarting")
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


def up_args(*, build: bool = False, recreate: bool = False) -> list[str]:
    """``up`` for the four services, waiting until they are healthy."""

    extra = [*(["--build"] if build else []), *(["--force-recreate"] if recreate else [])]
    return ["up", "-d", "--wait", "--wait-timeout", str(WAIT_TIMEOUT), *extra, *SERVICES]


def up_argv(root: Path, *, build: bool = False) -> list[str]:
    return compose_argv(root, *up_args(build=build))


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


_ERROR_WORDS: Final = re.compile(r"error|fail|denied|refused|not found|no such|unable|invalid|missing", re.IGNORECASE)


def last_error(done: subprocess.CompletedProcess[str]) -> str:
    """The line that explains a failed compose command: the last one naming an error, else the last line."""

    lines = [line.strip() for line in f"{done.stdout or ''}\n{done.stderr or ''}".splitlines() if line.strip()]
    return next((line for line in reversed(lines) if _ERROR_WORDS.search(line)), lines[-1] if lines else "")[:200]


def failure_reason(lines: list[str]) -> str:
    """Why a service stopped, from its log tail: the last error record. The engine logs JSON lines with a
    ``message`` (the hint) and, for refused settings, the ``variables`` involved."""

    for raw in reversed(lines):
        head, sep, rest = raw.partition(" | ")
        text = (rest if sep and "{" not in head else raw).strip()
        if not text:
            continue
        try:
            record = json.loads(text)
        except ValueError:
            record = None
        if isinstance(record, dict):
            if str(record.get("levelname", "")).upper() not in ("ERROR", "CRITICAL"):
                continue
            message = str(record.get("message") or record.get("event") or "error")
            variables = record.get("variables")
            names = ", ".join(str(item) for item in variables) if isinstance(variables, list) else ""
            return (f"{message}: {names}" if names else message)[:300]
        if _ERROR_WORDS.search(text):
            return text[:300]
    return ""


def _compose(root: Path, *args: str) -> tuple[int, str]:
    done = proc.run(compose_argv(root, *args), env=compose_env(), cwd=root, detached=True)
    return done.returncode, "" if done.returncode == 0 else last_error(done)


def _start(root: Path, *args: str) -> tuple[int, str]:
    """An ``up``: on failure, why a service stopped when its log says so (compose itself only says "container
    graphico-api exited (2)"), else compose's error line."""

    code, detail = _compose(root, *args)
    return code, (stopped_reasons(root) or detail) if code else ""


def restart(root: Path) -> tuple[int, str]:
    """Recreate every service, so a changed ``.env.local`` applies (``compose restart`` keeps the environment the
    containers were created with)."""

    problem = prepare(root)
    if problem:
        return 1, problem
    return _start(root, *up_args(recreate=True))


def pull(root: Path) -> tuple[int, str]:
    """Pull newer registry images (postgres, issuer), then rebuild the local ones (api, mcp: built from this
    checkout, in no registry) and recreate what changed."""

    code, detail = _compose(root, "pull", "--ignore-buildable", *SERVICES)
    if code:
        return code, detail
    problem = prepare(root)
    if problem:
        return 1, problem
    return _start(root, *up_args(build=True))


def stop(root: Path) -> tuple[int, str]:
    return _compose(root, "down")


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


def stopped_reasons(root: Path) -> str:
    """``api stopped: config.validation.failed: ATLASSIAN_API_TOKEN`` for each stopped service whose log names
    an error; empty when none does."""

    found = []
    for item in service_states(root):
        if item.state in STOPPED_STATES:
            reason = failure_reason(log_tail(root, item.name))
            if reason:
                found.append(f"{item.name} stopped: {reason}")
    return "; ".join(found)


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
