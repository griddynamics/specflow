"""Drop the columns of removed features: the summariser, the Markdown object and the repository snapshot.

Removes, on top of revision 0017_parse_jobs, what nothing writes or reads any more:

- ``documents.summarization``, ``summarization_status``, ``summarization_model``, ``summarization_error``,
  ``summarized_at`` and the check ``ck_documents_summarization_status`` (the document summariser is gone);
- ``documents.markdown_key`` (the Markdown is the column ``documents.markdown``; no object holds it);
- ``project_repositories.snapshot_key`` and ``snapshot_bytes`` (a clone check keeps no archive of the tree);
- the value ``storage_failed`` of the check ``ck_project_repositories_failure_code`` (only the archive upload wrote
  it). A repository row that still holds it is set to ``github_clone_failed``, the general failure of a clone check,
  before the check is narrowed: the row stays ``failed`` and the owner checks it again, as after any failed check.

None of the dropped columns is granted to the agent role or named by a row-level-security policy.

Locks: the first online statement of upgrade() and downgrade() is ``SET LOCAL lock_timeout = '10s'``. The statements
take ACCESS EXCLUSIVE locks on ``documents`` and ``project_repositories``; if a lock is not granted in time the
statement fails and the WHOLE transaction (one per run) is rolled back, so nothing is half applied; the next start of
the api retries the revision. Dropping a column rewrites no row.

downgrade() returns to the 0017_parse_jobs schema: the columns come back EMPTY (``summarization_status`` is ``none``
on every row, the others are NULL) and the check allows ``storage_failed`` again; what the dropped columns held is
lost, and the rows moved to ``github_clone_failed`` stay there.

Revision ID: 0018_drop_unused_columns
Revises: 0017_parse_jobs
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import sqlalchemy as sa
from alembic import op

from db.migration_helpers import one_of, set_lock_timeout, swap_check

# revision identifiers, used by Alembic.
revision: str = "0018_drop_unused_columns"
down_revision: str | Sequence[str] | None = "0017_parse_jobs"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DOCUMENTS = "documents"
REPOSITORIES = "project_repositories"
LOCK_TIMEOUT = "0003_lock_timeout.sql"
SUMMARIZATION_CHECK = "ck_documents_summarization_status"
SUMMARIZATION_STATUSES = ("none", "running", "succeeded", "failed")
FAILURE_CHECK = f"ck_{REPOSITORIES}_failure_code"
DROPPED_CODE = "storage_failed"
CLONE_FAILED = "github_clone_failed"
FAILURE_CODES = (
    "github_not_connected",
    "github_reconnect_required",
    "github_repo_not_accessible",
    "github_repo_too_large",
    "github_unreachable",
    "github_auth_failed",
    "github_clone_failed",
    "github_clone_timeout",
)
DOCUMENT_COLUMNS = (
    "markdown_key",
    "summarization",
    "summarization_status",
    "summarization_model",
    "summarization_error",
    "summarized_at",
)
REPOSITORY_COLUMNS = ("snapshot_key", "snapshot_bytes")


def read_migration_sql(name: str) -> str:
    """One statement of ``migrations/sql/<name>``, on one line."""

    text = (Path(__file__).resolve().parent.parent / "sql" / name).read_text(encoding="utf-8")
    return " ".join(text.split()).replace("( ", "(").replace(" )", ")")


def upgrade() -> None:
    """Upgrade schema: the summariser, Markdown object and snapshot columns go; so does storage_failed."""

    set_lock_timeout(read_migration_sql(LOCK_TIMEOUT))
    op.drop_constraint(op.f(SUMMARIZATION_CHECK), DOCUMENTS, type_="check")
    for column in DOCUMENT_COLUMNS:
        op.drop_column(DOCUMENTS, column)
    for column in REPOSITORY_COLUMNS:
        op.drop_column(REPOSITORIES, column)
    repositories = sa.table(REPOSITORIES, sa.column("failure_code", sa.Text()))
    op.execute(
        sa.update(repositories).where(repositories.c.failure_code == DROPPED_CODE).values(failure_code=CLONE_FAILED)
    )
    swap_check(FAILURE_CHECK, REPOSITORIES, "failure_code", FAILURE_CODES)


def downgrade() -> None:
    """Downgrade schema to 0017_parse_jobs: the columns come back empty; storage_failed is allowed again."""

    set_lock_timeout(read_migration_sql(LOCK_TIMEOUT))
    swap_check(FAILURE_CHECK, REPOSITORIES, "failure_code", (*FAILURE_CODES, DROPPED_CODE))
    op.add_column(REPOSITORIES, sa.Column("snapshot_key", sa.Text(), nullable=True))
    op.add_column(REPOSITORIES, sa.Column("snapshot_bytes", sa.BigInteger(), nullable=True))
    op.add_column(DOCUMENTS, sa.Column("markdown_key", sa.Text(), nullable=True))
    op.add_column(DOCUMENTS, sa.Column("summarization", sa.Text(), nullable=True))
    op.add_column(
        DOCUMENTS, sa.Column("summarization_status", sa.Text(), server_default=sa.text("'none'"), nullable=False)
    )
    op.add_column(DOCUMENTS, sa.Column("summarization_model", sa.Text(), nullable=True))
    op.add_column(DOCUMENTS, sa.Column("summarization_error", sa.Text(), nullable=True))
    op.add_column(DOCUMENTS, sa.Column("summarized_at", sa.DateTime(timezone=True), nullable=True))
    op.create_check_constraint(
        op.f(SUMMARIZATION_CHECK), DOCUMENTS, one_of("summarization_status", SUMMARIZATION_STATUSES)
    )
