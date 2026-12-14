"""The folder binding (`.specflow/config.json`, the schema the MCP `select_project` prompt uses)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from graphico_cli.issuer import MCP_URL

CONFIG_DIR: Final = ".specflow"
CONFIG_NAME: Final = "config.json"
UUID_RE: Final = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
NAME_MAX: Final = 200


@dataclass(frozen=True, slots=True)
class Binding:
    project_id: str
    project_name: str
    server: str


def config_file(folder: Path) -> Path:
    return folder / CONFIG_DIR / CONFIG_NAME


def read(folder: Path) -> Binding | None:
    try:
        data = json.loads(config_file(folder).read_text(encoding="utf-8"))
        return Binding(str(data["project_id"]), str(data["project_name"]), str(data["server"]))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def clean_name(name: str) -> str:
    cleaned = " ".join(name.split())
    if not cleaned or len(cleaned) > NAME_MAX:
        message = f"the project name must have 1 to {NAME_MAX} characters"
        raise ValueError(message)
    return cleaned


def write(folder: Path, project_id: str, project_name: str) -> Path:
    if not UUID_RE.match(project_id):
        message = "the project id must be a UUID"
        raise ValueError(message)
    path = config_file(folder)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {"version": 1, "server": MCP_URL, "project_id": project_id, "project_name": clean_name(project_name)}
    path.write_text(json.dumps(body, indent=2) + "\n", encoding="utf-8")
    return path
