from __future__ import annotations

import asyncio
import os
from typing import Any

from alembic import context
from sqlalchemy import URL, make_url, pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

from db.models import Document
from postgres import ssl_argument
from settings import DatabaseSettings

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# No stdlib logging setup here: that is reserved for src/logger.

# MetaData for 'autogenerate' support.
# Importing the models registers every table on the shared Base.metadata.
target_metadata = Document.metadata

DEFAULT_AGENT_USER = "specflow_agent"


def database_url() -> str | URL:
    """Return the database URL for this run.

    Programmatic callers (tests) set ``config.attributes["database_url"]`` to
    a ``str`` or a ``URL``; otherwise it comes from ``DATABASE_*`` through
    ``DatabaseSettings``. alembic.ini never holds a URL or a password. The URL
    needs no TLS settings, so an offline run (which never connects) reads none.
    """

    url: str | URL | None = config.attributes.get("database_url")
    if url is not None:
        return url
    built: URL = DatabaseSettings.from_environment(tls=False).url()
    return built


def connect_args() -> dict[str, Any]:
    """Return the asyncpg connect arguments (TLS) for this run.

    They go with the URL: ``config.attributes["connect_args"]`` (``specflow
    migrate``) when a caller set ``database_url``, otherwise those of
    ``PGSSLMODE`` and ``PGSSLROOTCERT`` through ``DatabaseSettings``. ``ssl``
    is always explicit (default ``prefer``), so asyncpg never reads the
    environment itself.
    """

    if config.attributes.get("database_url") is not None:
        return {"ssl": ssl_argument(None), **(config.attributes.get("connect_args") or {})}
    return DatabaseSettings.from_environment().connect_args()


def agent_user() -> str:
    """Return the agent role name that revisions 0001 to 0014 grant to and 0020 revokes from.

    ``config.attributes["agent_user"]`` (tests) wins, then ``DATABASE_AGENT_USER``,
    then ``specflow_agent``. Only the name is read: nothing connects as the role.
    """

    name = config.attributes.get("agent_user")
    if name:
        return str(name)
    return os.environ.get("DATABASE_AGENT_USER", "").strip() or DEFAULT_AGENT_USER


config.attributes["agent_user"] = agent_user()


def refuse_the_database_user_as_agent(url: str | URL) -> None:
    """Refuse an agent role named like the database user (case-insensitively), before any revision runs: revision
    0020 revokes the agent role's rights on ``documents``, which would lock the application out."""

    user = make_url(url).username or ""
    if str(config.attributes["agent_user"]).strip().lower() == user.strip().lower():
        raise RuntimeError(
            "DATABASE_AGENT_USER must differ from DATABASE_USER: the migrations grant to the agent role and revision "
            "0020 revokes its rights again, which would remove the application's own access."
        )


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    url = database_url()
    refuse_the_database_user_as_agent(url)
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """In this scenario we need to create an Engine
    and associate a connection with the context.

    """

    url = database_url()
    refuse_the_database_user_as_agent(url)
    connectable = create_async_engine(url, poolclass=pool.NullPool, connect_args=connect_args())

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""

    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
