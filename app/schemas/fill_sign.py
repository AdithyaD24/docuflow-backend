"""Forms, saved signatures and global search (Phase 8)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import Field, StringConstraints, model_validator

from app.models import FormField, Signature
from app.schemas.common import APIModel
from app.schemas.document import DocumentOut

FieldValue = str | bool | None
Unit = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]
Stroke = Annotated[list[tuple[Unit, Unit]], Field(min_length=1, max_length=2_000)]


class FormFieldOut(APIModel):
    name: str
    type: Literal["text", "checkbox", "radio", "choice", "signature"]
    page_index: int
    rect: tuple[float, float, float, float] = Field(
        description="PDF user space, like annotation geometry"
    )
    options: list[str]
    export_value: str | None = Field(None, description="Checkbox / radio value when selected")
    default_value: FieldValue = Field(None, description="Value stored in the file itself")
    read_only: bool
    required: bool
    multiline: bool
    max_length: int | None

    @classmethod
    def of(cls, f: FormField) -> FormFieldOut:
        return cls(
            name=f.name,
            type=f.field_type,  # type: ignore[arg-type]
            page_index=f.page_index,
            rect=tuple(f.rect),  # type: ignore[arg-type]
            options=list(f.options or []),
            export_value=f.export_value,
            default_value=f.default_value,
            read_only=f.read_only,
            required=f.required,
            multiline=f.multiline,
            max_length=f.max_length,
        )


class FormOut(APIModel):
    document_id: uuid.UUID
    fields: list[FormFieldOut]
    values: dict[str, FieldValue] = Field(
        description="Saved values by field name; written into the PDF on export"
    )


class FormFill(APIModel):
    values: dict[Annotated[str, StringConstraints(max_length=255)], FieldValue] = Field(
        max_length=2_000,
        description="Field name → value (text/choice: string, checkbox: bool, radio: the "
        "chosen `export_value`, null clears)",
    )


class SignatureCreate(APIModel):
    kind: Literal["drawn", "typed"]
    strokes: list[Stroke] | None = Field(
        None,
        max_length=200,
        description="Drawn: strokes in 0..1 of the signature box (v from the top)",
    )
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)] | (
        None
    ) = Field(None, description="Typed: the name as written")
    aspect_ratio: float = Field(3.0, ge=0.5, le=20, description="Width / height of the box")

    @model_validator(mode="after")
    def _shape(self) -> SignatureCreate:
        if self.kind == "drawn" and not self.strokes:
            raise ValueError("a drawn signature needs strokes")
        if self.kind == "typed" and not self.text:
            raise ValueError("a typed signature needs text")
        if sum(len(s) for s in self.strokes or []) > 20_000:
            raise ValueError("at most 20000 points in all")
        return self

    def data(self) -> dict[str, Any]:
        if self.kind == "drawn":
            return {"strokes": self.strokes, "aspect_ratio": self.aspect_ratio}
        return {"text": self.text, "aspect_ratio": self.aspect_ratio}


class SignatureOut(APIModel):
    id: uuid.UUID
    kind: Literal["drawn", "typed", "image"]
    strokes: list[list[tuple[float, float]]] | None
    text: str | None
    aspect_ratio: float
    created_at: datetime

    @classmethod
    def of(cls, s: Signature) -> SignatureOut:
        data = s.data or {}
        return cls(
            id=s.id,
            kind=s.kind.value,
            strokes=data.get("strokes"),
            text=data.get("text"),
            aspect_ratio=float(data.get("aspect_ratio") or 3.0),
            created_at=s.created_at,
        )


class DocumentHit(DocumentOut):
    score: float = Field(description="Name similarity, 0..1")


class PageHitOut(APIModel):
    document_id: uuid.UUID
    document_name: str
    page_number: int = Field(description="1-based")
    snippet: str = Field(description="Plain text around the matches")
    highlights: list[tuple[int, int]] = Field(
        description="[start, end) character offsets of matches in `snippet`"
    )


class SearchOut(APIModel):
    query: str
    documents: list[DocumentHit]
    pages: list[PageHitOut]
