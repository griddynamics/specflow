"""Parse jobs: the queue of the parser in PostgreSQL.

Adds, on top of revision 0016_pending_originals, the table parse_jobs: one row per document whose parse is open (its
id is the primary key and a foreign key to documents that is deleted with the document), the number of attempts
started, the lease of the running attempt (``leased_until``, NULL while the job waits), the pages done and total of the
running attempt and when the job was queued. The index on (leased_until, created_at) serves the claim, which takes the
oldest job that is not leased. ``db.parse_jobs`` reads and writes the table; the parser process (``specflow worker``)
claims a job, extends its lease while it parses and deletes the row when the parse ends. Only the app role uses the
table (no row-level security, no grant to the agent role).

The revision queues nothing: revision 0016 failed every document that was not parsed, so no document waits for a parse.

Locks: the first online statement of upgrade() and downgrade() is ``SET LOCAL lock_timeout = '10s'``. The foreign key
takes a lock on ``documents``; if a lock is not granted in time the statement fails and the WHOLE transaction (one per
run) is rolled back, so nothing is half applied; the next start of the api retries the revision.

downgrade() returns to the 0016_pending_originals schema: it DROPS the table parse_jobs, so every queued and running
parse is lost and its document stays in ``processing`` until it reads Failed (stale).

Revision ID: 0017_parse_jobs
Revises: 0016_pending_originals
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from db.migration_helpers import set_lock_timeout

# revision identifiers, used by Alembic.
revision: str = "0017_parse_jobs"
down_revision: str | Sequence[str] | None = "0016_pending_originals"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UUID = postgresql.UUID(as_uuid=True)
JOBS = "parse_jobs"
LOCK_TIMEOUT = "0003_lock_timeout.sql"


def read_migration_sql(name: str) -> str:
    """One statement of ``migrations/sql/<name>``, on one line."""

    text = (Path(__file__).resolve().parent.parent / "sql" / name).read_text(encoding="utf-8")
    return " ".join(text.split()).replace("( ", "(").replace(" )", ")")


def upgrade() -> None:
    """Upgrade schema: the table parse_jobs and its claim index."""

    set_lock_timeout(read_migration_sql(LOCK_TIMEOUT))
    op.create_table(
        JOBS,
        sa.Column("document_id", UUID, nullable=False),
        sa.Column("project_id", UUID, nullable=False),
        sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("leased_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("pages_done", sa.Integer(), nullable=True),
        sa.Column("pages_total", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["document_id"], ["documents.id"], name=f"fk_{JOBS}_document_id_documents", ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("document_id", name=f"pk_{JOBS}"),
    )
    op.create_index(f"ix_{JOBS}_leased_until_created_at", JOBS, ["leased_until", "created_at"])


def downgrade() -> None:
    """Downgrade schema to 0016_pending_originals; every queued and running parse is lost."""

    set_lock_timeout(read_migration_sql(LOCK_TIMEOUT))
    op.drop_index(f"ix_{JOBS}_leased_until_created_at", table_name=JOBS)
    op.drop_table(JOBS)
