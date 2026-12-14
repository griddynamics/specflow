"""`graphico add`: collect supported files and send them as one upload batch."""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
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


def walk(target: Path) -> Iterable[Path]:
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
        for path in walk(target):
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
    reason: str = ""  # why parsing failed or the file was skipped, as the API words it


def project_files(api: Api, project_id: str) -> list[ProjectFile]:
    """The files already in the project, one state word each."""

    found: list[ProjectFile] = []
    for source in api.sources_status(project_id).get("sources", []):
        source_id, source_name = str(source["id"]), str(source.get("name", ""))
        found.extend(
            ProjectFile(
                str(f["name"]),
                FILE_WORDS.get(str(f["state"]), "UNKNOWN"),
                source_id,
                source_name,
                str(f.get("reason") or ""),
            )
            for f in api.source_files(project_id, source_id)
            if f["state"] != "already_in_project"
        )
    return found


def is_supported(path: Path) -> bool:
    spec = format_of(path)
    return spec is not None and path.is_file() and 0 < path.stat().st_size <= spec.max_bytes


def unavailable_reason(path: Path) -> str | None:
    """Why a local file can never be added (None: it can)."""

    spec = format_of(path)
    if spec is None:
        return "legacy format" if path.suffix.lower() in LEGACY else "unsupported"
    size = path.stat().st_size
    if size > spec.max_bytes:
        return "too big"
    return "empty" if size == 0 else None


def scan(folder: Path) -> dict[Path, str | None]:
    """Every file under ``folder`` by relative path (same walk and skipped folders as ``collect``).

    The value is ``unavailable_reason``: None for a file that can be added. Dotfiles (``.DS_Store``, ``.env``)
    are left out: never sources, only noise in the tree.
    """

    found: dict[Path, str | None] = {}
    for path in walk(folder):
        if path.name.startswith("."):
            continue
        try:
            found[path.relative_to(folder)] = unavailable_reason(path)
        except OSError:
            continue
        if len(found) >= MAX_FILES:
            break
    return found


class State(StrEnum):
    ADDABLE = "addable"
    PARSED = "parsed"
    WORKING = "working"  # queued or parsing
    FAILED = "failed"
    UNAVAILABLE = "unavailable"  # unsupported, too big, empty: never selectable


@dataclass(frozen=True, slots=True)
class FileState:
    state: State
    reason: str = ""  # unavailable reason, or the parse error of a failed file
    source_id: str = ""
    source_name: str = ""


_WORD_STATE: Final = {
    "PARSED": State.PARSED,
    "QUEUED": State.WORKING,
    "PARSING": State.WORKING,
    "FAILED": State.FAILED,
    "SKIPPED": State.FAILED,
}
_RANK: Final = {State.PARSED: 0, State.WORKING: 1, State.FAILED: 2}


def merge(local: Mapping[Path, str | None], project: Iterable[ProjectFile]) -> dict[Path, FileState]:
    """The state of each local file: what the project says about it, else addable or unavailable.

    The API's file records carry no content hash, size or path, only the uploaded file name, so a local file is
    matched by its file name. Two local files with the same name in different folders therefore share one state
    (both look parsed once either was added); the cost is one false green, never a lost file.
    A name present in several sources keeps the best state (parsed, then working, then failed).
    """

    best: dict[str, tuple[State, ProjectFile]] = {}
    for item in project:
        state = _WORD_STATE.get(item.word)
        if state is None:
            continue
        known = best.get(item.name)
        if known is None or _RANK[state] < _RANK[known[0]]:
            best[item.name] = (state, item)
    merged: dict[Path, FileState] = {}
    for path, reason in local.items():
        hit = best.get(path.name)
        if hit is not None:
            state, item = hit
            merged[path] = FileState(state, item.reason, item.source_id, item.source_name)
        elif reason is not None:
            merged[path] = FileState(State.UNAVAILABLE, reason)
        else:
            merged[path] = FileState(State.ADDABLE)
    return merged


def addable_under(states: Mapping[Path, FileState], folder: Path) -> list[Path]:
    """The addable files inside ``folder`` at any depth (``Path('.')`` is everything)."""

    return sorted(
        p for p, s in states.items() if s.state is State.ADDABLE and (folder == Path() or folder in p.parents)
    )
