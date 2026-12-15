"""Domain enums, stored as native PostgreSQL ENUM types (values, not member names)."""

from __future__ import annotations

from enum import StrEnum

from sqlalchemy import Enum as SAEnum


def pg_enum(enum_cls: type[StrEnum], name: str) -> SAEnum:
    return SAEnum(
        enum_cls,
        name=name,
        values_callable=lambda e: [m.value for m in e],
        validate_strings=True,
    )


class WorkspaceRole(StrEnum):
    OWNER = "owner"
    ADMIN = "admin"
    EDITOR = "editor"
    VIEWER = "viewer"


class DocumentStatus(StrEnum):
    UPLOADING = "uploading"
    SCANNING = "scanning"
    PROCESSING = "processing"
    READY = "ready"
    FAILED = "failed"
    QUARANTINED = "quarantined"


class DocumentRole(StrEnum):
    OWNER = "owner"
    EDITOR = "editor"
    COMMENTER = "commenter"
    VIEWER = "viewer"


class ShareLinkRole(StrEnum):
    VIEWER = "viewer"
    COMMENTER = "commenter"


class AnnotationType(StrEnum):
    HIGHLIGHT = "highlight"
    UNDERLINE = "underline"
    STRIKEOUT = "strikeout"
    NOTE = "note"
    FREETEXT = "freetext"
    INK = "ink"
    RECTANGLE = "rectangle"
    ELLIPSE = "ellipse"
    LINE = "line"
    ARROW = "arrow"
    SIGNATURE = "signature"
    STAMP = "stamp"
    REDACTION = "redaction"


class SignatureKind(StrEnum):
    DRAWN = "drawn"
    TYPED = "typed"
    IMAGE = "image"


class JobType(StrEnum):
    INGEST = "ingest"
    THUMBNAIL = "thumbnail"
    EXTRACT_TEXT = "extract_text"
    OCR = "ocr"
    MERGE = "merge"
    SPLIT = "split"
    ROTATE = "rotate"
    REORDER = "reorder"
    DELETE_PAGES = "delete_pages"
    FLATTEN_EXPORT = "flatten_export"
    COMPRESS = "compress"
    ORGANIZE = "organize"
    INSERT_PAGES = "insert_pages"
    EXTRACT_PAGES = "extract_pages"
    RESTORE_VERSION = "restore_version"
    REDACT = "redact"
    AI_INDEX = "ai_index"
    AI_SUMMARIZE = "ai_summarize"
    AI_EXTRACT = "ai_extract"
    AI_REDACTION = "ai_redaction"  # PII → redaction suggestions


VERSION_JOB_TYPES = frozenset(
    {
        JobType.ROTATE,
        JobType.REORDER,
        JobType.DELETE_PAGES,
        JobType.ORGANIZE,
        JobType.INSERT_PAGES,
        JobType.COMPRESS,
        JobType.RESTORE_VERSION,
        JobType.REDACT,
        JobType.OCR,
    }
)
"""Jobs that produce a new version of their document; one at a time per document."""


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def is_terminal(self) -> bool:
        return self in {JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.CANCELLED}


class AIMessageRole(StrEnum):
    USER = "user"
    ASSISTANT = "assistant"
