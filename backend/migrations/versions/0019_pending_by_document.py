"""Pending originals by document: a waiting file is keyed by its document's id; ``documents.original_key`` goes.

A document has at most one file waiting for its parse, so on top of revision 0018_drop_unused_columns the key of
``pending_originals`` and ``pending_original_chunks`` becomes the document id (``document_id``, uuid) instead of the
object key text ``projects/{project_id}/documents/{id}/original.<ext>``, and ``documents.original_key`` is dropped:
the parse finds the file by the document's id. The foreign key of the chunks to their header is re-created with ``ON
UPDATE CASCADE`` (an upload that reads a failed document again moves its file to that document's id) and stays
``ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED``. There is no foreign key to ``documents``: a file is stored before
its document row is inserted.

Rows that wait at the upgrade are carried over: a file gets the id of the document whose ``original_key`` names it.
A file no document names (an upload that died before its document row, a leftover of a failed delete) is DELETED:
nothing would ever read it, and the sweep of stored files deletes such files anyway. The chunks keep their bytes: only
their key column is rewritten.

Locks: the first online statement of upgrade() and downgrade() is ``SET LOCAL lock_timeout = '10s'``. The statements
take ACCESS EXCLUSIVE locks on ``documents``, ``pending_originals`` and ``pending_original_chunks``; if a lock is not
granted in time the statement fails and the WHOLE transaction (one per run) is rolled back, so nothing is half applied;
the next start of the api retries the revision. Stop every api replica of the previous release first: it still writes
``documents.original_key``.

downgrade() returns to the 0018_drop_unused_columns schema: ``documents.original_key`` is filled for every document
with the key the previous release would have written (``projects/{project_id}/documents/{id}/original.<ext>``, the
extension of the media type, ``original.json`` for a converted answer, ``original`` for a type with none) and each
waiting file gets the key of its document; a waiting file without a document row is DELETED. Filling the column
rewrites EVERY row of ``documents`` under the ACCESS EXCLUSIVE lock of the revision: on a large installation the
downgrade takes time in proportion to the table (the upgrade drops the column without a rewrite).

Revision ID: 0019_pending_by_document
Revises: 0018_drop_unused_columns
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from db.migration_helpers import set_lock_timeout

# revision identifiers, used by Alembic.
revision: str = "0019_pending_by_document"
down_revision: str | Sequence[str] | None = "0018_drop_unused_columns"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UUID = postgresql.UUID(as_uuid=True)
ORIGINALS = "pending_originals"
CHUNKS = "pending_original_chunks"
FOREIGN_KEY = f"fk_{CHUNKS}_key_{ORIGINALS}"
NEW_FOREIGN_KEY = f"fk_{CHUNKS}_document_id_{ORIGINALS}"
LOCK_TIMEOUT = "0003_lock_timeout.sql"
#: The extension of each media type in the key the previous release wrote (``storage.keys.document_original``).
EXTENSIONS = {
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "text/html": ".html",
    "text/markdown": ".md",
    "text/csv": ".csv",
    "application/vnd.jgraph.mxfile": ".drawio",
    "application/vnd.graphico.drawio-svg": ".drawio.svg",
    "application/vnd.graphico.drawio-png": ".drawio.png",
    "application/json": ".json",
}


def _tables() -> tuple[sa.TableClause, sa.TableClause, sa.TableClause]:
    """``documents``, ``pending_originals`` and ``pending_original_chunks`` with the columns this revision moves."""

    documents = sa.table(
        "documents",
        sa.column("id", UUID),
        sa.column("project_id", UUID),
        sa.column("media_type", sa.Text()),
        sa.column("original_key", sa.Text()),
    )
    originals = sa.table(ORIGINALS, sa.column("key", sa.Text()), sa.column("document_id", UUID))
    chunks = sa.table(CHUNKS, sa.column("key", sa.Text()), sa.column("document_id", UUID))
    return documents, originals, chunks


def read_migration_sql(name: str) -> str:
    """One statement of ``migrations/sql/<name>``, on one line."""

    text = (Path(__file__).resolve().parent.parent / "sql" / name).read_text(encoding="utf-8")
    return " ".join(text.split()).replace("( ", "(").replace(" )", ")")


def _keys(column: str) -> None:
    """Drop the foreign key and both primary keys, then key both tables by ``column`` again (not null)."""

    op.drop_constraint(op.f(FOREIGN_KEY if column == "document_id" else NEW_FOREIGN_KEY), CHUNKS, type_="foreignkey")
    op.drop_constraint(op.f(f"pk_{CHUNKS}"), CHUNKS, type_="primary")
    op.drop_constraint(op.f(f"pk_{ORIGINALS}"), ORIGINALS, type_="primary")
    old = "key" if column == "document_id" else "document_id"
    op.drop_column(CHUNKS, old)
    op.drop_column(ORIGINALS, old)
    op.alter_column(ORIGINALS, column, nullable=False)
    op.alter_column(CHUNKS, column, nullable=False)
    op.create_primary_key(op.f(f"pk_{ORIGINALS}"), ORIGINALS, [column])
    op.create_primary_key(op.f(f"pk_{CHUNKS}"), CHUNKS, [column, "seq"])


def upgrade() -> None:
    """Upgrade schema: the waiting files are keyed by document id; documents.original_key goes."""

    set_lock_timeout(read_migration_sql(LOCK_TIMEOUT))
    op.add_column(ORIGINALS, sa.Column("document_id", UUID, nullable=True))
    op.add_column(CHUNKS, sa.Column("document_id", UUID, nullable=True))
    documents, originals, chunks = _tables()
    # a file no document names keeps NULL and goes next
    op.execute(
        sa.update(originals).where(documents.c.original_key == originals.c.key).values(document_id=documents.c.id)
    )
    op.execute(sa.delete(originals).where(originals.c.document_id.is_(None)))
    op.execute(sa.update(chunks).where(chunks.c.key == originals.c.key).values(document_id=originals.c.document_id))
    _keys("document_id")
    op.create_foreign_key(
        op.f(NEW_FOREIGN_KEY),
        CHUNKS,
        ORIGINALS,
        ["document_id"],
        ["document_id"],
        ondelete="CASCADE",
        onupdate="CASCADE",
        deferrable=True,
        initially="DEFERRED",
    )
    op.drop_column("documents", "original_key")


def downgrade() -> None:
    """Downgrade schema to 0018_drop_unused_columns: the keys of the previous release come back. Rewrites every
    ``documents`` row (it fills ``original_key``)."""

    set_lock_timeout(read_migration_sql(LOCK_TIMEOUT))
    documents, originals, chunks = _tables()
    key = sa.func.concat(
        "projects/",
        documents.c.project_id,
        "/documents/",
        documents.c.id,
        "/original",
        sa.case(EXTENSIONS, value=documents.c.media_type, else_=""),
    )
    op.add_column("documents", sa.Column("original_key", sa.Text(), nullable=True))
    op.execute(sa.update(documents).values(original_key=key))
    op.alter_column("documents", "original_key", nullable=False)
    op.add_column(ORIGINALS, sa.Column("key", sa.Text(), nullable=True))
    op.add_column(CHUNKS, sa.Column("key", sa.Text(), nullable=True))
    op.execute(
        sa.update(originals).where(documents.c.id == originals.c.document_id).values(key=documents.c.original_key)
    )
    op.execute(sa.delete(originals).where(originals.c.key.is_(None)))
    op.execute(sa.update(chunks).where(chunks.c.document_id == originals.c.document_id).values(key=originals.c.key))
    _keys("key")
    op.create_foreign_key(
        op.f(FOREIGN_KEY),
        CHUNKS,
        ORIGINALS,
        ["key"],
        ["key"],
        ondelete="CASCADE",
        deferrable=True,
        initially="DEFERRED",
    )
