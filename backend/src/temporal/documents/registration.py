"""Worker registration of the ``parse`` queue (``temporal.registry`` contract).

One app-role engine, the object store on it (``storage.postgres``) and one
single-thread parse executor per process; ``close`` releases them.
``SourceCleanupWorkflow`` (sources-ux) runs on this same ``parse`` queue.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from sqlalchemy.ext.asyncio import AsyncEngine

from db.session import build_engine, build_session_factory
from settings import RoleSettings
from storage import ObjectStore
from storage.postgres import PostgresObjectStore
from temporal.cleanup.activities import SourceCleanupActivities
from temporal.cleanup.workflows import SourceCleanupWorkflow
from temporal.documents.activities import ParseActivities
from temporal.documents.workflows import ParseDocumentWorkflow
from temporal.registry import Registration

PARSE_THREAD_PREFIX = "parse-cpu"
#: One thread per executor that must not run two sync activities at once.
SINGLE_THREAD = 1


def build_registration(
    engine: AsyncEngine,
    store: ObjectStore,
    *,
    executor: ThreadPoolExecutor | None = None,
) -> Registration:
    """The registration over ready parts (tests pass fakes)."""

    owned = executor or ThreadPoolExecutor(max_workers=SINGLE_THREAD, thread_name_prefix=PARSE_THREAD_PREFIX)
    sessions = build_session_factory(engine)
    activities = ParseActivities(sessions, store, owned)
    cleanup_activities = SourceCleanupActivities(sessions, store)

    closed = False

    async def close() -> None:
        nonlocal closed
        if closed:
            return
        closed = True
        try:
            await engine.dispose()
        finally:
            owned.shutdown(wait=False)
            store_close = getattr(store, "close", None)  # the in-memory store has none
            if store_close is not None:
                await store_close()

    return Registration(
        workflows=[ParseDocumentWorkflow, SourceCleanupWorkflow],
        activities=[
            activities.parse_document,
            activities.mark_document_failed,
            *cleanup_activities.activities,
        ],
        close=close,
    )


def register(settings: RoleSettings) -> Registration:
    """Lazy engine (no connection yet) and the object store on it, built once per process."""

    engine = build_engine(settings.database)
    return build_registration(engine, PostgresObjectStore(engine))
