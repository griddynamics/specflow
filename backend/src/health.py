"""Dependency health checks shared by ``/readyz`` and ``specflow worker --check``.

A check never reports exception text: ``detail`` is one of the fixed codes
below. Each probe has its own 2 s timeout and the API caches a whole snapshot
for 10 s (SPECS AC-7.11, AC-4.5, AC-2.3).
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Final

import httpx
import openai
from sqlalchemy import column, func, select, table, text

from db import session as db_session
from graph.core.errors import ConfigurationError
from graph.stores import build_store
from logger.logger import INFO, WARNING, get_logger, log_event
from settings import DatabaseRole, GraphBuildSettings, RoleSettings, load_settings

logger = get_logger("health")

CHECK_TIMEOUT_SECONDS: Final = 2.0
CACHE_SECONDS: Final = 10.0
CLI_TIMEOUT_SECONDS: Final = 5.0  # `worker --check` connects from scratch
DETAIL_OK: Final = "ok"
DETAIL_TIMEOUT: Final = "timeout"
DETAIL_UNAVAILABLE: Final = "unavailable"
CHECK_NAMES: Final = ("database", "graph")
PREFLIGHT_LIMIT_SECONDS: Final = 30.0  # `specflow preflight` limit for each check (the models answer slowly)
PREFLIGHT_MODEL_TOKENS: Final = 16
PREFLIGHT_RETRIES: Final = 0  # a refusing endpoint is reported at once, not retried

Probe = Callable[[], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class CheckResult:
    """One dependency check: ``ok`` plus a fixed ``detail`` code (never exception text). A library
    ``ConfigurationError`` adds its own code, e.g. ``unavailable (store_sdk_missing)``."""

    name: str
    ok: bool
    detail: str
    duration_ms: int


class CheckReport(dict[str, CheckResult]):
    """``dict[str, CheckResult]`` whose ``int()`` is the process exit code (0 all ok, else 1)."""

    @property
    def all_ok(self) -> bool:
        return all(result.ok for result in self.values())

    def __int__(self) -> int:
        return 0 if self.all_ok else 1


class _ProbeFailedError(Exception):
    """A probe failure reduced to its exception type name; its text is never kept here."""

    def __init__(self, error_type: str, code: str | None = None) -> None:
        super().__init__(error_type)
        self.error_type = error_type
        self.code = code  # the code of a library ConfigurationError (a fixed string, never a value)


class _RefusedError(Exception):
    """A preflight check that ran and found the dependency wrong: ``code`` is its fixed ``detail``."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


async def _await_probe(probe: Probe, limit_seconds: float) -> None:
    """Await ``probe`` within the limit: a timeout stays ``TimeoutError`` and a preflight refusal passes through;
    any other failure becomes ``_ProbeFailedError`` (only its type name is carried on)."""

    try:
        await asyncio.wait_for(probe(), limit_seconds)
    except (TimeoutError, _RefusedError):
        raise
    except Exception as error:  # any failure means not ready
        code = error.code if isinstance(error, ConfigurationError) else None
        raise _ProbeFailedError(type(error).__name__, code) from error


async def run_probe(name: str, probe: Probe, limit_seconds: float = CHECK_TIMEOUT_SECONDS) -> CheckResult:
    started = time.perf_counter()
    ok, detail = True, DETAIL_OK
    try:
        await _await_probe(probe, limit_seconds)
    except TimeoutError:
        ok, detail = False, DETAIL_TIMEOUT
    except _ProbeFailedError as failure:  # text is never exposed: only the type name is logged
        ok, detail = False, DETAIL_UNAVAILABLE
        fields: dict[str, Any] = {"error_type": failure.error_type}
        if failure.code is not None:
            detail = f"{DETAIL_UNAVAILABLE} ({failure.code})"
            fields["code"] = failure.code
        log_event(logger, WARNING, "health.check.failed", check=name, **fields)
    return CheckResult(name, ok, detail, int((time.perf_counter() - started) * 1000))


async def run_probes(probes: dict[str, Probe], limit_seconds: float = CHECK_TIMEOUT_SECONDS) -> CheckReport:
    results = await asyncio.gather(*(run_probe(name, probe, limit_seconds) for name, probe in probes.items()))
    return CheckReport({result.name: result for result in results})


class Readiness:
    """Runs the probes at most once per ``ttl`` seconds; concurrent callers share one run."""

    def __init__(
        self,
        probes: dict[str, Probe],
        *,
        ttl: float = CACHE_SECONDS,
        timeout: float = CHECK_TIMEOUT_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._probes, self._ttl, self._timeout, self._clock = (
            probes,
            ttl,
            timeout,
            clock,
        )
        self._lock = asyncio.Lock()
        self._at: float | None = None
        self._report = CheckReport()

    async def snapshot(self) -> CheckReport:
        async with self._lock:
            now = self._clock()
            if self._at is None or now - self._at >= self._ttl:
                self._report = await run_probes(self._probes, self._timeout)
                self._at = self._clock()
            return self._report


def database_probe(engine: Any) -> Probe:
    async def probe() -> None:
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))

    return probe


def graph_probe(store: Any) -> Probe:
    """The graph store's own reachability check (``GraphStore.check``)."""

    check: Probe = store.check
    return check


def _graph_unconfigured(code: str) -> Probe:
    """A probe for a store that cannot be built (unknown adapter, missing SDK): reported as unavailable
    with the ``ConfigurationError`` code ``build_store`` raised (``store_not_available``, ``store_sdk_missing``)."""

    async def probe() -> None:
        raise ConfigurationError(code)

    return probe


async def run_checks(role: DatabaseRole, *, settings: RoleSettings | None = None) -> CheckReport:
    """Check every dependency ``role`` needs, with throwaway connections.

    Loads the settings from the environment unless given. ``int(report)`` is the
    exit code ``specflow worker --check`` returns.
    """

    if settings is None:
        settings = load_settings(role)
    cleanups: list[Callable[[], Awaitable[None]]] = []
    probes: dict[str, Probe] = {}
    try:
        engine = db_session.build_engine(settings.database)
        cleanups.append(engine.dispose)
        probes["database"] = database_probe(engine)
        if settings.graph_store is not None:
            try:
                graph = build_store(settings.graph_store.to_store_config())
            except ConfigurationError as error:
                log_event(logger, WARNING, "health.graph.store_unbuildable", code=error.code)
                probes["graph"] = _graph_unconfigured(error.code)
            else:
                cleanups.append(graph.close)
                probes["graph"] = graph_probe(graph)
        report = await run_probes(probes, CLI_TIMEOUT_SECONDS)
    finally:
        for cleanup in cleanups:
            await asyncio.shield(cleanup())
    for result in report.values():
        log_event(
            logger,
            INFO,
            "health.check.completed",
            role=role,
            check=result.name,
            ok=result.ok,
            detail=result.detail,
            duration_ms=result.duration_ms,
        )
    return report


HttpGet = Callable[..., Awaitable[Any]]
_OK_SCHEMA: Final = {
    "type": "object",
    "properties": {"ok": {"type": "boolean"}},
    "required": ["ok"],
    "additionalProperties": False,
}
_PROBE_MESSAGE: Final = [{"role": "user", "content": "Answer with ok set to true."}]
_PROBE_TOOL: Final = {
    "type": "function",
    "function": {"name": "report", "description": "Report that the call works.", "parameters": _OK_SCHEMA},
}


def _numbers(value: str) -> tuple[int, ...]:
    """The leading numeric parts of a version text (``16.4 (Debian)`` is ``(16, 4)``, ``17beta1`` is ``(17,)``)."""

    found = re.match(r"\d+(?:\.\d+)*", value)
    return tuple(int(part) for part in found.group().split(".")) if found else ()


async def _http_get_json(url: str, *, limit_seconds: float = PREFLIGHT_LIMIT_SECONDS) -> Any:
    async with httpx.AsyncClient(timeout=limit_seconds, follow_redirects=False) as client:
        response = await client.get(url, headers={"Accept": "application/json"})
        response.raise_for_status()
        return response.json()


async def _postgres_versions(config: Any) -> tuple[str, str]:
    """The server version text and the ``vector`` extension version text (empty: not installed) of the PostgreSQL
    graph store ``config``, on a throwaway engine of the adapter ``build_store`` has loaded."""

    engine = sys.modules["graph.stores.postgres.executor"].build_engine(config, pool_size=1)
    try:
        async with engine.connect() as connection:
            server = (await connection.execute(select(func.current_setting("server_version")))).scalar_one()
            vector = (
                await connection.execute(
                    select(column("extversion")).select_from(table("pg_extension")).where(column("extname") == "vector")
                )
            ).scalar_one_or_none()
    finally:
        await engine.dispose()
    return str(server), str(vector or "")


def _graph_environment_probe(settings: RoleSettings, graph: Any) -> Probe:
    """``store.check()``; for a PostgreSQL store also the server and ``vector`` versions its schema setup requires
    (the limits ``MINIMUM_SERVER`` and ``MINIMUM_VECTOR`` of its schema setup)."""

    async def probe() -> None:
        await graph.check()
        if settings.graph_store is None or settings.graph_store.backend != "postgres":
            return
        # ``build_store`` loaded the adapter; ``health`` never imports it, so an api on another store never
        # loads the driver (tests/test_graph_stores.py).
        schema = sys.modules["graph.stores.postgres.schema"]
        server_text, vector_text = await _postgres_versions(settings.graph_store.to_store_config())
        server, vector = _numbers(server_text), _numbers(vector_text)
        if server < schema.MINIMUM_SERVER:
            raise _RefusedError("server_too_old")
        if not vector:
            raise _RefusedError("vector_missing")
        if vector < schema.MINIMUM_VECTOR:
            raise _RefusedError("vector_too_old")

    return probe


def _identity_probe(settings: RoleSettings, http: HttpGet) -> Probe:
    async def probe() -> None:
        auth = settings.auth
        if auth is None or not auth.issuer:
            raise ValueError("no_issuer")
        discovery = await http(f"{auth.issuer.rstrip('/')}/.well-known/openid-configuration")
        if discovery.get("issuer") != auth.issuer:
            raise _RefusedError("issuer_mismatch")
        keys = await http(auth.jwks_url or discovery["jwks_uri"])
        if not keys.get("keys"):
            raise _RefusedError("no_keys")

    return probe


def _model_probe(models: GraphBuildSettings, client: Any) -> Probe:

    async def one(model: str) -> None:
        response = await client.chat.completions.create(
            model=model,
            messages=_PROBE_MESSAGE,
            max_tokens=PREFLIGHT_MODEL_TOKENS,
            response_format={
                "type": "json_schema",
                "json_schema": {"name": "preflight", "strict": True, "schema": _OK_SCHEMA},
            },
        )
        try:
            answer = json.loads(response.choices[0].message.content)
        except (TypeError, ValueError, IndexError, AttributeError):
            raise _RefusedError("no_schema_output") from None
        if not isinstance(answer, dict) or set(answer) != {"ok"} or not isinstance(answer["ok"], bool):
            raise _RefusedError("no_schema_output")

    async def probe() -> None:
        await one(models.main_model)
        await one(models.small_model)

    return probe


def _tools_probe(models: GraphBuildSettings, client: Any) -> Probe:

    async def probe() -> None:
        response = await client.chat.completions.create(
            model=models.main_model,
            messages=_PROBE_MESSAGE,
            max_tokens=PREFLIGHT_MODEL_TOKENS,
            tools=[_PROBE_TOOL],
            tool_choice="required",
        )
        if not response.choices[0].message.tool_calls:
            raise _RefusedError("no_tool_call")

    return probe


def _embedding_probe(models: GraphBuildSettings, client: Any) -> Probe:

    async def probe() -> None:
        response = await client.embeddings.create(
            model=models.embedding_model, input="preflight", encoding_format="float"
        )
        if len(response.data[0].embedding) != models.embedding_dim:
            raise _RefusedError("dimension_mismatch")

    return probe


async def _run_preflight_check(name: str, probe: Probe, limit_seconds: float) -> CheckResult:
    """One check within the limit; a ``_RefusedError`` is its own fixed code, any other failure ``unavailable``."""

    started = time.perf_counter()
    ok, detail = True, DETAIL_OK
    try:
        await _await_probe(probe, limit_seconds)
    except TimeoutError:
        ok, detail = False, DETAIL_TIMEOUT
    except _RefusedError as refusal:
        ok, detail = False, refusal.code
    except _ProbeFailedError as failure:  # only the type name is logged, never the text
        ok, detail = False, DETAIL_UNAVAILABLE
        log_event(logger, WARNING, "health.check.failed", check=name, error_type=failure.error_type)
    return CheckResult(name, ok, detail, int((time.perf_counter() - started) * 1000))


async def run_preflight(
    settings: RoleSettings,
    *,
    limit_seconds: float = PREFLIGHT_LIMIT_SECONDS,
    http: HttpGet | None = None,
    model_client: Any | None = None,
) -> CheckReport:
    """Check every dependency of an installation, one after the other, and name the ones that fail.

    The database, the graph store (for PostgreSQL also its server and ``vector`` versions), the identity provider
    and, when the graph build is configured, the model endpoint (a schema answer, a tool call, an embedding of
    the configured size). Each check has its own ``limit_seconds``. ``int(report)`` is the exit code.
    """

    getter: HttpGet = http or (lambda url: _http_get_json(url, limit_seconds=limit_seconds))
    cleanups: list[Callable[[], Awaitable[None]]] = []
    probes: dict[str, Probe] = {}
    try:
        engine = db_session.build_engine(settings.database)
        cleanups.append(engine.dispose)
        probes["database"] = database_probe(engine)
        if settings.graph_store is not None:
            try:
                graph = build_store(settings.graph_store.to_store_config())
            except ConfigurationError as error:
                log_event(logger, WARNING, "health.graph.store_unbuildable", code=error.code)
                probes["graph"] = _graph_unconfigured(error.code)
            else:
                cleanups.append(graph.close)
                probes["graph"] = _graph_environment_probe(settings, graph)
        probes["identity"] = _identity_probe(settings, getter)
        models = settings.graph_build
        if models is None:
            log_event(logger, INFO, "preflight.model.skipped")
        else:
            client = model_client
            if client is None:
                client = openai.AsyncOpenAI(
                    base_url=models.llm_gateway_url,
                    api_key=models.llm_gateway_api_key.get_secret_value(),
                    max_retries=PREFLIGHT_RETRIES,
                    timeout=limit_seconds,
                )
                cleanups.append(client.close)
            probes["model"] = _model_probe(models, client)
            probes["model_tools"] = _tools_probe(models, client)
            probes["embedding"] = _embedding_probe(models, client)
        report = CheckReport()
        for name, probe in probes.items():
            result = await _run_preflight_check(name, probe, limit_seconds)
            report[name] = result
            log_event(
                logger,
                INFO,
                "health.check.completed",
                role="preflight",
                check=name,
                ok=result.ok,
                detail=result.detail,
                duration_ms=result.duration_ms,
            )
    finally:
        for cleanup in cleanups:
            await asyncio.shield(cleanup())
    failed = [name for name, result in report.items() if not result.ok]
    if failed:
        log_event(logger, WARNING, "preflight.failed", failed=failed)
    else:
        log_event(logger, INFO, "preflight.passed")
    return report
