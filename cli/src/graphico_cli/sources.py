"""`graphico add`: collect supported files and send them as one upload batch."""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from graphico_cli.api import Api
from graphico_cli.formats import LEGACY, format_of

MAX_FILES: Final = 10_000
SKIP_DIRS: Final = frozenset({".git", "node_modules", ".venv", "__pycache__", ".specflow", ".claude", ".agents"})


@dataclass(frozen=True, slots=True)
class Skipped:
    path: Path
    reason: str


@dataclass(slots=True)
class Collected:
    files: list[Path] = field(default_factory=list)
    skipped: list[Skipped] = field(default_factory=list)
    unsupported: dict[str, int] = field(default_factory=dict)  # extension -> files left out of folders


@dataclass(slots=True)
class AddResult:
    added: int = 0
    already: int = 0
    failed: list[Skipped] = field(default_factory=list)
    skipped: list[Skipped] = field(default_factory=list)
    source_id: str = ""


def _walk(target: Path) -> Iterable[Path]:
    if target.is_file():
        yield target
        return
    for item in sorted(target.rglob("*")):
        if item.is_file() and not (set(item.relative_to(target).parts[:-1]) & SKIP_DIRS):
            yield item


def collect(targets: Iterable[Path]) -> Collected:
    """Supported files under the targets; everything else is listed with a reason."""

    result = Collected()
    seen: set[Path] = set()
    for target in targets:
        if not target.exists():
            result.skipped.append(Skipped(target, "not found"))
            continue
        for path in _walk(target):
            resolved = path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            spec = format_of(path)
            if spec is None:
                reason = (
                    "legacy format, save as docx/pptx/xlsx" if path.suffix.lower() in LEGACY else "unsupported type"
                )
                if target.is_file() or path.suffix.lower() in LEGACY:
                    result.skipped.append(Skipped(path, reason))
                else:
                    kind = path.suffix.lower().lstrip(".") or "no extension"
                    result.unsupported[kind] = result.unsupported.get(kind, 0) + 1
            elif path.stat().st_size > spec.max_bytes:
                result.skipped.append(Skipped(path, f"larger than {spec.max_bytes // (1024 * 1024)} MB"))
            elif path.stat().st_size == 0:
                result.skipped.append(Skipped(path, "empty"))
            else:
                result.files.append(path)
    return result


def upload(
    api: Api,
    project_id: str,
    files: list[Path],
    *,
    name: str | None = None,
    on_file: Callable[[Path, str], None] | None = None,
) -> AddResult:
    """Start a batch, stream each file, end the batch."""

    result = AddResult()
    if not files:
        return result
    batch = api.start_upload(project_id, len(files), name)
    result.source_id = str(batch["source"]["id"])
    for path in files:
        spec = format_of(path)
        media_type = spec.media_type if spec else "application/octet-stream"
        try:
            answer = api.upload_file(project_id, result.source_id, path, media_type)
        except RuntimeError as error:
            result.failed.append(Skipped(path, str(error)))
            outcome = "failed"
        else:
            outcome = str(answer.get("outcome", ""))
            if outcome == "added":
                result.added += 1
            else:
                result.already += 1
        if on_file:
            on_file(path, outcome)
    api.end_upload(project_id, result.source_id)
    if result.already and not result.added and not result.failed:
        # Only copies of files already there: a second batch would just list them again.
        with contextlib.suppress(RuntimeError):
            api.remove_source(project_id, result.source_id)
            result.source_id = ""
    return result


FILE_WORDS: Final = {
    "done": "PARSED",
    "waiting": "QUEUED",
    "processing": "PARSING",
    "failed": "FAILED",
    "not_read": "SKIPPED",
    "skipped": "SKIPPED",
    "already_in_project": "DUPLICATE",
}


@dataclass(frozen=True, slots=True)
class ProjectFile:
    name: str
    word: str
    source_id: str
    source_name: str


def project_files(api: Api, project_id: str) -> list[ProjectFile]:
    """The files already in the project, one state word each."""

    found: list[ProjectFile] = []
    for source in api.sources_status(project_id).get("sources", []):
        source_id, source_name = str(source["id"]), str(source.get("name", ""))
        found.extend(
            ProjectFile(str(f["name"]), FILE_WORDS.get(str(f["state"]), "UNKNOWN"), source_id, source_name)
            for f in api.source_files(project_id, source_id)
            if f["state"] != "already_in_project"
        )
    return found


def is_supported(path: Path) -> bool:
    spec = format_of(path)
    return spec is not None and path.is_file() and 0 < path.stat().st_size <= spec.max_bytes
