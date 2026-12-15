"""Request bodies for page operations, restore and export (spec §7). Page numbers are 1-based."""

from __future__ import annotations

import uuid
from typing import Annotated

from pydantic import Field, StringConstraints, field_validator

from app.schemas.common import APIModel

PageNumber = Annotated[int, Field(ge=1, le=100_000)]
PageList = Annotated[list[PageNumber], Field(min_length=1, max_length=10_000)]
RangeText = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=2000, pattern=r"^[\d\s,\-]+$"
    ),
]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]


def _plain_name(v: str | None) -> str | None:
    if v is not None and (any(c in v for c in "/\\\x00") or any(ord(c) < 32 for c in v)):
        raise ValueError("must not contain slashes or control characters")
    return v


class RotatePages(APIModel):
    pages: PageList
    degrees: int = Field(description="Clockwise: 90, 180, 270 (or -90, …)")


class ReorderPages(APIModel):
    order: PageList = Field(description="Every page number once, in the new order")


class DeletePages(APIModel):
    pages: PageList


class OrganizeEntry(APIModel):
    page: PageNumber = Field(description="Page of the current version")
    rotate: int = Field(0, description="Extra clockwise rotation, a multiple of 90")


class OrganizePages(APIModel):
    """The organize grid's result: the pages to keep, in order, with rotations (one job)."""

    pages: list[OrganizeEntry] = Field(min_length=1, max_length=10_000)


class ExtractPages(APIModel):
    pages: PageList
    name: Name | None = Field(None, description="Name of the new document")

    _name = field_validator("name")(_plain_name)


class InsertPages(APIModel):
    source_document_id: uuid.UUID
    after_page: int = Field(ge=0, description="Insert after this page; 0 = at the start")
    source_pages: RangeText | None = Field(None, description="e.g. '1-3,5'; default all")


class SplitDocument(APIModel):
    ranges: list[RangeText] | None = Field(None, max_length=100, examples=[["1-3", "4-10"]])
    every_n: int | None = Field(None, ge=1)


class MergeDocuments(APIModel):
    document_ids: list[uuid.UUID] = Field(min_length=1, max_length=20)
    name: Name
    page_ranges: list[RangeText | None] | None = Field(
        None, description="Per document, in the same order; null = all pages"
    )
    folder_id: uuid.UUID | None = None

    _name = field_validator("name")(_plain_name)


class ExportRequest(APIModel):
    flatten: bool = Field(False, description="Burn annotations into the page content")
    version: int | None = Field(None, ge=1, description="Default: the current version")
    password: str | None = Field(
        None,
        min_length=6,
        max_length=128,
        description="Encrypt the file (AES-256); needed to open it. Never stored.",
    )


class RedactRequest(APIModel):
    purge_history: bool = Field(
        True,
        description="Delete earlier versions and exports, which still hold the removed content "
        "(needs owner rights)",
    )


class ExportDownloadOut(APIModel):
    url: str
    file_name: str
    expires_in: int


class OcrRequest(APIModel):
    language: str = Field(
        "eng",
        pattern=r"^[a-z]{3}(_[a-z]{3,4})?(\+[a-z]{3}(_[a-z]{3,4})?){0,4}$",
        description="Tesseract language codes joined with `+`, e.g. `eng` or `eng+deu`",
    )
