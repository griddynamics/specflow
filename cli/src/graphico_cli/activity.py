"""What the api did for one project, read from its JSON log: parsing, builds, and why a build failed.

Pure functions over log lines (``docker compose logs`` output), shared by the Graph screen and ``graphico build
--wait``. The api logs one JSON object per line (``asctime``, ``levelname``, ``event``, ``request_id`` and the
event's own fields); the lines of one project are those carrying its ``project_id`` plus the lines that share a
``request_id`` with them (the retries of a model call carry no project id).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final

BUILD_FAILED: Final = "api.graph_build.failed"
# Fields every line carries; they never belong in a short description.
BOOKKEEPING: Final = frozenset(
    {"asctime", "levelname", "severity", "name", "funcName", "message", "event", "request_id", "user_id", "project_id"}
)
# Process-wide lines (the parser shares one request id across all projects; startup lines share another).
NOISE: Final = ("parser.", "auth.", "db.", "tracing.", "api.startup", "graph.schema.", "graph.ontology.", "drive.")
PREFIXES: Final = frozenset({"api", "graph", "document", "parser"})
SECONDS_SHOWN_WHOLE: Final = 10
SHORT: Final = 40
WARN_LEVELS: Final = frozenset({"WARNING", "ERROR", "CRITICAL"})


@dataclass(frozen=True, slots=True)
class Event:
    at: datetime  # timezone-aware
    level: str
    event: str
    request_id: str
    project_id: str
    fields: dict[str, Any] = field(default_factory=dict)

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.at.isoformat(), self.event, self.request_id)


def _load(line: str) -> dict[str, Any] | None:
    """The JSON object of one log line (compose may prefix it with ``api-1  | ``), or None."""

    start = line.find("{")
    if start < 0:
        return None
    try:
        data = json.loads(line[start:])
    except ValueError:
        return None
    return data if isinstance(data, dict) and (data.get("event") or data.get("message")) else None


def _time(text: str) -> datetime:
    try:
        return datetime.fromisoformat(text).astimezone(UTC)
    except ValueError:
        return datetime.fromtimestamp(0, UTC)


def parse_lines(raw: Iterable[str], project_id: str) -> list[Event]:
    """The events of ``project_id``, oldest first: its own lines plus every line sharing a request id with one."""

    rows = [row for line in raw if (row := _load(line)) is not None]
    mine = [row for row in rows if row.get("project_id") == project_id]
    own = {str(row.get("request_id") or "") for row in mine} - {""}
    documents = {str(row["document_id"]) for row in mine if row.get("document_id")}
    events: list[Event] = []
    for row in rows:
        row_project = str(row.get("project_id") or "")
        name = str(row.get("event") or row.get("message"))
        if row_project != project_id and (row_project or str(row.get("request_id") or "") not in own):
            continue  # another project's line, or no link to this one
        if not row_project and row.get("document_id") and str(row["document_id"]) not in documents:
            continue  # a shared request id (the parser's) but another project's document
        if name.startswith(NOISE):
            continue
        events.append(
            Event(
                at=_time(str(row.get("asctime", ""))),
                level=str(row.get("levelname", "INFO")).upper(),
                event=name,
                request_id=str(row.get("request_id") or ""),
                project_id=row_project,
                fields={k: v for k, v in row.items() if k not in BOOKKEEPING},
            )
        )
    return sorted(events, key=lambda item: item.at)


def _context(event: Event) -> dict[str, Any]:
    """The event's fields plus the derived values the templates use."""

    ctx = dict(event.fields)
    if isinstance(ctx.get("delay_ms"), int | float):
        ctx["delay_s"] = f"{ctx['delay_ms'] / 1000:.1f}"
    if isinstance(ctx.get("size_bytes"), int | float):
        ctx["kb"] = max(1, round(ctx["size_bytes"] / 1024))
    changes = ctx.get("spec_changes")
    if isinstance(changes, dict):
        ctx["changes"] = ", ".join(f"{count} {kind}" for kind, count in sorted(changes.items())) or "no changes"
    if isinstance(ctx.get("duration_s"), int | float):
        ctx["duration_s"] = (
            f"{ctx['duration_s']:.0f}" if ctx["duration_s"] >= SECONDS_SHOWN_WHOLE else f"{ctx['duration_s']:.1f}"
        )
    return ctx


TEMPLATES: Final = {
    "api.project.created": "Project created",
    "api.batch.created": "Upload started, {file_count} files",
    "api.batch.ended": "Upload finished, {file_count} files",
    "api.document.uploaded": "File uploaded ({kb} KB)",
    "api.document.parse_queued": "File queued for parsing",
    "document.parse.started": "Parsing started ({media_type})",
    "document.parse.progress": "Parsing {pages_done}/{pages_total} pages",
    "document.parse.completed": "Parsing done, {markdown_chars} characters in {duration_s}s",
    "api.graph_build.requested": "Build requested, {documents} documents",
    "api.graph_build.started": "Build started",
    "api.graph_build.finished": "Build {status} in {duration_s}s, {changes}, {llm_calls} LLM calls",
    "api.graph_build.failed": "Build failed: {error_code}",
    "api.graph_build.cancelled": "Build cancelled",
    "api.graph_build.unavailable": "Build is not configured",
    "graph.llm.retry": "LLM call retried ({call_class}, attempt {attempt}, {reason}), next in {delay_s}s",
    "graph.llm.warm_up_failed": "LLM warm-up failed",
    "graph.infer.rule_failed": "Inference rule {rule} failed ({error_code})",
}


def _generic(event: Event) -> str:
    parts = event.event.split(".")
    if len(parts) > 1 and parts[0] in PREFIXES:
        parts = parts[1:]
    name = " ".join(part.replace("_", " ") for part in parts)
    extras = " ".join(f"{k}={_short(v)}" for k, v in event.fields.items() if v not in (None, "", [], {}))
    return f"{name} · {extras}" if extras else name


def _short(value: Any) -> str:
    text = json.dumps(value, separators=(",", ":")) if isinstance(value, dict | list) else str(value)
    return text if len(text) <= SHORT else text[: SHORT - 1] + "…"


def describe(event: Event) -> str:
    """A short readable line for one event (never raw JSON)."""

    template = TEMPLATES.get(event.event)
    if template is not None:
        try:
            return template.format_map(_context(event))
        except (KeyError, ValueError):
            pass
    return _generic(event)


def format_line(event: Event) -> str:
    """``HH:MM:SS  text`` in local time."""

    return f"{event.at.astimezone():%H:%M:%S}  {describe(event)}"


def is_warning(event: Event) -> bool:
    return event.level in WARN_LEVELS


@dataclass(frozen=True, slots=True)
class Explanation:
    code: str
    error_type: str
    sentence: str
    fix: str

    def text(self) -> str:
        return f"{self.sentence}\nFix: {self.fix}\n{self.code}" + (f" · {self.error_type}" if self.error_type else "")


GATEWAY_FIX: Final = "Check LLM_GATEWAY_URL and your network or VPN; `graphico doctor` tests it."
KEYS_FIX: Final = "Check LLM_GATEWAY_API_KEY and the model names in .env.local; `graphico doctor` tests them."
UNUSABLE_FIX: Final = "Build again; if it repeats, set a stronger GRAPH_LLM_MODEL in .env.local."
STORE_FIX: Final = "Check the stack with `graphico status`; `graphico up` starts it."
DISK_FIX: Final = "Check free disk space and the Docker volumes (`docker volume ls`), then build again."
INTERNAL_FIX: Final = "Build again; if it repeats, send the api log (`docker logs graphico-api`) to the Graphico team."

# code -> (sentence with a {detail} slot for "(embedding, model, 4 attempts)", fix)
EXPLANATIONS: Final = {
    "llm_unreachable": ("The LLM gateway did not answer{detail}.", GATEWAY_FIX),
    "llm_fatal": ("The LLM gateway rejected the key or the model{detail}.", KEYS_FIX),
    "llm_exhausted": ("The LLM kept failing or rate limiting{detail}.", "Wait a few minutes and build again."),
    "llm_malformed": ("The LLM answered in a form Graphico could not read{detail}.", UNUSABLE_FIX),
    "llm_refused": ("The LLM refused to answer{detail}.", UNUSABLE_FIX),
    "llm_truncated": ("The LLM answer was cut off{detail}.", UNUSABLE_FIX),
    "llm_overflow": ("A document part is too long for the LLM{detail}.", UNUSABLE_FIX),
    "llm_output_schema_invalid": ("The LLM answer did not match the expected shape{detail}.", UNUSABLE_FIX),
    "store_unreachable": ("The database did not answer{detail}.", STORE_FIX),
    "graph_build_unavailable": ("The graph build is not configured.", "Run `graphico setup` to set the LLM keys."),
    "file_store_unreadable": ("The build's working files could not be read{detail}.", DISK_FIX),
    "file_store_unwritable": ("The build's working files could not be written{detail}.", DISK_FIX),
    "registry_unreadable": ("The build's registry could not be read{detail}.", DISK_FIX),
    "registry_unwritable": ("The build's registry could not be written{detail}.", DISK_FIX),
    "unexpected_error": ("The build hit an internal error{detail}.", INTERNAL_FIX),
    "embedding_dim_mismatch": (
        "The embedding model returns another dimension than GRAPH_EMBEDDING_DIM{detail}.",
        "Run `graphico doctor`: it measures the model's dimension. Set GRAPH_EMBEDDING_DIM to it, then build again.",
    ),
    "vector_index_mismatch": (
        "The graph store was created for another embedding dimension than GRAPH_EMBEDDING_DIM.",
        "Set GRAPH_EMBEDDING_DIM back to the earlier value, or run `graphico reset` to start over.",
    ),
    "partially_succeeded": (
        "The build finished, but some parts of your files were skipped.",
        "Build again to retry them; the log shows which.",
    ),
}
DETAIL_KEYS: Final = ("call_class", "model", "store")
RESET_NOTE: Final = "`graphico reset` deletes every local project, upload and graph"
# Configuration errors whose fix needs the failure's own values: code -> (sentence, fix), formatted with them.
CONFIG_EXPLANATIONS: Final = {
    "embedding_dim_mismatch": (
        "The embedding model {model} returns {actual} dimensions, but GRAPH_EMBEDDING_DIM is {expected}.",
        (
            "Set GRAPH_EMBEDDING_DIM={actual} (Settings, or .env.local), restart the stack (r on the Stack screen), "
            "then build again."
        ),
    ),
    "vector_index_mismatch": (
        (
            "The graph store was created for {found_dimension}-dimension embeddings, but GRAPH_EMBEDDING_DIM is "
            "{expected_dimension}."
        ),
        (
            "Use an embedding model with {found_dimension} dimensions and GRAPH_EMBEDDING_DIM={found_dimension}, or "
            "run `graphico reset` to start over with {expected_dimension} (" + RESET_NOTE + ")."
        ),
    ),
}


def explain(error_code: str | None, fields: dict[str, Any] | None = None) -> tuple[str, str]:
    """``(sentence, fix)`` for a build ``error_code``; ``fields`` are the failure line's (``error_fields``,
    ``error_type``). An unknown code is shown with its error type."""

    info = fields or {}
    code = error_code or "unknown"
    config = CONFIG_EXPLANATIONS.get(code)
    if config is not None:
        try:
            return config[0].format(**info), config[1].format(**info)
        except (KeyError, IndexError, ValueError):
            pass  # the failure line lacked a value: the generic sentence below
    known = EXPLANATIONS.get(code)
    if known is None:
        kind = f" ({info['error_type']})" if info.get("error_type") else ""
        return f"The build failed with {code}{kind}.", "Read the api log: `docker logs graphico-api`."
    bits = [str(info[key]) for key in DETAIL_KEYS if info.get(key)]
    if info.get("attempts"):
        bits.append(f"{info['attempts']} attempts")
    detail = f" ({', '.join(bits)})" if bits else ""
    return known[0].format(detail=detail), known[1]


def last_failure(events: Iterable[Event]) -> Event | None:
    return next((item for item in reversed(list(events)) if item.event == BUILD_FAILED), None)


def failure(code: str | None, events: Iterable[Event]) -> Explanation:
    """The explanation of the last failed build: ``code`` from the api status, details from the failure line."""

    line = last_failure(events)
    fields: dict[str, Any] = {}
    if line is not None:
        inner = line.fields.get("error_fields")
        fields = {**(inner if isinstance(inner, dict) else {}), "error_type": line.fields.get("error_type")}
        code = code or str(line.fields.get("error_code") or "") or None
    sentence, fix = explain(code, fields)
    return Explanation(code or "unknown", str(fields.get("error_type") or ""), sentence, fix)


class Tail:
    """Hands out each event once (``graphico build --wait`` prints new lines as they appear)."""

    def __init__(self, project_id: str) -> None:
        self.project_id = project_id
        self.seen: set[tuple[str, str, str]] = set()

    def prime(self, raw: Iterable[str]) -> None:
        """Mark what is already in the log as seen."""

        self.seen.update(item.key for item in parse_lines(raw, self.project_id))

    def new(self, raw: Iterable[str]) -> list[Event]:
        fresh = [item for item in parse_lines(raw, self.project_id) if item.key not in self.seen]
        self.seen.update(item.key for item in fresh)
        return fresh


def printer(emit: Callable[[str], None], tail: Tail, read: Callable[[], list[str]]) -> Callable[[], None]:
    """A callback that prints the project's new events through ``emit``."""

    def tick() -> None:
        for item in tail.new(read()):
            emit(format_line(item))

    return tick
