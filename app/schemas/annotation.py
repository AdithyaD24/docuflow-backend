"""Annotation, comment-thread and XFDF shapes (spec §6, §7; Phase 4).

Geometry is stored in PDF user space: points, origin bottom-left, y up, **unrotated** (the
page's own coordinate system, the same one PDF annotation objects and XFDF use). The viewer
applies zoom and page rotation when it draws, so stored positions never depend on either.

Every annotation type has one geometry shape, validated here and normalized (rects ordered
x0 < x1, y0 < y1) before it is stored:

| type | geometry |
|---|---|
| highlight, underline, strikeout, redaction | `{"rects": [[x0, y0, x1, y1], ...]}` (per line) |
| note, freetext, rectangle, ellipse, stamp | `{"rect": [x0, y0, x1, y1]}` |
| signature | `{"rect": [...], "strokes": [[[u, v], ...], ...]}` (drawn) or `{"rect": [...]}` |

Drawn signature strokes use u, v in 0..1 of the rect (v from the top), so a signature keeps its
shape when the box is resized. A typed signature has only the rect and its name in `content`.
| ink | `{"paths": [[[x, y], ...], ...]}` (one list of points per stroke) |
| line, arrow | `{"start": [x, y], "end": [x, y]}` |
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)

from app.core.errors import UnprocessableError
from app.models import Annotation, Comment, CommentThread, User
from app.models.enums import AnnotationType
from app.schemas.common import APIModel

# Generous sanity bound: PDF pages are at most 14 400 pt wide, but user space can be offset.
MAX_COORD = 100_000.0
MAX_RECTS = 500
MAX_PATHS = 200
MAX_POINTS_PER_PATH = 5_000
MAX_POINTS_TOTAL = 20_000
MAX_CONTENT = 20_000
MAX_COMMENT = 10_000

Coord = Annotated[float, Field(ge=-MAX_COORD, le=MAX_COORD, allow_inf_nan=False)]
Point = tuple[Coord, Coord]
Rect = tuple[Coord, Coord, Coord, Coord]
HexColor = Annotated[str, StringConstraints(pattern=r"^#[0-9a-fA-F]{6}$")]

TEXT_MARKUP = frozenset(
    {
        AnnotationType.HIGHLIGHT,
        AnnotationType.UNDERLINE,
        AnnotationType.STRIKEOUT,
        AnnotationType.REDACTION,
    }
)
BOXED = frozenset(
    {
        AnnotationType.NOTE,
        AnnotationType.FREETEXT,
        AnnotationType.RECTANGLE,
        AnnotationType.ELLIPSE,
        AnnotationType.STAMP,
    }
)
LINEAR = frozenset({AnnotationType.LINE, AnnotationType.ARROW})


def _ordered(rect: Rect) -> Rect:
    x0, y0, x1, y1 = rect
    return (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RectsGeometry(_Strict):
    rects: list[Rect] = Field(min_length=1, max_length=MAX_RECTS)

    @field_validator("rects")
    @classmethod
    def _order(cls, v: list[Rect]) -> list[Rect]:
        return [_ordered(r) for r in v]


class BoxGeometry(_Strict):
    rect: Rect

    @field_validator("rect")
    @classmethod
    def _order(cls, v: Rect) -> Rect:
        return _ordered(v)


class InkGeometry(_Strict):
    paths: list[Annotated[list[Point], Field(min_length=1, max_length=MAX_POINTS_PER_PATH)]] = (
        Field(min_length=1, max_length=MAX_PATHS)
    )

    @field_validator("paths")
    @classmethod
    def _total(cls, v: list[list[Point]]) -> list[list[Point]]:
        if sum(len(p) for p in v) > MAX_POINTS_TOTAL:
            raise ValueError(f"at most {MAX_POINTS_TOTAL} points in all")
        return v


Unit = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]
Stroke = Annotated[list[tuple[Unit, Unit]], Field(min_length=1, max_length=MAX_POINTS_PER_PATH)]


class SignatureGeometry(BoxGeometry):
    """A placed signature carries its own strokes, so deleting the saved one changes nothing."""

    strokes: list[Stroke] | None = Field(None, max_length=MAX_PATHS)

    @field_validator("strokes")
    @classmethod
    def _total(
        cls, v: list[list[tuple[float, float]]] | None
    ) -> list[list[tuple[float, float]]] | None:
        if v is not None and sum(len(p) for p in v) > MAX_POINTS_TOTAL:
            raise ValueError(f"at most {MAX_POINTS_TOTAL} points in all")
        return v


class LineGeometry(_Strict):
    start: Point
    end: Point


Geometry = RectsGeometry | BoxGeometry | SignatureGeometry | InkGeometry | LineGeometry


def geometry_model(kind: AnnotationType) -> type[Geometry]:
    if kind in TEXT_MARKUP:
        return RectsGeometry
    if kind in BOXED:
        return BoxGeometry
    if kind is AnnotationType.SIGNATURE:
        return SignatureGeometry
    if kind is AnnotationType.INK:
        return InkGeometry
    return LineGeometry


def _errors(exc: ValidationError, prefix: str) -> list[dict[str, Any]]:
    return [
        {"loc": [prefix, *err["loc"]], "msg": err["msg"], "type": err["type"]}
        for err in exc.errors()
    ]


def validate_geometry(kind: AnnotationType, raw: object) -> dict[str, Any]:
    """Normalized geometry for `kind`, or a 422 that names the offending field."""
    try:
        model = geometry_model(kind).model_validate(raw)
    except ValidationError as exc:
        raise UnprocessableError(
            f"Invalid geometry for a {kind.value} annotation",
            code="invalid_geometry",
            errors=_errors(exc, "geometry"),
        ) from exc
    return model.model_dump(mode="json", exclude_none=True)


class AnnotationStyle(_Strict):
    color: HexColor | None = Field(None, description="Stroke / highlight color")
    fill_color: HexColor | None = None
    opacity: float | None = Field(None, ge=0, le=1)
    stroke_width: float | None = Field(None, ge=0, le=72, description="Points")
    font_size: float | None = Field(None, ge=4, le=144, description="Points (free text)")
    icon: Annotated[str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,39}$")] | None = (
        Field(None, description="Note icon or stamp name")
    )


def validate_style(raw: object) -> dict[str, Any] | None:
    if raw is None:
        return None
    try:
        style = AnnotationStyle.model_validate(raw)
    except ValidationError as exc:
        raise UnprocessableError(
            "Invalid annotation style", code="invalid_style", errors=_errors(exc, "style")
        ) from exc
    return style.model_dump(mode="json", exclude_none=True) or None


# ------------------------------------------------------------------ annotations


class AnnotationCreate(APIModel):
    id: uuid.UUID | None = Field(
        None,
        description="Optional client-generated id. Retrying a create with the same id returns "
        "the annotation that was created (optimistic UI, safe retries).",
    )
    page_index: int = Field(ge=0, description="0-based page index in the current version")
    type: AnnotationType
    geometry: dict[str, Any] = Field(description="Shape depends on `type`; see the module docs")
    style: AnnotationStyle | None = None
    content: str | None = Field(None, max_length=MAX_CONTENT)

    @model_validator(mode="after")
    def _geometry_matches_type(self) -> AnnotationCreate:
        try:
            self.geometry = validate_geometry(self.type, self.geometry)
        except UnprocessableError as exc:
            where = "; ".join(
                f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors[:5]
            )
            raise ValueError(
                f"invalid geometry for a {self.type.value} annotation ({where})"
            ) from exc
        return self


class AnnotationUpdate(APIModel):
    """Partial update; send only what changed. `null` clears `style` or `content`."""

    geometry: dict[str, Any] | None = None
    style: AnnotationStyle | None = None
    content: str | None = Field(None, max_length=MAX_CONTENT)


class AuthorOut(APIModel):
    id: uuid.UUID
    name: str


class AnnotationOut(APIModel):
    id: uuid.UUID
    document_id: uuid.UUID
    version_id: uuid.UUID
    page_index: int
    type: AnnotationType
    geometry: dict[str, Any]
    style: dict[str, Any] | None
    content: str | None
    rev: int
    author: AuthorOut
    created_at: datetime
    updated_at: datetime
    deleted_at: datetime | None = Field(
        None, description="Set only on tombstones returned by `?since=` resyncs"
    )

    @classmethod
    def build(cls, a: Annotation, author: User | None) -> AnnotationOut:
        return cls(
            id=a.id,
            document_id=a.document_id,
            version_id=a.version_id,
            page_index=a.page_index,
            type=a.type,
            geometry=a.geometry,
            style=a.style,
            content=a.content,
            rev=a.rev,
            author=AuthorOut(id=a.user_id, name=author.name if author else "Deleted user"),
            created_at=a.created_at,
            updated_at=a.updated_at,
            deleted_at=a.deleted_at,
        )


class AnnotationList(APIModel):
    items: list[AnnotationOut]
    synced_at: datetime = Field(
        description="Pass back as `since` to fetch only what changed after this response"
    )


class ImportSkipped(APIModel):
    element: str
    page: int | None = None
    reason: str


class ImportResult(APIModel):
    imported: int
    skipped: list[ImportSkipped] = Field(description="At most 100 entries are listed")
    skipped_count: int


# ------------------------------------------------------------------ comments

CommentBody = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_COMMENT)
]


class ThreadCreate(APIModel):
    annotation_id: uuid.UUID | None = Field(
        None, description="Anchor the thread to an annotation (its page is used)"
    )
    page_index: int | None = Field(None, ge=0, description="Page-level thread when no annotation")
    body: CommentBody = Field(
        description="First comment. Mention people as `@[Name](user:<uuid>)`."
    )


class CommentCreate(APIModel):
    body: CommentBody = Field(description="Mention people as `@[Name](user:<uuid>)`.")


class CommentUpdate(APIModel):
    body: CommentBody


class CommentOut(APIModel):
    id: uuid.UUID
    thread_id: uuid.UUID
    author: AuthorOut
    body: str = Field(description="Empty for deleted comments")
    mentions: list[uuid.UUID]
    created_at: datetime
    edited_at: datetime | None
    deleted: bool

    @classmethod
    def build(cls, c: Comment, author: User | None) -> CommentOut:
        deleted = c.deleted_at is not None
        return cls(
            id=c.id,
            thread_id=c.thread_id,
            author=AuthorOut(id=c.user_id, name=author.name if author else "Deleted user"),
            body="" if deleted else c.body,
            mentions=[] if deleted else list(c.mentions),
            created_at=c.created_at,
            edited_at=c.edited_at,
            deleted=deleted,
        )


class ThreadOut(APIModel):
    id: uuid.UUID
    document_id: uuid.UUID
    annotation_id: uuid.UUID | None
    page_index: int | None
    resolved_at: datetime | None
    resolved_by: uuid.UUID | None
    created_at: datetime
    comments: list[CommentOut]

    @classmethod
    def build(cls, t: CommentThread, comments: list[CommentOut]) -> ThreadOut:
        return cls(
            id=t.id,
            document_id=t.document_id,
            annotation_id=t.annotation_id,
            page_index=t.page_index,
            resolved_at=t.resolved_at,
            resolved_by=t.resolved_by,
            created_at=t.created_at,
            comments=comments,
        )


class MentionableOut(APIModel):
    id: uuid.UUID
    name: str
    email: str


ThreadStatus = Literal["open", "resolved", "all"]
