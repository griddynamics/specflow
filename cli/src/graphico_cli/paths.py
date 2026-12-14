"""Where things live: the launcher home (~/.graphico), the repo checkout, the env file."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Final

HOME_ENV: Final = "GRAPHICO_HOME"
SENTINELS: Final = ("docker-compose.yml", "scripts/env-local.sh", "backend")
COMPOSE_FILE: Final = "docker-compose.yml"
OVERRIDE_FILE: Final = "config/compose.local-issuer.yaml"
ENV_FILENAME: Final = ".env.local"


def home() -> Path:
    """The launcher home: ``$GRAPHICO_HOME`` or ``~/.graphico``."""

    override = os.environ.get(HOME_ENV, "").strip()
    return Path(override).expanduser() if override else Path.home() / ".graphico"


def config_path() -> Path:
    return home() / "config.json"


def issuer_dir() -> Path:
    return home() / "issuer"


def private_key_path() -> Path:
    return issuer_dir() / "private.pem"


def public_dir() -> Path:
    return issuer_dir() / "public"


def _sentinel_root(start: Path) -> Path | None:
    start = start.resolve()
    for candidate in (start, *start.parents):
        if all((candidate / name).exists() for name in SENTINELS):
            return candidate
    return None


def installed_repo_root() -> Path | None:
    """The checkout of an editable install (this file lives inside it)."""

    return _sentinel_root(Path(__file__).resolve().parent)


def find_repo_root(saved: str | None = None, start: Path | None = None) -> Path | None:
    """The checkout: the current folder's, else the saved one, else this install's own."""

    found = _sentinel_root(start or Path.cwd())
    if found:
        return found
    if saved and _sentinel_root(Path(saved)) == Path(saved).resolve():
        return Path(saved).resolve()
    return installed_repo_root()


def env_file(root: Path) -> Path:
    return root / ENV_FILENAME
