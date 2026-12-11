"""Pending originals: an uploaded file waits in PostgreSQL until it is parsed.

Adds, on top of revision 0015_drawio_source, the tables pending_originals (one row per stored file: its key, content
type, size and when it was stored; inserted after the file's chunks) and pending_original_chunks (the bytes, in pieces
of 4 MiB in ``seq`` order, deleted with their header by a foreign key that is checked at the commit). They replace the
object-storage bucket: ``storage.postgres.PostgresObjectStore`` writes them, the parse reads and then deletes them.
Keys start with ``projects/{project_id}/``; only the app role uses the tables (no row-level security, no grant to the
agent role).

The bytes of a document still waiting for its parse are in the bucket this release no longer reads, so the upgrade
marks every document in ``uploaded`` or ``processing`` as ``failed`` with the error ``original_not_found`` (what
``db.repositories.mark_failed`` writes): its owner uploads it again.

Locks: the first online statement of upgrade() and downgrade() is ``SET LOCAL lock_timeout = '10s'``. The update takes
row locks on ``documents``; if a lock is not granted in time the statement fails and the WHOLE transaction (one per run)
is rolled back, so nothing is half applied; the next start of the api retries the revision.

downgrade() returns to the 0015_drawio_source schema: it DROPS the two tables (every file still waiting for its parse is
lost) and leaves the failed documents failed.

Revision ID: 0016_pending_originals
Revises: 0015_drawio_source
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import sqlalchemy as sa
from alembic import op

from db.migration_helpers import set_lock_timeout

# revision identifiers, used by Alembic.
revision: str = "0016_pending_originals"
down_revision: str | Sequence[str] | None = "0015_drawio_source"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ORIGINALS = "pending_originals"
CHUNKS = "pending_original_chunks"
LOCK_TIMEOUT = "0003_lock_timeout.sql"
WAITING = ("uploaded", "processing")
LOST = "original_not_found"


def read_migration_sql(name: str) -> str:
    """One statement of ``migrations/sql/<name>``, on one line."""

    text = (Path(__file__).resolve().parent.parent / "sql" / name).read_text(encoding="utf-8")
    return " ".join(text.split()).replace("( ", "(").replace(" )", ")")


def upgrade() -> None:
    """Upgrade schema: the two tables; the documents whose bytes are in the bucket fail."""

    set_lock_timeout(read_migration_sql(LOCK_TIMEOUT))
    op.create_table(
        ORIGINALS,
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("content_type", sa.Text(), nullable=False),
        sa.Column("size", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("key", name=f"pk_{ORIGINALS}"),
    )
    op.create_table(
        CHUNKS,
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("data", sa.LargeBinary(), nullable=False),
        sa.ForeignKeyConstraint(
            ["key"],
            [f"{ORIGINALS}.key"],
            name=f"fk_{CHUNKS}_key_{ORIGINALS}",
            ondelete="CASCADE",
            deferrable=True,
            initially="DEFERRED",
        ),
        sa.PrimaryKeyConstraint("key", "seq", name=f"pk_{CHUNKS}"),
    )
    documents = sa.table(
        "documents",
        sa.column("status", sa.Text()),
        sa.column("error", sa.Text()),
        sa.column("updated_at", sa.DateTime(timezone=True)),
    )
    op.execute(
        sa.update(documents)
        .where(documents.c.status.in_(WAITING))
        .values(status="failed", error=LOST, updated_at=sa.func.now())
    )


def downgrade() -> None:
    """Downgrade schema to 0015_drawio_source; every file still waiting for its parse is lost."""

    set_lock_timeout(read_migration_sql(LOCK_TIMEOUT))
    op.drop_table(CHUNKS)
    op.drop_table(ORIGINALS)
