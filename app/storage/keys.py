"""Object-key builders (spec §11): never put user-supplied filenames in keys."""

from __future__ import annotations

import uuid

from app.db.uuid7 import uuid7


def _ws(workspace_id: uuid.UUID) -> str:
    return f"ws/{workspace_id}"


def upload_key(workspace_id: uuid.UUID, document_id: uuid.UUID) -> str:
    """Landing key for a raw upload, before ingest produces version 1."""
    return f"{_ws(workspace_id)}/uploads/{document_id}/{uuid7()}.pdf"


def version_key(workspace_id: uuid.UUID, document_id: uuid.UUID, version_number: int) -> str:
    if version_number < 1:
        raise ValueError("version_number must be >= 1")
    return f"{_ws(workspace_id)}/docs/{document_id}/v/{version_number}/{uuid7()}.pdf"


def thumbnail_key(
    workspace_id: uuid.UUID, document_id: uuid.UUID, version_number: int, page_index: int
) -> str:
    return f"{_ws(workspace_id)}/docs/{document_id}/v/{version_number}/thumbs/{page_index}.webp"


def export_key(workspace_id: uuid.UUID, document_id: uuid.UUID, job_id: uuid.UUID) -> str:
    return f"{_ws(workspace_id)}/exports/{document_id}/{job_id}.pdf"


def signature_key(user_id: uuid.UUID) -> str:
    return f"users/{user_id}/signatures/{uuid7()}.png"
