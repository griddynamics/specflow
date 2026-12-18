"""What this folder uploaded (``.specflow/uploads.json``): each file's upload batch and outcome, by relative path.

The API's file records carry only the uploaded file name (no path, size or hash). Without this record, two files
with the same name in different folders share one state, so the second one is never uploaded, and a file whose
content was already in the project stays "to add" forever. A record counts only while the file keeps the size and
modification time it had when it was uploaded; a changed file is addable again.
"""

from __future__ import annotations

import contextlib
import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Final

from graphico_cli.project import CONFIG_DIR

FILE_NAME: Final = "uploads.json"
VERSION: Final = 1
ADDED: Final = "added"
DUPLICATE: Final = "already_in_project"


@dataclass(frozen=True, slots=True)
class Entry:
    source_id: str
    name: str  # the file name the API knows the file by
    size: int
    mtime_ns: int
    outcome: str  # ADDED or DUPLICATE (its content was already in the project)


def manifest_file(folder: Path) -> Path:
    return folder / CONFIG_DIR / FILE_NAME


def _read(folder: Path) -> dict[str, Any]:
    try:
        data = json.loads(manifest_file(folder).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) and data.get("version") == VERSION else {}


def _write(folder: Path, body: dict[str, Any]) -> None:
    target = manifest_file(folder)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f"{target.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(body, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(target)


def load(folder: Path, project_id: str) -> dict[Path, Entry]:
    """Every record of ``project_id`` (a folder bound to another project before keeps none)."""

    data = _read(folder)
    if data.get("project_id") != project_id or not isinstance(data.get("files"), dict):
        return {}
    found: dict[Path, Entry] = {}
    for rel, raw in data["files"].items():
        with contextlib.suppress(TypeError, KeyError, ValueError):
            found[Path(rel)] = Entry(
                str(raw["source_id"]), str(raw["name"]), int(raw["size"]), int(raw["mtime_ns"]), str(raw["outcome"])
            )
    return found


def current(folder: Path, project_id: str) -> dict[Path, Entry]:
    """The records whose file is still there, unchanged since it was uploaded."""

    found: dict[Path, Entry] = {}
    for rel, entry in load(folder, project_id).items():
        try:
            info = (folder / rel).stat()
        except OSError:
            continue
        if (info.st_size, info.st_mtime_ns) == (entry.size, entry.mtime_ns):
            found[rel] = entry
    return found


def relative(folder: Path, path: Path) -> Path | None:
    try:
        return path.resolve().relative_to(folder.resolve())
    except ValueError:
        return None


def record(folder: Path, project_id: str, outcomes: dict[Path, tuple[str, str]]) -> None:
    """Add ``{file: (source_id, outcome)}`` (files outside ``folder`` are not recorded); atomic, other records kept.

    A DUPLICATE answer for a file that already has a record and is unchanged since keeps that record: the file was
    sent again (``graphico add`` on the same folder) and matched its own earlier upload, so it is still "added".
    """

    data = _read(folder)
    files: dict[str, Any] = data.get("files", {}) if data.get("project_id") == project_id else {}
    for path, (source_id, outcome) in outcomes.items():
        rel = relative(folder, path)
        if rel is None:
            continue
        try:
            info = path.stat()
        except OSError:
            continue
        old = files.get(rel.as_posix())
        if (
            outcome == DUPLICATE
            and isinstance(old, dict)
            and (old.get("size"), old.get("mtime_ns")) == (info.st_size, info.st_mtime_ns)
        ):
            continue
        files[rel.as_posix()] = asdict(Entry(source_id, path.name, info.st_size, info.st_mtime_ns, outcome))
    _write(folder, {"version": VERSION, "project_id": project_id, "files": files})


def forget_source(folder: Path, project_id: str, source_id: str) -> None:
    """Drop the records of a removed upload batch (its files are addable again)."""

    data = _read(folder)
    if data.get("project_id") != project_id or not isinstance(data.get("files"), dict):
        return
    kept = {k: v for k, v in data["files"].items() if not (isinstance(v, dict) and v.get("source_id") == source_id)}
    _write(folder, {**data, "files": kept})
