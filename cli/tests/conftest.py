from __future__ import annotations

from pathlib import Path

import pytest

from graphico_cli import paths, state


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An isolated launcher home, never the real ~/.graphico."""

    folder = tmp_path / "ghome"
    monkeypatch.setenv(paths.HOME_ENV, str(folder))
    return folder


@pytest.fixture
def configured(home: Path) -> state.LauncherConfig:
    config = state.LauncherConfig(repo_root="", user_id="11111111-2222-3333-4444-555555555555", email="me@example.com")
    state.save(config)
    return config
