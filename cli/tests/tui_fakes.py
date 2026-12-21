"""A fake ``Services`` for the pilot tests: canned data, calls recorded, nothing touches docker, HTTP or the disk."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from graphico_cli import doctor, integrations, manifest, sources, stack
from graphico_cli.tui.services import Services

PID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
CANARY = "sk-canary-123456"


DEFAULT_ENV = {
    "LLM_GATEWAY_URL": "https://gateway.example",
    "LLM_GATEWAY_API_KEY": CANARY,
    "GRAPH_LLM_MODEL": "m",
    "GRAPH_SMALL_MODEL": "s",
    "GRAPH_EMBEDDING_MODEL": "e",
}


def report(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "setup": True,
        "stack": {"api": True, "mcp": True},
        "project": {"id": PID, "name": "acme-checkout"},
        "sources": {"files": 12, "processed": 12},
        "graph": {"status": "succeeded", "changes": {"added": 40}},
        "gaps_open": 14,
        "plan": {"status": "idle", "has_plan": False},
        "next": "",
    }
    base.update(over)
    return base


def running_states() -> list[stack.ServiceState]:
    return [
        stack.ServiceState(name, "running", "healthy", f"graphico/{name}:1", "8100", "3 minutes")
        for name in stack.SERVICES
    ]


class FakeServices(Services):
    def __init__(self, folder: Path, **over: Any) -> None:
        super().__init__(folder)
        self.report_data: dict[str, Any] = over.get("report") or report()
        self.first = bool(over.get("first", False))
        self.checks = over.get("checks") or [doctor.Check("docker", doctor.OK, "daemon running")]
        self.env: dict[str, str] = dict(over.get("env", DEFAULT_ENV))
        self.words: dict[str, str] = over.get("words") or {t.key: integrations.NO_MCP for t in integrations.TOOLS}
        self.bound = over.get("bound", True)
        self.agent = bool(over.get("agent", True))
        self.calls: list[tuple[str, Any]] = []
        self.status_calls = 0
        self.api_lines: list[str] = list(over.get("api_lines", []))
        self.files = over.get("files") or [sources.ProjectFile("spec-v3.pdf", "PARSED", "s1", "upload")]
        self.upload_records: dict[Path, manifest.Entry] = over.get("uploaded") or {}

    def first_run(self) -> bool:
        return self.first

    def status(self) -> dict[str, Any]:
        self.status_calls += 1
        return self.report_data

    def binding(self) -> Any:
        return object() if self.bound else None

    def read_env(self) -> dict[str, str]:
        return dict(self.env)

    def write_env(self, updates: dict[str, str]) -> int | None:
        self.calls.append(("write_env", dict(updates)))
        self.env.update(updates)
        return None

    def env_path(self) -> Path:
        return self.folder / ".env.local"

    def environment_checks(self) -> list[doctor.Check]:
        return list(self.checks)

    def all_checks(self) -> list[doctor.Check]:
        return list(self.checks)

    def save_keys(self, values: dict[str, str]) -> list[str]:
        self.calls.append(("save_keys", dict(values)))
        self.env.update(values)
        return []

    def gateway_check(self) -> doctor.Check:
        return doctor.Check("LLM gateway", doctor.OK, "reachable")

    def start_stack(self, on_line: Callable[[str], None]) -> int:
        on_line("api  Pulling fs layer 7f3a")
        self.calls.append(("start_stack", None))
        return 0

    def service_states(self) -> list[stack.ServiceState]:
        return running_states()

    def log_tail(self, service: str | None) -> list[str]:
        return [f"{service or 'all'}  line {n}" for n in range(3)]

    def api_log(self) -> list[str]:
        return list(self.api_lines)

    def clients(self) -> dict[str, bool]:
        return {"claude": True, "codex": False}

    def connect_agent(self, target: str) -> tuple[bool, str]:
        self.calls.append(("connect", target))
        return True, f"{target} connected"

    def snippet(self) -> str:
        return "claude mcp add-json graphico '{}'"

    def agent_commands(self) -> dict[str, str]:
        return {
            "claude": "claude mcp add-json graphico '{}'",
            "codex": "[mcp_servers.graphico]",
            "other": self.snippet(),
        }

    def connected_clients(self) -> frozenset[str]:
        return frozenset({"claude"}) if self.agent else frozenset()

    def agent_connected(self) -> bool:
        return self.agent

    def projects(self) -> list[dict[str, Any]]:
        return [{"id": PID, "name": "payments-v2"}]

    def bind_project(self, project_id: str | None, name: str) -> str:
        self.calls.append(("bind", (project_id, name)))
        return name

    def project_files(self) -> list[sources.ProjectFile]:
        return list(self.files)

    def uploaded(self) -> dict[Path, manifest.Entry]:
        return dict(self.upload_records)

    def add_files(self, files: list[Path], on_file: Callable[[Path, str], None]) -> sources.AddResult:
        self.calls.append(("add", list(files)))
        for path in files:
            on_file(path, "added")
        return sources.AddResult(added=len(files))

    def remove_source(self, source_id: str) -> None:
        self.calls.append(("remove_source", source_id))

    def start_build(self) -> None:
        self.calls.append(("build", None))

    def start_plan(self) -> None:
        self.calls.append(("plan", None))

    def integrations(self) -> dict[str, str]:
        return dict(self.words)

    def skills_installed(self) -> bool:
        return True

    def install_skills(self) -> int:
        self.calls.append(("skills", None))
        return 3

    def run_add_line(self, tool: integrations.Tool) -> tuple[bool, str]:
        self.calls.append(("run_add_line", tool.key))
        return True, "added"

    def restart_stack(self) -> tuple[int, str]:
        self.calls.append(("restart", None))
        return 0, ""

    def stop_stack(self) -> tuple[int, str]:
        self.calls.append(("stop", None))
        return 0, ""

    def update_images(self) -> tuple[int, str]:
        self.calls.append(("update", None))
        return 0, ""
