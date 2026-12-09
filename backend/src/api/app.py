"""``create_app(settings)``: lifespan, routers, error handlers."""

from __future__ import annotations

import asyncio
import functools
import time
from collections.abc import AsyncIterator, MutableMapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI

from api import workflows
from api.batch_files import start_parse_or_mark_failed
from api.contained import Contained
from api.drive_import.runner import DriveImportRunner
from api.errors import install_error_handlers, required
from api.request_id import SpecflowApi
from api.routers import (
    agent,
    agent_gaps,
    agent_jira,
    agent_linear,
    agent_spec,
    agent_stories,
    agent_writes,
    atlassian,
    box,
    connections,
    dropbox,
    gaps,
    github,
    github_projects,
    graph_build,
    health,
    integrations,
    jira,
    jira_gaps,
    linear,
    linear_gaps,
    linear_plan,
    linear_webhook,
    me,
    members,
    notion,
    notion_plan,
    plan,
    projects,
    repositories,
    slack,
    source_batches,
    source_box,
    source_confluence,
    source_drawio,
    source_dropbox,
    source_jira_epic,
    source_linear,
    source_notion,
    source_removal,
    sources,
    users,
)
from api.runtime import DriveTimeoutError, Runtime, RuntimeFactory, build_runtime
from api.slack.app import start_slack
from auth.dependencies import AGENT_VERIFIER_STATE_ATTR, VERIFIER_STATE_ATTR
from auth.jwks import JwksCache
from auth.verifiers import build_verifier
from drive.gateway import DriveError
from drive.importer import DriveImporter
from drive.reasons import Reason
from drive.select import build_drive_gateway
from logger.logger import ERROR, INFO, WARNING, get_logger, log_event
from settings import RoleSettings

logger = get_logger("api.app")

PRIME_TIMEOUT_SECONDS = 5.0
DRIVE_IMPORT_THREADS = 4  # the blocking Drive calls and conversions of the imports (not the requests' Drive pool)
UNTRACED_PATHS = frozenset({"/healthz", "/readyz"})


def untraced(scope: MutableMapping[str, Any]) -> bool:
    """FastAPI telemetry ``exclude`` hook: probes make no HTTP spans (no Langfuse noise).

    Every other request keeps its HTTP span.
    """

    return scope.get("path") in UNTRACED_PATHS


async def prime_storage(runtime: Runtime) -> None:
    """Warm the storage client once so the first ``/readyz`` is not a cold start.

    Best effort and bounded: it never fails or delays the startup beyond the timeout.
    """

    with Contained() as prime:  # any failure, including TimeoutError and a missing store
        await asyncio.wait_for(runtime.store.check(), PRIME_TIMEOUT_SECONDS)
    if prime.failed:
        log_event(
            logger,
            WARNING,
            "api.startup.storage_prime_failed",
            error_type=prime.error_type,
        )
    else:
        log_event(logger, INFO, "api.startup.storage_primed")


DRIVE_IDENTITY_TIMEOUT_SECONDS = 5.0


async def select_drive(runtime: Runtime, app_env: str) -> None:
    """Pick the Drive gateway by ``APP_ENV`` and log mode and email (NFR-PORT-0002, NFR-MAIN-0001).

    A fake inside Kubernetes refuses the start (``ConfigurationError``). The
    email is best effort: an unreadable identity is logged, never fatal.
    """

    if runtime.drive is None:
        runtime.drive = build_drive_gateway(app_env)
    email: str | None = None
    reason: str | None = None
    with Contained() as read:
        try:
            email = await runtime.drive_call(
                runtime.drive.identity,
                by=time.monotonic() + DRIVE_IDENTITY_TIMEOUT_SECONDS,
                identity=True,
            )
        except DriveTimeoutError:
            reason = Reason.TOO_SLOW.value
        except DriveError as error:
            reason = error.reason.value
    if read.failed:
        reason = Reason.UNKNOWN_ERROR.value
    log_event(
        logger,
        INFO if email else WARNING,
        "drive.gateway.selected",
        mode=runtime.drive.mode,
        email=email,
        role="api",
        reason=reason,
    )


async def start_drive_imports(runtime: Runtime, app_env: str) -> None:
    """The Drive import runner (``Runtime.drive_imports``) on a gateway of its own in the ``worker`` role (the fake
    fails the listing of ``fake-import-fails`` in that role only), then its recovery of the imports a stopped process
    left. A runtime that already has one (a test's) keeps it. Closed with the runtime, before the engine and the
    store."""

    if runtime.drive_imports is not None:
        return
    pool = ThreadPoolExecutor(DRIVE_IMPORT_THREADS, "drive-import")
    runtime.cleanups.append(functools.partial(asyncio.to_thread, pool.shutdown, wait=False))
    drive = build_drive_gateway(app_env, role="worker")
    importer = DriveImporter(runtime.session_factory, runtime.store, drive, pool)
    runner = DriveImportRunner(
        importer, functools.partial(workflows.start_parse, runtime), transaction=runtime.transaction
    )
    runtime.drive_imports = runner
    runtime.cleanups.append(runner.aclose)
    await runner.start_recovery()


def create_app(settings: RoleSettings, *, runtime_factory: RuntimeFactory = build_runtime) -> FastAPI:
    """Build the app; no connection is opened until the lifespan starts.

    CORS is not enabled: the browser only talks to the BFF (C18).
    """

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        auth = required(settings.auth, "the api role requires auth settings")
        try:
            # One key cache for both verifiers; without an issuer build_verifier refuses the start.
            jwks = JwksCache(auth.jwks_url, issuer=auth.issuer) if auth.issuer else None
            setattr(app.state, VERIFIER_STATE_ATTR, build_verifier(auth, jwks=jwks))
            if settings.mcp is not None:  # the agent routes' own verifier, with the MCP policy, on the same keys
                agent_verifier = build_verifier(
                    auth, jwks=jwks, audience=settings.mcp.audience, client_ids=settings.mcp.client_ids
                )
                setattr(app.state, AGENT_VERIFIER_STATE_ATTR, agent_verifier)
            app.state.runtime = await runtime_factory(settings)
            try:
                await select_drive(app.state.runtime, settings.app.app_env)
                await start_drive_imports(app.state.runtime, settings.app.app_env)
            except BaseException:
                await app.state.runtime.aclose()  # do not leak the open resources
                raise
        except Exception as error:
            log_event(
                logger,
                ERROR,
                "api.startup.failed",
                error_type=type(error).__name__,
                exc_info=True,
            )
            raise
        await prime_storage(app.state.runtime)
        imports = getattr(app.state.runtime, "imports", None)
        if imports is not None:  # the importers that store binary originals (Box, Dropbox) start the parse through this
            imports.use_parse_starter(functools.partial(start_parse_or_mark_failed, app.state.runtime, None))
        await start_slack(
            app.state.runtime, settings.slack_app, settings.graph_build.state_dir if settings.graph_build else None
        )
        parser = app.state.runtime.parser
        if parser is not None:  # last: nothing after it can fail the start; /readyz does not depend on it
            await parser.start()
        log_event(logger, INFO, "api.startup.completed", port=settings.app.api_port)
        try:
            yield
        finally:
            if parser is not None:  # first: the parser stops before the database it works on closes
                await parser.aclose()
            await app.state.runtime.aclose()
            log_event(logger, INFO, "api.shutdown.completed")

    local = settings.app.app_env == "local"
    app = SpecflowApi(
        title="specflow",
        lifespan=lifespan,
        docs_url="/docs" if local else None,
        redoc_url=None,
        openapi_url="/openapi.json" if local else None,
        telemetry={"exclude": untraced},
    )
    install_error_handlers(app)
    app.include_router(health.router)
    for router in (
        me.router,
        connections.router,
        agent.router,
        agent_spec.router,
        agent_stories.router,
        agent_writes.router,
        agent_gaps.router,
        agent_jira.router,
        agent_linear.router,
        projects.router,
        members.router,
        jira.router,
        jira_gaps.router,
        github_projects.router,
        linear_plan.router,
        linear_gaps.router,
        integrations.router,
        atlassian.router,
        github.router,
        linear.router,
        linear_webhook.router,
        box.router,
        dropbox.router,
        notion.router,
        notion_plan.router,
        repositories.router,
        users.router,
        graph_build.router,
        plan.router,
        gaps.router,
        sources.router,
        source_batches.router,
        source_confluence.router,
        source_jira_epic.router,
        source_linear.router,
        source_box.router,
        source_dropbox.router,
        source_notion.router,
        source_drawio.router,
        source_removal.router,
        slack.router,
    ):
        app.include_router(router, prefix="/api/v1")
    return app
