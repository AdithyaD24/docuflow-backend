"""AI request/response shapes (spec §7 "AI", §10)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from app.models import AIConversation, AIMessage
from app.schemas.common import APIModel

FIELD_NAME = r"^[A-Za-z][A-Za-z0-9 _\-]{0,63}$"


class AIStatusOut(APIModel):
    enabled: bool = Field(description="False: AI is off or unconfigured; the UI hides it")
    model: str | None
    embeddings: bool = Field(description="Semantic retrieval on top of full-text ranking")
    tokens_used: int = Field(description="Tokens used by you this month")
    tokens_limit: int


class SummaryRequest(BaseModel):
    length: Literal["short", "detailed"] = "short"


class ExtractField(BaseModel):
    field: str = Field(pattern=FIELD_NAME, description="Name of the value, e.g. 'invoice total'")
    description: str = Field(default="", max_length=300)


class ExtractRequest(BaseModel):
    fields: list[ExtractField] = Field(min_length=1, max_length=20)

    @field_validator("fields")
    @classmethod
    def _unique(cls, v: list[ExtractField]) -> list[ExtractField]:
        names = [f.field.strip().lower() for f in v]
        if len(set(names)) != len(names):
            raise ValueError("Field names must be unique")
        return v


class AIJobAccepted(APIModel):
    job_id: str
    cached: bool = Field(description="An identical request for this version was reused")


class ConversationCreate(BaseModel):
    title: str | None = Field(default=None, max_length=255)


class ConversationOut(APIModel):
    id: uuid.UUID
    document_id: uuid.UUID
    title: str | None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def of(cls, c: AIConversation) -> ConversationOut:
        return cls.model_validate(c)


class CitationOut(APIModel):
    page: int = Field(description="1-based page number")
    chunk_id: str
    snippet: str
    spans: list[list[int]] = Field(
        default_factory=list, description="[start, end) ranges of the answer this supports"
    )


class MessageOut(APIModel):
    id: uuid.UUID
    role: Literal["user", "assistant"]
    content: str
    citations: list[CitationOut]
    model: str | None
    tokens_in: int | None
    tokens_out: int | None
    created_at: datetime

    @classmethod
    def of(cls, m: AIMessage) -> MessageOut:
        raw: list[Any] = m.citations or []
        return cls(
            id=m.id,
            role="user" if m.role.value == "user" else "assistant",
            content=m.content,
            citations=[CitationOut.model_validate(c) for c in raw if isinstance(c, dict)],
            model=m.model,
            tokens_in=m.tokens_in,
            tokens_out=m.tokens_out,
            created_at=m.created_at,
        )


class MessageCreate(BaseModel):
    content: str = Field(min_length=1, max_length=4000)

    @field_validator("content")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("Ask a question")
        return v.strip()
