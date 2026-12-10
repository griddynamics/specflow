"""Drop the access of the agent role: its row-level-security policies and its grant.

The second PostgreSQL role (``DATABASE_AGENT_USER``, default ``specflow_agent``) served the document summariser, which
is gone: nothing connects as it. On top of revision 0019_pending_by_document this revision drops the policy
``agent_project_scope`` of every project table and revokes the role's grant on ``documents`` (SELECT on six columns,
revision 0001). Row-level security stays ENABLED (and not forced) on every table: the application role owns the tables
and is not subject to it, as before, and any other role now finds no policy and no grant, so it reads nothing.

The revision runs whether or not the role exists: ``DROP POLICY IF EXISTS``, and the ``REVOKE`` only when the role is
there (online; offline output assumes it is and says so). It does NOT drop the role: a role belongs to the cluster, not
to this database. The revisions 0001 to 0014 still grant to the role and create its policies, so the role must exist
when a database is first migrated; it needs no login and no password.

Locks: the first online statement of upgrade() and downgrade() is ``SET LOCAL lock_timeout = '10s'``. Dropping or
creating a policy takes an ACCESS EXCLUSIVE lock on its table; if a lock is not granted in time the statement fails
and the WHOLE transaction (one per run) is rolled back, so nothing is half applied; the next start of the api retries
the revision. No row is read or written.

downgrade() returns to the 0019_pending_by_document schema: the policies and the grant come back as revisions 0001 to
0014 created them. It needs the role (it fails before any change, naming ``DATABASE_AGENT_USER``, when the role is
missing or bypasses row-level security).

Revision ID: 0020_drop_agent_access
Revises: 0019_pending_by_document
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import sqlalchemy as sa
from alembic import context, op

from db.migration_helpers import agent_role, set_lock_timeout

# revision identifiers, used by Alembic.
revision: str = "0020_drop_agent_access"
down_revision: str | Sequence[str] | None = "0019_pending_by_document"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LOCK_TIMEOUT = "0003_lock_timeout.sql"
AGENT_ROLE = "0003_agent_role.sql"
POLICY = "agent_project_scope"
SCOPE = "NULLIF(current_setting('app.project_id', true), '')::uuid"
#: Every table with the policy at revision 0019, and the column that holds its project id.
SCOPED_TABLES = (
    ("projects", "id"),
    ("project_members", "project_id"),
    ("documents", "project_id"),
    ("connections", "project_id"),
    ("connection_items", "project_id"),
    ("project_invites", "project_id"),
    ("gap_option", "project_id"),
    ("corpus_amendment", "project_id"),
    ("gap_run", "project_id"),
    ("gap_seed", "project_id"),
    ("gap_site", "project_id"),
    ("gap_verdict", "project_id"),
    ("gap_section_relevance", "project_id"),
    ("gap_noise_rule", "project_id"),
    ("gap_suppression", "project_id"),
    ("gap_note", "project_id"),
    ("gap_event", "project_id"),
    ("gap_assignment", "project_id"),
    ("jira_targets", "project_id"),
    ("jira_issues", "project_id"),
    ("project_repositories", "project_id"),
    ("project_integrations", "project_id"),
    ("jira_gap_targets", "project_id"),
    ("jira_gap_issues", "project_id"),
    ("github_project_targets", "project_id"),
    ("github_project_items", "project_id"),
    ("linear_targets", "project_id"),
    ("linear_issues", "project_id"),
    ("linear_gap_targets", "project_id"),
    ("linear_gap_issues", "project_id"),
    ("notion_plan_targets", "project_id"),
    ("notion_plan_items", "project_id"),
)
AGENT_DOCUMENT_COLUMNS = ("id", "project_id", "original_filename", "version", "status", "markdown")
ROLE_EXISTS = "SELECT 1 FROM pg_roles WHERE rolname = :role_name"


def read_migration_sql(name: str) -> str:
    """One statement of ``migrations/sql/<name>``, on one line."""

    text = (Path(__file__).resolve().parent.parent / "sql" / name).read_text(encoding="utf-8")
    return " ".join(text.split()).replace("( ", "(").replace(" )", ")")


def _revoke_from_existing_role() -> None:
    """Revoke every privilege of the role on ``documents``, when the role exists."""

    name = context.config.attributes.get("agent_user")
    if not name:
        raise RuntimeError("DATABASE_AGENT_USER is not resolved; run through migrations/env.py")
    if context.is_offline_mode():
        op.get_context().impl.static_output("-- agent role existence check skipped (offline): the REVOKE needs it")
    elif op.get_bind().execute(sa.text(ROLE_EXISTS), {"role_name": name}).first() is None:
        return
    quoted = op.get_context().dialect.identifier_preparer.quote_identifier(str(name))
    op.execute(f"REVOKE ALL ON documents FROM {quoted}")


def upgrade() -> None:
    """Upgrade schema: the agent role loses its policies and its grant; row-level security stays enabled."""

    set_lock_timeout(read_migration_sql(LOCK_TIMEOUT))
    for table, _column in SCOPED_TABLES:
        op.execute(f"DROP POLICY IF EXISTS {POLICY} ON {table}")
    _revoke_from_existing_role()


def downgrade() -> None:
    """Downgrade schema to 0019_pending_by_document: the policies and the grant of the agent role come back."""

    role = agent_role(read_migration_sql(AGENT_ROLE))
    set_lock_timeout(read_migration_sql(LOCK_TIMEOUT))
    for table, column in SCOPED_TABLES:
        op.execute(
            f"CREATE POLICY {POLICY} ON {table} TO {role} USING ({column} = {SCOPE}) WITH CHECK ({column} = {SCOPE})"
        )
    op.execute(f"GRANT SELECT ({', '.join(AGENT_DOCUMENT_COLUMNS)}) ON documents TO {role}")
