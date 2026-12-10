"""Tier 1: the temporary directories a killed process left (``file_parsers.leftovers``) are removed at start.

The temporary directory is ``tmp_path`` (``tempfile.tempdir``): nothing outside it is touched.
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

import pytest

from file_parsers import leftovers
from file_parsers.leftovers import remove_leftovers

PREFIX = "gh-clone-"


@pytest.fixture
def temp_root(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "tmp"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    return root


def leftover(root: Path, name: str) -> Path:
    directory = root / name
    (directory / "repo" / ".git").mkdir(parents=True)
    (directory / "repo" / "file.bin").write_bytes(b"x" * 10)
    return directory


async def test_leftovers_with_the_prefix_are_removed_and_nothing_else(temp_root: Path, caplog):
    caplog.set_level("INFO", logger="file_parsers.leftovers")
    gone = [leftover(temp_root, f"{PREFIX}{n}") for n in range(3)]
    other = leftover(temp_root, "specflow-parse-1")  # another prefix
    similar = leftover(temp_root, "my-gh-clone-1")  # the prefix inside the name, not at its start
    look_alike = temp_root / f"{PREFIX}file"
    look_alike.write_bytes(b"a file, not a clone")

    assert await remove_leftovers(PREFIX) == 3

    assert not any(path.exists() for path in gone)
    assert other.exists() and similar.exists() and look_alike.exists()
    [removed] = [r for r in caplog.records if r.getMessage() == "temp.leftovers.removed"]
    assert (removed.prefix, removed.count) == (PREFIX, 3)


async def test_a_symlink_out_of_the_temp_directory_is_not_followed(temp_root: Path, tmp_path: Path):
    outside = leftover(tmp_path, "outside")
    (temp_root / f"{PREFIX}link").symlink_to(outside, target_is_directory=True)

    assert await remove_leftovers(PREFIX) == 0

    assert (outside / "repo" / "file.bin").exists()
    assert (temp_root / f"{PREFIX}link").is_symlink()


async def test_a_removal_error_is_logged_with_a_count_and_never_raised(temp_root: Path, monkeypatch, caplog):
    caplog.set_level("INFO", logger="file_parsers.leftovers")
    leftover(temp_root, f"{PREFIX}stuck")
    freed = leftover(temp_root, f"{PREFIX}free")
    real = shutil.rmtree

    def rmtree(path, *args, **kwargs):
        if str(path).endswith("stuck"):
            raise PermissionError("secret-looking-detail-9120")
        real(path, *args, **kwargs)

    monkeypatch.setattr(leftovers.shutil, "rmtree", rmtree)

    assert await remove_leftovers(PREFIX) == 1

    assert not freed.exists()
    [failed] = [r for r in caplog.records if r.getMessage() == "temp.leftovers.failed"]
    assert (failed.prefix, failed.count, failed.error_type) == (PREFIX, 1, "PermissionError")
    assert "secret-looking-detail-9120" not in caplog.text


async def test_an_unreadable_temp_directory_does_not_stop_the_start(tmp_path: Path, monkeypatch, caplog):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "missing"))
    caplog.set_level("INFO", logger="file_parsers.leftovers")

    assert await remove_leftovers(PREFIX) == 0

    [failed] = [r for r in caplog.records if r.getMessage() == "temp.leftovers.failed"]
    assert failed.error_type == "FileNotFoundError"
