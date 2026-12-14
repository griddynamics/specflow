"""`graphico setup`: generated secrets (scripts/env-local.sh), LLM gateway settings, issuer key and user."""

from __future__ import annotations

import getpass
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from graphico_cli import envfile, issuer, out, paths, proc, state

DEFAULT_EMAIL: Final = "dev@example.com"
_EMAIL: Final = re.compile(r"^[A-Za-z0-9._:/@+=-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")
# name -> (flag attribute, GRAPHICO_* env name)
SETTINGS: Final = {
    "LLM_GATEWAY_URL": "GRAPHICO_LLM_GATEWAY_URL",
    "LLM_GATEWAY_API_KEY": "GRAPHICO_LLM_GATEWAY_API_KEY",
    "GRAPH_LLM_MODEL": "GRAPHICO_GRAPH_LLM_MODEL",
    "GRAPH_SMALL_MODEL": "GRAPHICO_GRAPH_SMALL_MODEL",
    "GRAPH_EMBEDDING_MODEL": "GRAPHICO_GRAPH_EMBEDDING_MODEL",
    "GRAPH_EMBEDDING_DIM": "GRAPHICO_GRAPH_EMBEDDING_DIM",
}
REQUIRED: Final = envfile.LLM_KEYS


@dataclass(slots=True)
class SetupResult:
    env_path: Path
    missing: list[str] = field(default_factory=list)
    key_created: bool = False
    email: str = ""
    email_source: str = ""


def git_email() -> str:
    try:
        done = proc.run(["git", "config", "user.email"], capture=True)
    except OSError:
        return ""
    return done.stdout.strip().lower() if done.returncode == 0 else ""


def pick_email_with_source(existing: str, given: str, git: str) -> tuple[str, str]:
    """The sign-in email and where it came from."""

    for candidate, source in ((existing, "kept from .env.local"), (given, "given"), (git, "git config user.email")):
        if candidate and _EMAIL.match(candidate.lower()):
            return candidate.lower(), source
    return DEFAULT_EMAIL, "default (no valid email found)"


def pick_email(existing: str, given: str, git: str) -> str:
    return pick_email_with_source(existing, given, git)[0]


def run_env_script(root: Path, env_path: Path, *, interactive: bool = True) -> int:
    """Not interactive: the script's stdin is closed, so it never asks (the full-screen UI cannot answer)."""

    argv = ["sh", str(root / "scripts" / "env-local.sh"), "write", str(env_path)]
    return proc.run(argv, detached=not interactive).returncode


def _value(name: str, flags: Mapping[str, str | None], environ: Mapping[str, str]) -> str:
    return (flags.get(name) or environ.get(SETTINGS[name]) or "").strip()


def apply_settings(
    env_path: Path,
    flags: Mapping[str, str | None],
    *,
    interactive: bool,
    environ: Mapping[str, str] | None = None,
    ask: Callable[..., str] | None = None,
) -> list[str]:
    """Fill the LLM settings that are not in the env file yet; the names still missing afterwards."""

    source = os.environ if environ is None else environ
    current = envfile.read(env_path)
    updates: dict[str, str] = {}
    for name in SETTINGS:
        if current.get(name, "").strip():
            continue
        value = _value(name, flags, source)
        if not value and interactive and name in REQUIRED:
            value = (ask or _ask)(name, secret="KEY" in name)
        if value:
            updates[name] = value
    if updates:
        envfile.update(env_path, updates)
    after = {**current, **updates}
    return envfile.missing(after, REQUIRED)


def _ask(name: str, *, secret: bool) -> str:
    prompt = f"{name}{' (hidden)' if secret else ''}: "
    return (getpass.getpass(prompt) if secret else input(prompt)).strip()


def run_setup(
    root: Path,
    flags: Mapping[str, str | None],
    *,
    interactive: bool,
    email: str = "",
) -> SetupResult:
    env_path = paths.env_file(root)
    current = envfile.read(env_path)
    chosen, source = pick_email_with_source(current.get("LOCAL_TEST_USER_EMAIL", ""), email, git_email())
    if not current.get("LOCAL_TEST_USER_EMAIL") and not interactive:
        envfile.update(env_path, {"LOCAL_TEST_USER_EMAIL": chosen})
    if run_env_script(root, env_path, interactive=interactive) != 0:
        message = "scripts/env-local.sh failed"
        raise RuntimeError(message)
    missing = apply_settings(env_path, flags, interactive=interactive)
    final_email = envfile.read(env_path).get("LOCAL_TEST_USER_EMAIL", chosen).lower()
    created = issuer.ensure_keys()
    config = state.load()
    config.repo_root = str(root)
    config.email = final_email
    config.user_id = config.user_id or issuer.new_user_id()
    state.save(config)
    out.say(f"issuer key: {'created' if created else 'kept'} in {paths.issuer_dir()}")
    if final_email != chosen:
        source = "chosen in the setup script"
    return SetupResult(env_path, missing, created, final_email, source)
