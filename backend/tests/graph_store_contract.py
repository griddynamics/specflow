"""What every graph store adapter must do, as data and a harness interface (design D1, D8, D10, D11).

``tests/test_graph_store_contract.py`` runs one suite over every ``AdapterHarness`` in ``HARNESSES``.
A harness wraps one adapter around a fake of its SDK (no server): it builds the adapter's
``GraphStore`` and lets the suite script what the backend answers or how it fails, and read back what
reached it. An adapter milestone adds its harness here and the whole suite runs against it.

What the suite proves offline (the neutral half of the contract): the project-id guard in front of the
backend, error classes and neutral codes with the store name, the retry policy, transactions (one
all-or-nothing group, or a commit per statement when ``multi_statement_tx`` is false), rows passing
through as plain data, and the property payloads (``None`` removes a property, lists keep their order,
scalars keep their type) reaching the backend unchanged. What only a real backend can show (the columns of
each query, the stored form of a value) is the live suites' and the golden parity's job.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Final, Protocol, cast

import asyncpg
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from graph.core import (
    ConfigurationError,
    ConformanceError,
    GraphWriteError,
    InfrastructureUnavailableError,
)
from graph.core.dialect import ExecutionPlan
from graph.core.queries import Query
from graph.core.store import (
    QUERY_TOO_COMPLEX,
    STORE_ACCESS_DENIED,
    STORE_AUTH_REJECTED,
    STORE_DATABASE_NOT_FOUND,
    STORE_QUERY_REJECTED,
    STORE_READ_FAILED,
    STORE_UNREACHABLE,
    STORE_WRITE_FAILED,
    GraphStore,
    StoreCapabilities,
)
from graph.stores.postgres import PostgresDialect, PostgresStore
from graph.stores.postgres.dialect import referenced_parameters
from graph.stores.postgres.executor import CAPABILITIES

CANARY: Final = "message carrying secret-value-123"
FAILURES: Final = (
    "unreachable",
    "auth_rejected",
    "access_denied",
    "database_not_found",
    "query_rejected",
    "server_error",
    "too_complex",
)
# kind -> (read: class, code; write: class, code): the neutral mapping of design D11 and D6.
EXPECTED: Final[dict[str, tuple[tuple[type, str], tuple[type, str]]]] = {
    "unreachable": (
        (InfrastructureUnavailableError, STORE_UNREACHABLE),
        (InfrastructureUnavailableError, STORE_UNREACHABLE),
    ),
    "auth_rejected": ((ConfigurationError, STORE_AUTH_REJECTED), (ConfigurationError, STORE_AUTH_REJECTED)),
    "access_denied": ((ConfigurationError, STORE_ACCESS_DENIED), (ConfigurationError, STORE_ACCESS_DENIED)),
    "database_not_found": (
        (ConfigurationError, STORE_DATABASE_NOT_FOUND),
        (ConfigurationError, STORE_DATABASE_NOT_FOUND),
    ),
    "query_rejected": ((ConformanceError, STORE_QUERY_REJECTED), (GraphWriteError, STORE_WRITE_FAILED)),
    "server_error": ((InfrastructureUnavailableError, STORE_READ_FAILED), (GraphWriteError, STORE_WRITE_FAILED)),
    "too_complex": ((ConformanceError, QUERY_TOO_COMPLEX), (GraphWriteError, STORE_WRITE_FAILED)),
}
CHECK_FAILURES: Final = ("unreachable", "auth_rejected", "database_not_found")
# A lost connection is transient on PostgreSQL: it is retried, then mapped; every other failure is permanent.
RETRIED_FAILURES: Final = ("unreachable",)
PERMANENT_FAILURES: Final = tuple(kind for kind in FAILURES if kind not in RETRIED_FAILURES)


@dataclass
class Executed:
    """One statement that reached the backend: how it ran and the parameters it was given."""

    mode: str  # "read" or "write"
    params: dict[str, Any]


class AdapterHarness(Protocol):
    """One adapter around a fake SDK."""

    backend: str
    capabilities: StoreCapabilities
    statements: list[Executed]
    events: list[str]  # "begin", "statement", "commit", "rollback" in order, one set per transaction
    sleeps: list[float]  # the waits between retries

    def store(self) -> GraphStore: ...

    def answer(self, rows: list[dict[str, Any]]) -> None:
        """Every following statement returns ``rows``."""

    def fail(self, *kinds: str | None) -> None:
        """The following statements fail as the SDK would, one kind each (``None``: succeeds); a kind of
        ``FAILURES`` or ``"transient"`` (a retryable failure)."""

    def fail_check(self, kind: str) -> None:
        """The next ``store.check()`` fails as the SDK would (a kind of ``CHECK_FAILURES``)."""


# The PostgreSQL harness: the PostgreSQL store over a fake SQLAlchemy engine ----------------------------


def _wrapped(error: asyncpg.PostgresError) -> DBAPIError:
    return DBAPIError("statement", {}, error)  # SQLAlchemy wraps every driver error


_ERRORS: Final[dict[str, Callable[[], BaseException]]] = {
    "unreachable": lambda: _wrapped(asyncpg.ConnectionDoesNotExistError(CANARY)),
    "auth_rejected": lambda: _wrapped(asyncpg.InvalidPasswordError(CANARY)),
    "access_denied": lambda: _wrapped(asyncpg.InsufficientPrivilegeError(CANARY)),
    "database_not_found": lambda: _wrapped(asyncpg.InvalidCatalogNameError(CANARY)),
    "query_rejected": lambda: _wrapped(asyncpg.PostgresSyntaxError(CANARY)),
    "server_error": lambda: _wrapped(asyncpg.DiskFullError(CANARY)),
    "too_complex": lambda: _wrapped(asyncpg.StatementTooComplexError(CANARY)),
    "transient": lambda: _wrapped(asyncpg.DeadlockDetectedError(CANARY)),
}
# The parameters the dialect sends as JSON text; the harness records what they hold.
_JSON_PARAMETERS: Final = frozenset({"props"})
# A parameter only the transaction-local settings in front of a vector or infer statement bind: such a
# statement is not a library statement, so it is answered with no rows and not recorded.
_SETTINGS_PARAMETER: Final = "plan_cache_mode"


class _FilledDialect(PostgresDialect):
    """The PostgreSQL dialect with a placeholder for every parameter a statement binds that the caller did not
    pass: the suite runs the catalog without each query's parameters (what each binds is the dialect's own suite,
    ``tests/test_store_postgres.py``), so the guard, the error map and the transactions are what is tested here."""

    def plan(self, query: Query, params: Mapping[str, Any]) -> ExecutionPlan:
        filled = {"vector": [0.5, 0.25], "k": 10, "query": "a b", **params}
        for name in referenced_parameters(self.render(query, filled)):
            filled.setdefault(name, None)
        return super().plan(query, filled)


class _Result:
    returns_rows = True

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def mappings(self) -> _Result:
        return self

    def all(self) -> list[dict[str, Any]]:
        return self._rows


class _Transaction:
    def __init__(self, harness: PostgresHarness) -> None:
        self._harness = harness
        self.is_active = True
        harness.events.append("begin")

    def __await__(self) -> Any:
        async def begun() -> _Transaction:
            return self

        return begun().__await__()

    async def commit(self) -> None:
        self.is_active = False
        self._harness.events.append("commit")

    async def rollback(self) -> None:
        self.is_active = False
        self._harness.events.append("rollback")


class _Connection:
    def __init__(self, harness: PostgresHarness) -> None:
        self._harness = harness
        self._mode = "write"
        self._begun = False

    async def __aenter__(self) -> _Connection:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None

    async def execution_options(self, **options: Any) -> _Connection:
        if options.get("postgresql_readonly"):
            self._mode = "read"
        return self

    def begin(self) -> _Transaction:
        self._begun = True
        return _Transaction(self._harness)

    async def execute(self, _statement: Any, params: dict[str, Any]) -> _Result:
        h = self._harness
        if not self._begun:  # the readiness check: one statement outside a transaction
            kind, h.check_failure = h.check_failure, None
            if kind is not None:
                failure = _ERRORS[kind]()
                raise failure
            return _Result([{"ok": 1}])
        if _SETTINGS_PARAMETER in params:
            return _Result([])
        recorded = {
            name: json.loads(value) if name in _JSON_PARAMETERS and isinstance(value, str) else value
            for name, value in params.items()
        }
        h.events.append("statement")
        h.statements.append(Executed(self._mode, recorded))
        kind = h.failures.pop(0) if h.failures else None
        if kind is not None:
            failure = _ERRORS[kind]()
            raise failure
        return _Result([dict(row) for row in h.rows])


class _Engine:
    def __init__(self, harness: PostgresHarness) -> None:
        self._harness = harness

    def connect(self) -> _Connection:
        return _Connection(self._harness)


class _HarnessStore(PostgresStore):
    """The PostgreSQL store with the filled dialect (see ``_FilledDialect``)."""

    def __init__(self, harness: PostgresHarness) -> None:
        async def sleep(delay: float) -> None:
            harness.sleeps.append(delay)

        super().__init__(cast(AsyncEngine, _Engine(harness)), sleep=sleep)
        self._dialect = _FilledDialect(self.schema)


@dataclass
class PostgresHarness:
    """The PostgreSQL adapter over a fake SQLAlchemy engine: each statement inside a transaction is recorded
    with its mode (a read-only transaction is a read) and answers the scripted rows or failure."""

    backend: str = "postgres"
    capabilities: StoreCapabilities = CAPABILITIES
    statements: list[Executed] = field(default_factory=list)
    events: list[str] = field(default_factory=list)
    sleeps: list[float] = field(default_factory=list)
    rows: list[dict[str, Any]] = field(default_factory=list)
    failures: list[str | None] = field(default_factory=list)
    check_failure: str | None = None

    def store(self) -> GraphStore:
        return _HarnessStore(self)

    def answer(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    def fail(self, *kinds: str | None) -> None:
        self.failures = list(kinds)

    def fail_check(self, kind: str) -> None:
        self.check_failure = kind


HARNESSES: Final[dict[str, Callable[[], AdapterHarness]]] = {
    "postgres": PostgresHarness,
}
