from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import Field, StringConstraints, field_validator

from app.models import Document, DocumentPage, DocumentVersion, Folder, ProcessingJob
from app.models.enums import DocumentStatus, JobStatus, JobType
from app.permissions import Level
from app.schemas.common import APIModel

DocName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
FolderName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
PermissionName = Literal["viewer", "commenter", "editor", "owner"]


def _no_path_chars(v: str) -> str:
    if any(c in v for c in "/\\\x00") or any(ord(c) < 32 for c in v):
        raise ValueError("must not contain slashes or control characters")
    return v


def permission_name(level: Level) -> PermissionName:
    return {
        Level.VIEWER: "viewer",
        Level.COMMENTER: "commenter",
        Level.EDITOR: "editor",
    }.get(level, "owner")  # type: ignore[return-value]


# ------------------------------------------------------------------ uploads


class UploadCreate(APIModel):
    workspace_id: uuid.UUID
    folder_id: uuid.UUID | None = None
    name: DocName
    size_bytes: int = Field(gt=0, description="Exact file size; verified on completion")
    content_type: str = Field(default="application/pdf", max_length=100)

    _name = field_validator("name")(_no_path_chars)


class UploadPart(APIModel):
    part_number: int
    url: str


class UploadPlanOut(APIModel):
    document_id: uuid.UUID
    method: Literal["PUT", "MULTIPART"]
    expires_in: int
    url: str | None = Field(None, description="PUT target when method is PUT")
    headers: dict[str, str] = Field(default_factory=dict, description="Headers to send with PUT")
    upload_id: str | None = None
    part_size: int | None = None
    parts: list[UploadPart] = Field(default_factory=list)


class CompletedPart(APIModel):
    part_number: int = Field(ge=1, le=10_000)
    etag: str = Field(min_length=1, max_length=200)


class UploadComplete(APIModel):
    upload_id: str | None = Field(None, max_length=1024)
    parts: list[CompletedPart] | None = Field(None, max_length=10_000)


# ------------------------------------------------------------------ documents


class DocumentOut(APIModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    folder_id: uuid.UUID | None
    owner_id: uuid.UUID
    name: str
    status: DocumentStatus
    page_count: int | None
    size_bytes: int | None
    is_scanned: bool
    current_version_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime
    deleted_at: datetime | None

    @classmethod
    def from_doc(cls, d: Document) -> DocumentOut:
        return cls.model_validate(d)


class VersionOut(APIModel):
    id: uuid.UUID
    version_number: int
    size_bytes: int | None
    page_count: int | None
    sha256: str | None
    change_summary: str | None
    created_by: uuid.UUID
    created_at: datetime

    @classmethod
    def from_version(cls, v: DocumentVersion) -> VersionOut:
        return cls.model_validate(v)


class PageOut(APIModel):
    page_index: int = Field(description="0-based")
    width_pt: float
    height_pt: float
    rotation: int
    thumbnail_url: str | None

    @classmethod
    def from_page(cls, p: DocumentPage, thumbnail_url: str | None) -> PageOut:
        return cls(
            page_index=p.page_index,
            width_pt=p.width_pt,
            height_pt=p.height_pt,
            rotation=p.rotation,
            thumbnail_url=thumbnail_url,
        )


class DocumentDetailOut(DocumentOut):
    my_permission: PermissionName
    current_version: VersionOut | None
    pages: list[PageOut]


class DocumentUpdate(APIModel):
    name: DocName | None = None
    folder_id: uuid.UUID | None = Field(None, description="null moves to the workspace root")

    _name = field_validator("name")(lambda v: _no_path_chars(v) if v is not None else v)


class ViewSourceOut(APIModel):
    url: str = Field(description="Presigned inline GET; supports HTTP Range requests")
    expires_in: int
    version_number: int
    size_bytes: int | None


class DownloadOut(APIModel):
    url: str
    file_name: str
    expires_in: int
    version_number: int


# ------------------------------------------------------------------ folders


class FolderCreate(APIModel):
    workspace_id: uuid.UUID
    parent_id: uuid.UUID | None = None
    name: FolderName

    _name = field_validator("name")(_no_path_chars)


class FolderUpdate(APIModel):
    name: FolderName | None = None
    parent_id: uuid.UUID | None = Field(None, description="null moves to the workspace root")

    _name = field_validator("name")(lambda v: _no_path_chars(v) if v is not None else v)


class FolderOut(APIModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    parent_id: uuid.UUID | None
    name: str
    created_by: uuid.UUID
    created_at: datetime

    @classmethod
    def from_folder(cls, f: Folder) -> FolderOut:
        return cls.model_validate(f)


# ------------------------------------------------------------------ jobs


class JobOut(APIModel):
    id: uuid.UUID
    job_type: JobType
    status: JobStatus
    progress: int
    document_id: uuid.UUID | None
    result: dict[str, Any] | None
    error: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None

    @classmethod
    def from_job(cls, j: ProcessingJob) -> JobOut:
        out = cls.model_validate(j)
        if out.result:  # storage keys stay internal (exports are fetched via /download)
            out.result = {k: v for k, v in out.result.items() if not k.endswith("_key")}
        return out
