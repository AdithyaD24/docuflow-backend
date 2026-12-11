"""Shared API shapes (spec §7)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class APIModel(BaseModel):
    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class Page[T](APIModel):
    """Cursor pagination envelope: `{items, next_cursor}`."""

    items: list[T]
    next_cursor: str | None = None


class JobAccepted(APIModel):
    """Body of every `202 Accepted` response that starts a background job."""

    job_id: str


class Problem(APIModel):
    """RFC 7807 problem+json (documented in OpenAPI for error responses)."""

    type: str
    title: str
    status: int
    code: str
    detail: str | None = None
    instance: str | None = None
    errors: list[dict[str, Any]] = Field(default_factory=list)
