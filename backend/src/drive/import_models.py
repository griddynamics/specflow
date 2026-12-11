"""Inputs and results of the steps of a Drive import (INT-GDUI-0004).

Everything here is an id or a fixed code: never a file name, folder name, link or Google text.
"""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

#: ``pdf`` and ``document`` (Office, HTML, Markdown, CSV) are both files the parser reads.
ItemKind = Literal["pdf", "document", "google", "stored"]


DRIVE_EXCLUDE_MAX = 1000  # = api.schemas.DRIVE_FILES_LIST_MAX (asserted in the tests)


class DriveImportInput(BaseModel):
    project_id: UUID
    connection_id: UUID
    #: Drive file ids chosen not to import; the listing drops them (an id, never a name).
    exclude: list[str] = Field(default_factory=list, max_length=DRIVE_EXCLUDE_MAX)


class ListResult(BaseModel):
    #: ``listed`` go on; ``stop`` end quietly (connection gone or not open); ``failed`` already recorded.
    outcome: Literal["listed", "stop", "failed"]
    files: int = 0


class BatchRequest(BaseModel):
    project_id: UUID
    connection_id: UUID


class BatchItem(BaseModel):
    item_id: UUID
    kind: ItemKind


class BatchResult(BaseModel):
    #: Pending files read; 0 = the import is done. Row-only files are finished here.
    pending: int = 0
    stop: bool = False
    items: list[BatchItem] = Field(default_factory=list)


class ImportItemInput(BaseModel):
    project_id: UUID
    connection_id: UUID
    item_id: UUID
    kind: ItemKind


class ImportItemResult(BaseModel):
    #: ``done`` the file is finished; ``parse`` the runner starts the parse, waits for it, then finishes the file;
    #: ``wait`` the file links to a document another flow still parses: wait for its final status.
    action: Literal["done", "parse", "wait"]
    document_id: UUID | None = None


class FinishItemInput(BaseModel):
    project_id: UUID
    connection_id: UUID
    item_id: UUID
    state: Literal["processed", "error"]
    document_id: UUID | None = None
    reason: str | None = Field(default=None, max_length=40)
    step: str | None = Field(default=None, max_length=20)


class WaitDocumentInput(BaseModel):
    project_id: UUID
    document_id: UUID


class WaitDocumentResult(BaseModel):
    #: ``parsed``, ``failed`` or ``timeout`` (still not final after the parse limit).
    status: Literal["parsed", "failed", "timeout"]


class CompleteInput(BaseModel):
    project_id: UUID
    connection_id: UUID
    started_epoch: float | None = None


class FailImportInput(BaseModel):
    project_id: UUID
    connection_id: UUID
    reason: str = Field(default="unknown_error", max_length=40)
