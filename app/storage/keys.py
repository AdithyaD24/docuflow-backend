"""Object-key builders (spec §11): never put user-supplied filenames in keys."""

from __future__ import annotations

import uuid

from app.db.uuid7 import uuid7


def _ws(workspace_id: uuid.UUID) -> str:
    return f"ws/{workspace_id}"


def upload_key(workspace_id: uuid.UUID, document_id: uuid.UUID) -> str:
    """Landing key for the raw upload. Deterministic, so `complete` needs no stored state;
    deleted once ingest has produced version 1."""
    return f"{_ws(workspace_id)}/uploads/{document_id}/original.pdf"


def document_prefix(workspace_id: uuid.UUID, document_id: uuid.UUID) -> str:
    """Everything stored for a document (versions, thumbnails). Used by hard delete."""
    return f"{_ws(workspace_id)}/docs/{document_id}/"


def version_key(
    workspace_id: uuid.UUID,
    document_id: uuid.UUID,
    version_number: int,
    object_id: uuid.UUID | None = None,
) -> str:
    """`object_id` makes the key deterministic (e.g. the job id), so a retried job overwrites
    its own partial upload instead of leaving orphans."""
    if version_number < 1:
        raise ValueError("version_number must be >= 1")
    return (
        f"{document_prefix(workspace_id, document_id)}v/{version_number}/{object_id or uuid7()}.pdf"
    )


def thumbnail_key(
    workspace_id: uuid.UUID, document_id: uuid.UUID, version_number: int, page_index: int
) -> str:
    return f"{document_prefix(workspace_id, document_id)}v/{version_number}/thumbs/{page_index}.png"


def export_prefix(workspace_id: uuid.UUID, document_id: uuid.UUID) -> str:
    return f"{_ws(workspace_id)}/exports/{document_id}/"


def export_key(workspace_id: uuid.UUID, document_id: uuid.UUID, job_id: uuid.UUID) -> str:
    return f"{export_prefix(workspace_id, document_id)}{job_id}.pdf"


def signature_key(user_id: uuid.UUID) -> str:
    return f"users/{user_id}/signatures/{uuid7()}.png"
