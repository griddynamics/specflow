"""Worker registration of the ``agents`` queue (``temporal.registry`` contract): the GitHub clone check.

``GithubSnapshotWorkflow`` (docs/github/clone.md) is the one workflow of the queue. One app-role engine, the object
store on it and one ``GitHubConnections`` per process (none when GitHub is not configured: every check then ends
``github_auth_failed``); all lazy, and ``close`` releases them. The queue opens no Neo4j driver.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncEngine

from db.github import connection_store, session_transaction
from db.session import build_engine, build_session_factory
from github.connections import GitHubConnections
from settings import GitHubSettings, RoleSettings
from storage import ObjectStore
from storage.postgres import PostgresObjectStore
from temporal.github.activities import GitHubSnapshotActivities, SessionSnapshotRows
from temporal.github.workflows import GithubSnapshotWorkflow
from temporal.registry import Registration


def build_registration(
    app_engine: AsyncEngine,
    store: ObjectStore,
    github: GitHubSettings | None = None,
) -> Registration:
    """The registration over ready parts (tests pass their own)."""

    app_sessions = build_session_factory(app_engine)
    connections: GitHubConnections | None = None
    if github is not None:
        connections = GitHubConnections(github, store=connection_store(session_transaction(app_sessions)))
    snapshots = GitHubSnapshotActivities(SessionSnapshotRows(app_sessions), store, connections)

    async def close() -> None:
        try:
            if connections is not None:
                await connections.aclose()
        finally:
            await app_engine.dispose()
            store_close = getattr(store, "close", None)
            if store_close is not None:
                await store_close()

    return Registration(workflows=[GithubSnapshotWorkflow], activities=list(snapshots.activities), close=close)


def register(settings: RoleSettings) -> Registration:
    """Lazy engine, built once per process from the worker settings."""

    engine = build_engine(settings.database)
    return build_registration(engine, PostgresObjectStore(engine), settings.github)
