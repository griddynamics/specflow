"""Tier 2: row-level security, grants and constraints (AC-3.3, AC-3.4, AC-3.6).

On a migrated scratch database (see specflow_db_live_support), the reads of the session test agent role
``specflow_agent_test_<hex8>`` run through ``read_as_role``: the role has no login. Since revision 0020 the role has no
policy and no grant, row-level security stays enabled, and the application role (the owner) is not subject to it.
``SPECFLOW_TEST_POSTGRES=1``.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from db.models import Document, Project, ProjectMember, User
from db.session import build_engine, build_session_factory
from settings import DatabaseSettings
from specflow_db_live_support import AgentRole, query_column, read_as_role
from specflow_live import requires_live

pytestmark = requires_live("POSTGRES")


@dataclass(frozen=True)
class Seed:
    project_a: uuid.UUID
    project_b: uuid.UUID
    doc_a: uuid.UUID
    doc_b: uuid.UUID


def sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def document(project_id: uuid.UUID, label: str, **extra: object) -> Document:
    return Document(
        project_id=project_id,
        content_hash=sha(label),
        original_filename=f"{label}.pdf",
        media_type="application/pdf",
        size_bytes=10,
        origin="upload",
        markdown=f"markdown of {label}",
        **extra,
    )


@pytest_asyncio.fixture
async def app_factory(
    migrated_database: DatabaseSettings,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = build_engine(migrated_database)
    try:
        yield build_session_factory(engine)
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def seed(app_factory: async_sessionmaker[AsyncSession]) -> Seed:
    async with app_factory() as session, session.begin():
        user = User(actor_id="human:seed", display_name="Seed", email="seed@example.com")
        session.add(user)
        await session.flush()
        projects = [Project(name=name, created_by=user.id) for name in ("A", "B")]
        session.add_all(projects)
        await session.flush()
        session.add_all(ProjectMember(project_id=p.id, user_id=user.id, role="owner") for p in projects)
        docs = [document(projects[0].id, "alpha"), document(projects[1].id, "bravo")]
        session.add_all(docs)
    return Seed(projects[0].id, projects[1].id, docs[0].id, docs[1].id)


async def assert_denied(db: DatabaseSettings, role: AgentRole, pid: uuid.UUID, statement: str) -> None:
    with pytest.raises(DBAPIError) as caught:
        await read_as_role(db, role.name, statement, project_id=pid)
    assert "permission denied" in str(caught.value.orig)


# AC-3.3 ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT id FROM projects",
        "SELECT project_id FROM project_members",
        "SELECT id FROM users",
        "SELECT id FROM documents",
        "SELECT markdown FROM documents",
        "SELECT * FROM documents",
        "INSERT INTO documents (id) VALUES (gen_random_uuid())",
        "UPDATE documents SET status = 'failed'",
        "UPDATE documents SET markdown = 'x'",
        "DELETE FROM documents",
    ],
)
async def test_the_agent_role_is_denied_everything(
    migrated_database: DatabaseSettings, agent_role: AgentRole, seed: Seed, statement: str
) -> None:
    await assert_denied(migrated_database, agent_role, seed.project_a, statement)


async def test_a_grant_alone_shows_the_agent_role_no_row_of_any_project(
    migrated_database: DatabaseSettings,
    agent_role: AgentRole,
    app_factory: async_sessionmaker[AsyncSession],
    seed: Seed,
) -> None:
    """Row-level security stays on with no policy: even a role given SELECT reads nothing, in any scope."""

    async with app_factory() as session, session.begin():  # the scratch database is the test's own
        await session.execute(text(f'GRANT SELECT ON documents, projects TO "{agent_role.name}"'))
    for scope in (seed.project_a, seed.project_b, None):
        for read in ("SELECT id FROM documents", "SELECT id FROM projects"):
            assert await read_as_role(migrated_database, agent_role.name, read, project_id=scope) == []


def test_row_level_security_stays_enabled_and_no_policy_or_grant_is_left(
    migrated_database: DatabaseSettings, agent_role: AgentRole
) -> None:
    flags = query_column(
        migrated_database,
        "SELECT relname || ' ' || relrowsecurity::text || ' ' || relforcerowsecurity::text FROM pg_class "
        "WHERE relname IN ('projects', 'project_members', 'documents', 'connections', 'connection_items', "
        "'project_invites') ORDER BY 1",
    )
    assert flags == [
        "connection_items true false",
        "connections true false",
        "documents true false",
        "project_invites true false",
        "project_members true false",
        "projects true false",
    ]
    assert query_column(migrated_database, "SELECT count(*) FROM pg_policies WHERE schemaname = 'public'") == [0]
    grants = query_column(
        migrated_database,
        "SELECT grantee FROM information_schema.column_privileges WHERE table_schema = 'public' "
        "UNION SELECT grantee FROM information_schema.table_privileges WHERE table_schema = 'public'",
    )
    assert agent_role.name not in grants


async def test_the_test_role_has_the_required_flags(
    app_factory: async_sessionmaker[AsyncSession], agent_role: AgentRole
) -> None:
    async with app_factory() as session:
        row = (
            await session.execute(
                text(
                    "SELECT rolcanlogin, rolbypassrls, rolsuper, rolcreatedb, rolcreaterole "
                    "FROM pg_roles WHERE rolname = :n"
                ),
                {"n": agent_role.name},
            )
        ).one()
    assert tuple(row) == (False, False, False, False, False)  # no login: nothing connects as it


# AC-3.4 ------------------------------------------------------------------------


async def test_the_app_role_is_not_affected_by_rls(app_factory: async_sessionmaker[AsyncSession], seed: Seed) -> None:
    async with app_factory() as session, session.begin():
        ids = set((await session.scalars(text("SELECT id FROM documents"))).all())
        markdowns = (await session.scalars(text("SELECT markdown FROM documents"))).all()
        updated = await session.execute(text("UPDATE documents SET error = NULL"))
        projects = (await session.scalars(text("SELECT id FROM projects"))).all()

    assert ids == {seed.doc_a, seed.doc_b}
    assert sorted(markdowns) == ["markdown of alpha", "markdown of bravo"]
    assert updated.rowcount == 2
    assert len(projects) == 2


# AC-3.6 ------------------------------------------------------------------------


async def insert_fails(factory: async_sessionmaker[AsyncSession], item: Document) -> IntegrityError:
    with pytest.raises(IntegrityError) as caught:
        async with factory() as session, session.begin():
            session.add(item)
    return caught.value


async def test_the_same_content_twice_in_one_project_is_rejected(
    app_factory: async_sessionmaker[AsyncSession], seed: Seed
) -> None:
    error = await insert_fails(app_factory, document(seed.project_a, "alpha"))
    assert "uq_documents_project_id_content_hash" in str(error.orig)

    # The same content in another project is fine.
    async with app_factory() as session, session.begin():
        session.add(document(seed.project_b, "alpha"))


@pytest.mark.parametrize(
    ("field", "value", "constraint"),
    [
        ("status", "done", "ck_documents_status"),
        ("content_hash", "A" * 64, "ck_documents_content_hash_sha256"),
    ],
)
async def test_check_constraints_reject_unknown_values(
    app_factory: async_sessionmaker[AsyncSession],
    seed: Seed,
    field: str,
    value: str,
    constraint: str,
) -> None:
    item = document(seed.project_a, f"check-{field}")
    setattr(item, field, value)

    error = await insert_fails(app_factory, item)

    assert constraint in str(error.orig)


async def test_new_documents_default_to_uploaded_and_version_1(
    app_factory: async_sessionmaker[AsyncSession], seed: Seed
) -> None:
    async with app_factory() as session:
        row = await session.get(Document, seed.doc_a)
        assert row is not None
        assert (row.status, row.version) == ("uploaded", 1)
