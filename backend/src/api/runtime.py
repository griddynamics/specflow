"""The process-wide resources of the API, built once and closed on shutdown."""

from __future__ import annotations

import asyncio
import functools
import os
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession

from agent_runtime import tracing
from api.contained import Contained
from api.errors import ApiError, database_unavailable, graph_unavailable, required
from api.gap.notice import GapNotice
from api.gap.runner import GapRunner
from api.github_clone.runner import CloneCheckRunner
from api.github_projects.runner import GitHubProjectsRunner
from api.graph_build.runner import GraphBuildRunner
from api.imports import ImportRunner
from api.imports import linear_wiring as linear_import_wiring
from api.jira.connections import AtlassianConnections
from api.jira.runner import JiraSyncRunner
from api.jira_gaps import JiraGaps
from api.jira_gaps.poller import JiraGapPoller
from api.jira_gaps.poster import JiraGapPoster
from api.linear import wiring as linear_wiring
from api.linear_gaps import wiring as linear_gaps_wiring
from api.linear_plan import wiring as linear_plan_wiring
from api.notion_plan.runner import NotionPlanRunner
from api.parser_process import HealthCheck, ParserProcess
from api.plan.runner import GraphPlanRunner
from api.plan_destinations import PlanDestinations
from box.connections import BoxConnections
from db import parse_jobs
from db import session as db_session
from db.box import connection_store as box_connection_store
from db.dropbox import connection_store as dropbox_connection_store
from db.github import connection_store
from db.models import Project
from db.notion import connection_store as notion_connection_store
from db.pending_originals import POOL_OVERFLOW, POOL_SIZE, PostgresObjectStore
from db.session import is_database_unreachable
from dropbox.connections import DropboxConnections
from github.clone_check import CloneCheck, SessionSnapshotRows
from github.connections import GitHubConnections
from graph.core import InfrastructureUnavailableError
from graph.core.store import as_executor
from graph.gap import GapSettings
from graph.plan.reader import load_plan
from graph.stores import build_store
from health import Readiness, database_probe, graph_probe
from jira.http import HttpJiraGateway
from logger.correlation import run_in_context
from logger.logger import INFO, WARNING, get_logger, log_event
from notion.connections import NotionConnections
from parser import health_server
from settings import (
    GRAPH_BUILD_SWITCHES,
    AtlassianOAuthSettings,
    GraphBuildSettings,
    JiraModeSettings,
    RoleSettings,
    parser_variables,
)

logger = get_logger("api.runtime")

DRIVE_POOL_SIZE: Final = 8  # threads of the API's own Drive pool
DRIVE_IDENTITY_POOL_SIZE: Final = 2  # identity reads never queue behind folder calls
DRIVE_TEST_CONCURRENCY: Final = 4  # Drive calls in flight per process (B4)
LOOPBACK: Final = "127.0.0.1"  # the parser child's health port is read inside the container
#: The process and runtime variables the parser child gets besides its role's settings (``parser_variables``), by exact
#: name: the interpreter's search path and home, the temporary directory, the time zone and the CA bundles.
PARSER_RUNTIME_NAMES: Final = (
    "PATH",
    "HOME",
    "TMPDIR",
    "LANG",
    "TZ",
    "MALLOC_ARENA_MAX",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "VIRTUAL_ENV",
)
#: ... and by prefix: locale, the interpreter, Hugging Face and Docling (the baked models, offline), the thread counts
#: of the math libraries and torch, libpq's TLS names (the parser role refuses the unsupported ones as the api does),
#: uv, and the central logger's ``LOGS_*`` (logger.config).
PARSER_RUNTIME_PREFIXES: Final = (
    "LC_",
    "PYTHON",
    "HF_",
    "DOCLING_",
    "OMP_",
    "MKL_",
    "OPENBLAS_",
    "TORCH_",
    "PG",
    "UV_",
    "LOGS_",
)


def agent_error(error: Exception) -> ApiError | None:
    """The API error of an infrastructure failure, else ``None`` (the generic 500 handler answers a bug).

    A graph outage is checked before ``is_database_unreachable``, which counts any ``OSError`` as a database outage.
    """

    if isinstance(error, InfrastructureUnavailableError):
        return graph_unavailable()
    if is_database_unreachable(error):
        return database_unavailable()
    return None


class DriveTimeoutError(Exception):
    """The time budget of a Drive call ran out (waiting for a slot counts)."""


@dataclass
class Runtime:
    """Everything a request handler needs; tests build it from fakes."""

    settings: RoleSettings
    session_factory: Any
    store: Any
    graph_store: Any  # graph.core.store.GraphStore; /readyz, the graph build runner and the agent reads use it
    readiness: Readiness
    drive: Any = None  # drive.gateway.DriveGateway; None = Drive unavailable
    drive_pool: ThreadPoolExecutor | None = None
    identity_pool: ThreadPoolExecutor | None = None
    drive_slots: asyncio.Semaphore | None = None
    # api.graph_build.runner.GraphBuildRunner; None = graph build not configured (503)
    graph_builds: Any = None
    # api.plan.runner.GraphPlanRunner; None = plan not configured (503); set with the graph build
    plans: Any = None
    # api.gap.runner.GapRunner; None = gap runs not configured (503); set with the graph build when GAP_ENABLED
    gaps: Any = None
    # api.jira.runner.JiraSyncRunner; None = Jira sync not configured (503); set when the ATLASSIAN_* variables are.
    # In oauth mode it holds the users' Atlassian connections (``jira.connections``).
    jira: Any = None
    # api.slack.app.SlackGaps (started by the app's lifespan, ``start_slack``); None = not configured or not connected
    slack: Any = None
    # github.connections.GitHubConnections; None = the GitHub integration is off (503); GITHUB_APP_CLIENT_ID sets it.
    github: Any = None
    # api.github_clone.runner.CloneCheckRunner: the clone checks that run in this process; None when GitHub is off
    github_clones: Any = None
    # box.connections.BoxConnections; None = the Box integration is off (503); BOX_OAUTH_CLIENT_ID sets it.
    box: Any = None
    # dropbox.connections.DropboxConnections; None = the Dropbox integration is off (503); DROPBOX_OAUTH_CLIENT_ID
    dropbox: Any = None
    # notion.connections.NotionConnections; None = the Notion integration is off (503); NOTION_OAUTH_CLIENT_ID sets it.
    notion: Any = None
    # api.plan_destinations.PlanDestinations: the plan runner's one post-plan hook; Jira is the first destination.
    plan_destinations: Any = None
    # api.jira_gaps.JiraGaps: the Jira gap channel; None without Atlassian OAuth or gap runs
    jira_gaps: Any = None
    # api.github_projects.runner.GitHubProjectsRunner: the GitHub Projects plan destination; None when GitHub is off
    github_projects: Any = None
    # api.linear.port.LinearConnectionsPort (stream S1); None = the Linear integration is off (503); set by
    # api.linear.wiring when LINEAR_OAUTH_CLIENT_ID is
    linear: Any = None
    # api.linear_plan.wiring (stream S3): the Linear plan destination; None until it is built (needs ``linear``)
    linear_plan: Any = None
    # api.linear_gaps.wiring (stream S5): the Linear gap channel; None until it is built (needs ``linear``)
    linear_gaps: Any = None
    # api.notion_plan.runner.NotionPlanRunner: the Notion plan destination; None when Notion is off
    notion_plan: Any = None
    # api.drive_import.runner.DriveImportRunner: the Google Drive imports of this process; built by the app's lifespan
    # with the Drive gateway (api.app.start_drive_imports)
    drive_imports: Any = None
    # api.imports.ImportRunner: the importers that run in this process (Confluence, Jira epics, Linear projects,
    # Box links)
    imports: Any = None
    # api.agent_reads.AgentReads, loaded on the first agent read; independent of the graph build switches
    agent_reads: Any = None
    # api.parser_process.ParserProcess: the parser child (``specflow parser``); built here, started and stopped by the
    # app's lifespan. None = no parser (the tests' runtimes)
    parser: Any = None
    cleanups: list[Callable[[], Awaitable[None]]] = field(default_factory=list)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[AsyncSession]:
        """One session and one transaction (committed on success).

        A database that cannot be reached becomes ``503 database_unavailable``;
        the log carries the event and the exception class, never driver text.
        """

        try:
            async with self.session_factory() as session, session.begin():
                yield session
        except Exception as error:
            if not is_database_unreachable(error):
                raise
            log_event(
                logger,
                WARNING,
                "api.database.unavailable",
                error_type=type(error).__name__,
            )
            raise database_unavailable() from None

    def _drive_pools(self) -> tuple[ThreadPoolExecutor, ThreadPoolExecutor]:
        if self.drive_pool is None:
            self.drive_pool = ThreadPoolExecutor(DRIVE_POOL_SIZE, "drive-api")
            self.cleanups.append(functools.partial(asyncio.to_thread, self.drive_pool.shutdown, wait=False))
        if self.identity_pool is None:
            self.identity_pool = ThreadPoolExecutor(DRIVE_IDENTITY_POOL_SIZE, "drive-identity")
            self.cleanups.append(functools.partial(asyncio.to_thread, self.identity_pool.shutdown, wait=False))
        if self.drive_slots is None:
            self.drive_slots = asyncio.Semaphore(DRIVE_TEST_CONCURRENCY)
        return self.drive_pool, self.identity_pool

    async def drive_call[T](
        self,
        function: Callable[..., T],
        *args: Any,
        by: float,
        identity: bool = False,
        **kwargs: Any,
    ) -> T:
        """Run a blocking Drive call off the event loop (INT-GDUI-0002/0003).

        ``by`` is a ``time.monotonic()`` value; ``DriveTimeoutError`` is raised when it
        passes. Folder calls run on the ``drive-api`` pool behind a semaphore of
        ``DRIVE_TEST_CONCURRENCY``; waiting for a slot counts against ``by``. The
        slot is released by the thread's own done-callback, not when the caller
        gives up: a thread that cannot be cancelled keeps its slot until it ends,
        so at most 4 Drive threads are in flight. Identity reads (``identity=True``)
        use their own small pool and no slot, so stuck folder calls can never make
        ``/drive/identity`` or the startup read answer ``too_slow``.
        """

        api_pool, identity_pool = self._drive_pools()
        slots = required(self.drive_slots, "the Drive slots exist once the pools are built")
        remaining = by - time.monotonic()
        if remaining <= 0:
            raise DriveTimeoutError
        held = False
        try:
            if not identity:
                await asyncio.wait_for(slots.acquire(), remaining)
                held = True
            loop = asyncio.get_running_loop()
            call = run_in_context(function, *args, **kwargs)  # keeps request_id
            future = loop.run_in_executor(identity_pool if identity else api_pool, call)
        except TimeoutError:
            raise DriveTimeoutError from None
        except BaseException:
            if held:
                slots.release()
            raise

        def finished(done: asyncio.Future[Any]) -> None:
            if held:
                slots.release()
            if not done.cancelled():
                done.exception()  # retrieved: a result nobody awaits is not an error

        future.add_done_callback(finished)
        remaining = by - time.monotonic()
        try:
            return await asyncio.wait_for(asyncio.shield(future), max(remaining, 0.0))
        except TimeoutError:
            raise DriveTimeoutError from None

    async def aclose(self) -> None:
        for cleanup in reversed(self.cleanups):
            await asyncio.shield(cleanup())


RuntimeFactory = Callable[[RoleSettings], Awaitable[Runtime]]


def parser_environment(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment of the parser child: what the parser role's settings read (``settings.parser_variables``) and
    the process variables of ``PARSER_RUNTIME_NAMES`` and ``PARSER_RUNTIME_PREFIXES``, taken from ``environ`` (default:
    this process's). Nothing else: the parser runs native code on uploaded files, so it never holds the integration
    keys, OAuth secrets or model keys of the api. A name that is unset stays absent."""

    source = os.environ if environ is None else environ
    names = {*parser_variables(), *PARSER_RUNTIME_NAMES}
    return {name: value for name, value in source.items() if name in names or name.startswith(PARSER_RUNTIME_PREFIXES)}


async def build_runtime(settings: RoleSettings) -> Runtime:
    """Tracing, the engine, the object store on its own engine, the graph store, the parser child (not started: the
    app's lifespan starts it) and, when configured, the graph build runner.

    Tracing (``agent_runtime.tracing``) covers the in-process graph build, gap and plan runs: Langfuse when the
    ``LANGFUSE_*`` settings are set, else the agents SDK tracing is switched off; it is flushed and shut down when the
    runtime closes. The database and graph store are lazy and show up in ``/readyz``.
    """

    graph_settings = required(settings.graph_store, "the api role requires graph store settings")
    async with AsyncExitStack() as stack:
        handle = tracing.configure(settings)
        stack.push_async_callback(asyncio.to_thread, handle.shutdown)
        engine = db_session.build_engine(settings.database)
        stack.push_async_callback(engine.dispose)
        # The store has its own pool: an upload holds a connection for its whole stream, never one of the requests'.
        store_engine = db_session.build_engine(settings.database, pool_size=POOL_SIZE, max_overflow=POOL_OVERFLOW)
        stack.push_async_callback(store_engine.dispose)
        store = PostgresObjectStore(store_engine)
        graph_store = build_store(graph_settings.to_store_config())
        stack.push_async_callback(graph_store.close)
        readiness = Readiness(
            {
                "database": database_probe(engine),
                "graph": graph_probe(graph_store),
            }
        )
        session_factory = db_session.build_session_factory(engine)
        runtime = Runtime(
            settings=settings,
            session_factory=session_factory,
            store=store,
            graph_store=graph_store,
            readiness=readiness,
            parser=ParserProcess(
                env=parser_environment(),
                health=HealthCheck(f"http://{LOOPBACK}:{settings.app.parser_health_port}{health_server.PATH}"),
            ),
        )
        if settings.jira is not None:
            _add_jira(runtime, settings.jira, settings, stack)
        if settings.github is not None:
            log_event(logger, INFO, "api.github.mode", mode="on")
            runtime.github = GitHubConnections(settings.github, store=connection_store(runtime.transaction))
            stack.push_async_callback(runtime.github.aclose)
            runtime.github_clones = CloneCheckRunner(
                CloneCheck(SessionSnapshotRows(runtime.transaction), runtime.github), transaction=runtime.transaction
            )
            stack.push_async_callback(runtime.github_clones.aclose)
            await runtime.github_clones.start_recovery()
        linear_wiring.add_linear(runtime, settings.linear, stack)  # LINEAR S1
        if settings.box is not None:
            log_event(logger, INFO, "api.box.mode", mode="on")
            runtime.box = BoxConnections(settings.box, store=box_connection_store(runtime.transaction))
            stack.push_async_callback(runtime.box.aclose)
        if settings.dropbox is not None:
            log_event(logger, INFO, "api.dropbox.mode", mode="on")
            runtime.dropbox = DropboxConnections(settings.dropbox, store=dropbox_connection_store(runtime.transaction))
            stack.push_async_callback(runtime.dropbox.aclose)
        if settings.notion is not None:
            log_event(logger, INFO, "api.notion.mode", mode="on")
            runtime.notion = NotionConnections(settings.notion, store=notion_connection_store(runtime.transaction))
            stack.push_async_callback(runtime.notion.aclose)
        runtime.imports = ImportRunner(transaction=runtime.transaction, store=store)
        stack.push_async_callback(runtime.imports.aclose)
        await runtime.imports.start_recovery()
        await queue_waiting_documents(runtime)  # before the lifespan starts the parser
        linear_import_wiring.add_linear_importer(runtime, stack)  # LINEAR S4
        if settings.graph_build is None:
            # Build knowledge answers 503 graph_build_unavailable until one of these is set (all three are needed).
            log_event(logger, WARNING, "api.graph_build.disabled", missing=list(GRAPH_BUILD_SWITCHES))
        else:
            _add_runners(runtime, settings.graph_build, settings.gap or GapSettings(), stack)
        runtime.cleanups.append(stack.pop_all().aclose)
    return runtime


async def queue_waiting_documents(runtime: Runtime) -> None:
    """Queue the waiting documents whose bytes are stored but whose job was never written (the api stopped between
    the document and its ``enqueue``: uploads, Box and Dropbox imports, the re-reads of a source removal). A failure is
    logged by class and never stops the start."""

    queued = 0
    with Contained() as queue:
        async with runtime.session_factory() as session, session.begin():
            queued = await parse_jobs.enqueue_waiting(session)
    if queue.failed:
        log_event(logger, WARNING, "api.parse.waiting_queue_failed", error_type=queue.error_type)
    else:
        log_event(logger, INFO, "api.parse.waiting_queued", count=queued)


async def queue_parse(runtime: Runtime, project_id: uuid.UUID, document_id: uuid.UUID) -> bool:
    """Queue the document's parse (``db.parse_jobs``; the parser child works it off) in its own transaction; ``False``
    when its job exists already (queued or running). A failure to queue raises."""

    async with runtime.transaction() as session:
        return await parse_jobs.enqueue(session, project_id, document_id)


async def project_name(session_factory: Any, project_id: str) -> str | None:
    """The project's name for the gap notice; ``None`` when the project is gone."""

    async with session_factory() as session:
        project = await session.get(Project, uuid.UUID(project_id))
    return None if project is None else project.name


def _add_jira(runtime: Runtime, jira: JiraModeSettings, settings: RoleSettings, stack: AsyncExitStack) -> None:
    """The Jira sync runner: of the one Atlassian account (``token``) or of the users' connections (``oauth``, which
    wins when both are set). It does not need the graph build; ``public_url`` is the gap cards' rule (``PUBLIC_URL``
    of the MCP settings, none without them). Startup recovery runs in the background."""

    log_event(logger, INFO, "api.jira.mode", mode=jira.mode)
    if isinstance(jira, AtlassianOAuthSettings):
        gateway, connections = None, AtlassianConnections(jira, transaction=runtime.transaction)
    else:
        gateway, connections = HttpJiraGateway(jira.site_url, jira.email, jira.api_token), None
    runtime.jira = JiraSyncRunner(
        gateway,
        transaction=runtime.transaction,
        store=runtime.graph_store,
        public_url=settings.mcp.public_url if settings.mcp else None,
        site_url=jira.site_url,
        connections=connections,
    )
    stack.push_async_callback(runtime.jira.aclose)
    runtime.jira.start_recovery()


def _add_runners(runtime: Runtime, graph_build: GraphBuildSettings, gap: GapSettings, stack: AsyncExitStack) -> None:
    """The graph build, gap and plan runners of the runtime. The gap runner (``GAP_ENABLED``) hears of every returned
    build and the plan runner waits for its runs; its relational ports use the runtime's transactions, and it applies
    answers through update builds of the graph build runner (``BuildRequests``)."""

    if gap.enabled:
        slack = runtime.settings.slack_notice
        notice = None if slack is None else GapNotice(slack, functools.partial(project_name, runtime.session_factory))
        runtime.gaps = GapRunner(
            graph_build, gap, store=runtime.graph_store, transaction=runtime.transaction, notice=notice
        )
        stack.push_async_callback(runtime.gaps.aclose)
    else:
        log_event(logger, WARNING, "api.gap.disabled")
    runtime.graph_builds = GraphBuildRunner(
        graph_build,
        store=runtime.graph_store,
        session_factory=runtime.session_factory,
        gaps=runtime.gaps,
    )
    if runtime.gaps is not None:  # answers are applied by update builds of this runner
        runtime.gaps.use_builds(runtime.graph_builds)
        runtime.gaps.start_recovery()  # applies a restart left behind (their update builds)
        _add_jira_gaps(runtime, stack)
        linear_gaps_wiring.add_linear_gaps(runtime, stack)  # LINEAR S5
    destinations = PlanDestinations()
    if runtime.jira is not None:
        destinations.register(runtime.jira)
    if runtime.github is not None:
        runtime.github_projects = GitHubProjectsRunner(
            runtime.github, transaction=runtime.transaction, graph_store=runtime.graph_store
        )
        stack.push_async_callback(runtime.github_projects.aclose)
        runtime.github_projects.start_recovery()
        destinations.register(runtime.github_projects)
    linear_plan_wiring.add_linear_plan(runtime, destinations, stack)  # LINEAR S3
    if runtime.notion is not None:
        runtime.notion_plan = NotionPlanRunner(
            runtime.notion, transaction=runtime.transaction, graph_store=runtime.graph_store
        )
        stack.push_async_callback(runtime.notion_plan.aclose)
        runtime.notion_plan.start_recovery()
        destinations.register(runtime.notion_plan)
    runtime.plan_destinations = destinations  # the plan runner's one hook: a destination is added here
    runtime.plans = GraphPlanRunner(graph_build, store=runtime.graph_store, gaps=runtime.gaps, jira=destinations)
    # Pushed last, so they run first: plan runs, builds and then gap runs stop before the store and engine close.
    stack.push_async_callback(runtime.graph_builds.aclose)
    stack.push_async_callback(runtime.plans.aclose)


def _add_jira_gaps(runtime: Runtime, stack: AsyncExitStack) -> None:
    """The Jira gap channel: a gap-run notice that posts the open questions as sub-tasks and a poller that reads the
    answers back. It acts as the member the project's Atlassian is connected by, so it needs the users' connections."""

    if runtime.jira is None or runtime.jira.connections is None or runtime.gaps is None:
        return
    store = runtime.graph_store
    poster = JiraGapPoster(
        runtime,
        project_name=functools.partial(project_name, runtime.session_factory),
        load_plan=lambda project_id: load_plan(as_executor(store), project_id),
    )
    runtime.jira_gaps = JiraGaps(runtime, poster, JiraGapPoller(runtime))
    runtime.gaps.add_notice(runtime.jira_gaps)
    runtime.jira_gaps.start()
    stack.push_async_callback(runtime.jira_gaps.aclose)
