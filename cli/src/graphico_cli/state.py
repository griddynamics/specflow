"""~/.graphico/config.json: launcher state only (repo root, local user). No secrets."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path

from graphico_cli import paths


class SetupMissingError(RuntimeError):
    """The launcher has not been set up yet."""


@dataclass(slots=True)
class LauncherConfig:
    repo_root: str = ""
    user_id: str = ""
    email: str = ""

    def root(self) -> Path:
        found = paths.find_repo_root(self.repo_root or None)
        if found is None:
            raise SetupMissingError("Graphico checkout not found: run `graphico setup` inside it")
        return found


def load() -> LauncherConfig:
    path = paths.config_path()
    if not path.is_file():
        return LauncherConfig()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return LauncherConfig()
    known = {k: str(v) for k, v in data.items() if k in LauncherConfig.__dataclass_fields__}
    return LauncherConfig(**known)


def save(config: LauncherConfig) -> Path:
    path = paths.config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(config), indent=2) + "\n", encoding="utf-8")
    tmp.chmod(0o600)
    tmp.replace(path)
    return path
