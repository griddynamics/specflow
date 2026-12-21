"""The seam between the screens and the launcher: every method is a thin call into the phase 1 modules.

Screens only talk to a ``Services`` object (never to docker, HTTP or files directly), so tests hand the app a fake
one. Every method blocks: screens call them from workers.
"""

from __future__ import annotations

import os
import shlex
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from graphico_cli import (
    connect,
    doctor,
    envfile,
    integrations,
    manifest,
    paths,
    pipeline,
    proc,
    project,
    setup,
    skills,
    sources,
    stack,
    state,
    status,
)
from graphico_cli.api import Api, ApiError
from graphico_cli.integrations import Tool

# What a worker may raise from a call into the stack; anything else is a bug and should surface.
RECOVERABLE = (ApiError, httpx.HTTPError, OSError, RuntimeError, ValueError)
KEY_FIELDS = envfile.LLM_KEYS


class Services:
    def __init__(self, folder: Path | None = None) -> None:
        self.folder = (folder or Path.cwd()).resolve()
        self._api: Api | None = None

    # Paths and state
    def api(self) -> Api:
        if self._api is None:
            self._api = Api()
        return self._api

    def root(self) -> Path:
        return state.load().root()

    def env_path(self) -> Path:
        return paths.env_file(self.root())

    def read_env(self) -> dict[str, str]:
        try:
            return envfile.read(self.env_path())
        except state.SetupMissingError:
            return {}

    def write_env(self, updates: dict[str, str]) -> int | None:
        """Set ``updates``; an empty value removes the key. A changed embedding model without a dimension given
        gets its own GRAPH_EMBEDDING_DIM: the value written, else None."""

        path = self.env_path()
        values = {key: value for key, value in updates.items() if value}
        if values:
            envfile.update(path, values)
        removed = [key for key, value in updates.items() if not value]
        if removed:
            envfile.remove(path, removed)
        if "GRAPH_EMBEDDING_MODEL" in values and "GRAPH_EMBEDDING_DIM" not in updates:
            return setup.fill_dimension(path, refresh=True)
        return None

    def first_run(self) -> bool:
        """No required env keys yet, or no issuer key."""

        values = self.read_env()
        return bool(envfile.missing(values, doctor.REQUIRED_ENV)) or not paths.private_key_path().is_file()

    def binding(self) -> project.Binding | None:
        return project.read(self.folder)

    # Status
    def status(self) -> dict[str, Any]:
        return status.collect(self.folder, api=self.api())

    # Doctor and setup
    def environment_checks(self) -> list[doctor.Check]:
        return doctor.run_environment_checks()

    def all_checks(self) -> list[doctor.Check]:
        return doctor.run_checks()

    def gateway_check(self) -> doctor.Check:
        return doctor.check_gateway(self.root())[0]

    def save_keys(self, values: dict[str, str]) -> list[str]:
        """Write the given (non-blank) keys, generate the secrets and the issuer key; names still missing."""

        root = self.root()
        if values:
            envfile.update(paths.env_file(root), values)
        # A new embedding model needs its own dimension unless one was typed (BUG-01: a wrong one locks the store).
        refresh = "GRAPH_EMBEDDING_MODEL" in values and "GRAPH_EMBEDDING_DIM" not in values
        return setup.run_setup(root, {}, interactive=False, refresh_dimension=refresh).missing

    # Stack
    def start_stack(self, on_line: Callable[[str], None]) -> int:
        return stack.up_stream(self.root(), on_line)

    def service_states(self) -> list[stack.ServiceState]:
        return stack.service_states(self.root())

    def log_tail(self, service: str | None) -> list[str]:
        return stack.log_tail(self.root(), service)

    def api_log(self) -> list[str]:
        """A long tail of the api log: the Graph screen's activity is cut out of it."""

        return stack.log_tail(self.root(), "api", stack.API_LOG_LINES)

    def restart_stack(self) -> tuple[int, str]:
        return stack.restart(self.root())

    def stop_stack(self) -> tuple[int, str]:
        return stack.stop(self.root())

    def update_images(self) -> tuple[int, str]:
        return stack.pull(self.root())

    # Agent
    def clients(self) -> dict[str, bool]:
        return connect.clients()

    def connect_agent(self, target: str) -> tuple[bool, str]:
        return connect.connect_claude() if target == "claude" else connect.write_codex()

    def snippet(self) -> str:
        return connect.snippets()

    def agent_commands(self) -> dict[str, str]:
        """What to run or paste per agent row: the Claude Code command, the Codex table, both for anything else."""

        return {
            "claude": connect.claude_command(),
            "codex": connect.codex_table().rstrip("\n"),
            "other": connect.snippets(),
        }

    def connected_clients(self) -> frozenset[str]:
        return connect.connected_clients(self.folder)

    def agent_connected(self) -> bool:
        return connect.connected(self.folder)

    # Project
    def projects(self) -> list[dict[str, Any]]:
        return self.api().list_projects()

    def bind_project(self, project_id: str | None, name: str) -> str:
        """Create the project (when ``project_id`` is None) or select it; bind the folder, install the skills."""

        api = self.api()
        chosen = api.create_project(project.clean_name(name)) if project_id is None else api.get_project(project_id)
        project.write(self.folder, str(chosen["id"]), str(chosen["name"]))
        skills.install(self.folder)
        return str(chosen["name"])

    # Sources
    def project_files(self) -> list[sources.ProjectFile]:
        binding = self.binding()
        return sources.project_files(self.api(), binding.project_id) if binding else []

    def uploaded(self) -> dict[Path, manifest.Entry]:
        """This folder's upload records that still match their file (see ``manifest``)."""

        binding = self.binding()
        return manifest.current(self.folder, binding.project_id) if binding else {}

    def add_files(self, files: list[Path], on_file: Callable[[Path, str], None]) -> sources.AddResult:
        binding = self.binding()
        if binding is None:
            message = "no project in this folder"
            raise RuntimeError(message)
        return sources.upload(self.api(), binding.project_id, files, on_file=on_file, folder=self.folder)

    def remove_source(self, source_id: str) -> None:
        binding = self.binding()
        if binding:
            self.api().remove_source(binding.project_id, source_id)
            manifest.forget_source(self.folder, binding.project_id, source_id)

    # Pipeline
    def start_build(self) -> None:
        binding = self.binding()
        if binding:
            pipeline.build(self.api(), binding.project_id, lambda _line: None, wait=False)

    def start_plan(self) -> None:
        binding = self.binding()
        if binding:
            pipeline.plan(self.api(), binding.project_id, lambda _line: None, wait=False)

    # Integrations
    def integrations(self) -> dict[str, str]:
        return integrations.detect_installed()

    def skills_installed(self) -> bool:
        return skills.installed(self.folder)

    def install_skills(self) -> int:
        return len(skills.install(self.folder))

    def run_add_line(self, tool: Tool) -> tuple[bool, str]:
        done = proc.run(shlex.split(tool.add_line or ""), capture=True, timeout=60, detached=True)
        return done.returncode == 0, (done.stderr or done.stdout).strip()[:200]

    def edit_file(self, path: Path) -> int:
        """Open ``path`` in ``$EDITOR`` (the caller has suspended the screen)."""

        editor = shlex.split(os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi")
        return proc.run([*editor, str(path)]).returncode
