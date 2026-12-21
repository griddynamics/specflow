"""`graphico doctor`: what can stop the stack from running, each with a one-line fix."""

from __future__ import annotations

import re
import shutil
import socket
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Final

import httpx

from graphico_cli import envfile, gateway, issuer, paths, proc, stack, state
from graphico_cli.stack import API_PORT, MCP_PORT

OK: Final = "ok"
WARN: Final = "warn"
FAIL: Final = "fail"
MIN_COMPOSE: Final = (2, 24)
MIN_MEMORY_GB: Final = 8
MIN_DISK_GB: Final = 15
GIB: Final = 1024**3
REQUIRED_ENV: Final = ("POSTGRES_ADMIN_PASSWORD", "DATABASE_PASSWORD", *envfile.LLM_KEYS)


@dataclass(frozen=True, slots=True)
class Check:
    name: str
    status: str
    detail: str = ""
    fix: str = ""


def _docker(*args: str) -> tuple[int, str]:
    try:
        done = proc.run(["docker", *args], capture=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""
    return done.returncode, done.stdout.strip()


def parse_version(text: str) -> tuple[int, ...]:
    match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", text)
    return tuple(int(part) for part in match.groups() if part) if match else ()


def check_docker() -> list[Check]:
    if shutil.which("docker") is None:
        return [Check("docker", FAIL, "not installed", "install Docker Desktop or Docker Engine")]
    code, _ = _docker("info", "--format", "{{.ServerVersion}}")
    if code != 0:
        return [Check("docker", FAIL, "daemon not running", "start Docker Desktop (or `sudo systemctl start docker`)")]
    checks = [Check("docker", OK, "daemon running")]
    code, version = _docker("compose", "version", "--short")
    parsed = parse_version(version)
    if code != 0 or parsed[:2] < MIN_COMPOSE:
        checks.append(Check("compose", FAIL, version or "missing", "upgrade Docker Compose to 2.24 or newer"))
    else:
        checks.append(Check("compose", OK, version))
    code, memory = _docker("info", "--format", "{{.MemTotal}}")
    if code == 0 and memory.isdigit():
        gib = int(memory) / GIB
        status = OK if gib >= MIN_MEMORY_GB else WARN
        checks.append(Check("docker memory", status, f"{gib:.1f} GiB", f"give Docker at least {MIN_MEMORY_GB} GiB"))
    return checks


def port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex(("127.0.0.1", port)) != 0


def check_ports() -> list[Check]:
    ours = stack.own_ports()
    results = []
    for port in (API_PORT, MCP_PORT):
        if port_free(port):
            results.append(Check(f"port {port}", OK, "free"))
        elif port in ours:
            results.append(Check(f"port {port}", OK, "used by the graphico stack"))
        else:
            results.append(Check(f"port {port}", FAIL, "in use", f"stop what listens on {port} (lsof -i :{port})"))
    return results


def check_keys() -> list[Check]:
    mode = issuer.key_mode_ok()
    if mode is None:
        return [Check("issuer key", FAIL, "missing", "run `graphico setup`")]
    if not mode:
        return [Check("issuer key", WARN, "readable by others", f"chmod 600 {paths.private_key_path()}")]
    return [Check("issuer key", OK, "mode 0600")]


def check_env(root: Path | None) -> list[Check]:
    if root is None:
        return [Check(".env.local", FAIL, "checkout not found", "run `graphico setup` inside the Graphico checkout")]
    values = envfile.read(paths.env_file(root))
    if not values:
        return [Check(".env.local", FAIL, "missing", "run `graphico setup`")]
    absent = envfile.missing(values, REQUIRED_ENV)
    if absent:
        return [Check(".env.local", FAIL, "missing " + ", ".join(absent), "run `graphico setup`")]
    return [Check(".env.local", OK, "required keys set")]


def check_gateway(root: Path | None, client: httpx.Client | None = None) -> list[Check]:
    """One embeddings request as the engine sends it: URL, key and embedding model, then the vector dimension."""

    values = envfile.read(paths.env_file(root)) if root else {}
    url, key = values.get("LLM_GATEWAY_URL", ""), values.get("LLM_GATEWAY_API_KEY", "")
    model = values.get("GRAPH_EMBEDDING_MODEL", "")
    if not url or not key or not model:
        return [Check("LLM gateway", FAIL, "not configured", "run `graphico setup`")]
    result = gateway.probe(url, key, model, client)
    if result.status is None:
        return [Check("LLM gateway", FAIL, result.error, gateway.hint(result, url))]
    if result.status != httpx.codes.OK:
        return [Check("LLM gateway", FAIL, f"HTTP {result.status}", gateway.hint(result, url))]
    if result.dimension is None:
        return [Check("LLM gateway", FAIL, result.error or "no embedding returned", gateway.hint(result, url))]
    configured = gateway.parse_dimension(values.get("GRAPH_EMBEDDING_DIM", "")) or gateway.DEFAULT_DIM
    if result.dimension != configured:
        return [
            Check(
                "LLM gateway",
                FAIL,
                f"{model} returns {result.dimension} dimensions, GRAPH_EMBEDDING_DIM is {configured}",
                f"set GRAPH_EMBEDDING_DIM={result.dimension} in .env.local (Settings), then `graphico up`",
            )
        ]
    return [Check("LLM gateway", OK, f"reachable ({result.dimension}-dimension embeddings)")]


def check_tools() -> list[Check]:
    return [
        Check(
            tool,
            OK if shutil.which(tool) else WARN,
            "found" if shutil.which(tool) else "not on PATH",
            "" if shutil.which(tool) else f"install {tool} to use `graphico connect {tool}`",
        )
        for tool in ("claude", "codex")
    ]


def check_disk(root: Path | None) -> list[Check]:
    free = shutil.disk_usage(root or Path.home()).free / GIB
    status = OK if free >= MIN_DISK_GB else WARN
    return [Check("disk", status, f"{free:.0f} GiB free", f"free at least {MIN_DISK_GB} GiB for images and data")]


def check_email_domain(root: Path | None) -> list[Check]:
    if root is None:
        return []
    values = envfile.read(paths.env_file(root))
    email = state.load().email
    domains = {d.strip().lower() for d in values.get("AUTH_ALLOWED_EMAIL_DOMAINS", "example.com").split(",")}
    if email and email.split("@")[-1] not in domains:
        return [
            Check("sign-in email", FAIL, "domain not allowed", "add it to AUTH_ALLOWED_EMAIL_DOMAINS in .env.local")
        ]
    return [Check("sign-in email", OK, email or "not set yet")]


def run_environment_checks() -> list[Check]:
    """What the machine must offer before any setup: Docker, ports, disk, agent CLIs."""

    root = paths.find_repo_root(state.load().repo_root or None)
    return [*check_docker(), *check_ports(), *check_disk(root), *check_tools()]


def run_checks() -> list[Check]:
    config = state.load()
    root = paths.find_repo_root(config.repo_root or None)
    return [
        *check_docker(),
        *check_ports(),
        *check_env(root),
        *check_keys(),
        *check_email_domain(root),
        *check_gateway(root),
        *check_disk(root),
        *check_tools(),
    ]


def to_json(checks: list[Check]) -> list[dict[str, str]]:
    return [asdict(check) for check in checks]
