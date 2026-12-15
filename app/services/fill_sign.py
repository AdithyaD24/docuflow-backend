"""Fill & sign and global search (spec §16 Phase 8).

* **Forms:** the worker reads AcroForm widgets into `form_fields` for every version. Filled
  values live per document (`form_values`, keyed by field name), so they survive new versions
  and are written into the file only on export (and baked in when flattening). Reading needs
  `document.read`; filling needs `document.sign` (the "Fill & Sign" tools, editor and up).
* **Signatures:** a person's saved signatures are small vector data (drawn strokes or typed
  name). Placing one creates a `signature` annotation that *copies* the strokes, so deleting a
  saved signature never changes signed documents. Uploaded images are not accepted yet: they
  would need their own scan-and-re-encode pipeline before being stamped into PDFs (D-064).
* **Search:** names (trigram + substring) and page text (FTS with snippets) of documents the
  person can open, filtered in SQL.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.db.uuid7 import uuid7
from app.models import Document, FormField, FormValue, Signature, User
from app.models.enums import DocumentStatus, SignatureKind
from app.permissions import Action, authorize
from app.permissions.resolver import load_document_grants, load_workspace_grants
from app.realtime.events import doc_channel
from app.repositories.documents import DocumentRepository
from app.repositories.fill_sign import (
    MATCH_END,
    MATCH_START,
    FormRepository,
    NameHit,
    SearchRepository,
    SignatureRepository,
)
from app.repositories.sql import SqlUnitOfWork
from app.services.gateways import EventPublisher

MAX_SIGNATURES = 20
MAX_TEXT_VALUE = 10_000


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class Form:
    document: Document
    fields: list[FormField]
    values: list[FormValue]


class FormsService:
    def __init__(
        self,
        *,
        forms: FormRepository,
        documents: DocumentRepository,
        uow: SqlUnitOfWork,
        events: EventPublisher,
    ) -> None:
        self.forms = forms
        self.documents = documents
        self.uow = uow
        self.events = events

    async def _document(self, actor: User, document_id: uuid.UUID, *actions: Action) -> Document:
        grants = await load_document_grants(
            self.forms.session, user_id=actor.id, document_id=document_id
        )
        for action in actions:
            authorize(grants, action, resource="document")
        doc = await self.documents.get(document_id)
        if doc is None or doc.deleted_at is not None:
            raise NotFoundError("Document not found", code="document_not_found")
        return doc

    async def form(self, actor: User, document_id: uuid.UUID) -> Form:
        doc = await self._document(actor, document_id, Action.DOCUMENT_READ)
        return await self.form_of(doc)

    async def form_of(self, doc: Document) -> Form:
        fields = await self.forms.fields(doc.current_version_id) if doc.current_version_id else []
        return Form(doc, fields, await self.forms.values(doc.id))

    async def fill(
        self,
        actor: User,
        document_id: uuid.UUID,
        values: dict[str, str | bool | None],
        *,
        ip: str | None = None,
    ) -> Form:
        doc = await self._document(actor, document_id, Action.DOCUMENT_READ, Action.DOCUMENT_SIGN)
        if doc.status is not DocumentStatus.READY or doc.current_version_id is None:
            raise ConflictError("The document isn't ready yet", code="document_not_ready")
        fields = await self.forms.fields(doc.current_version_id)
        clean = validate_values(fields, values)
        await self.forms.upsert(doc.id, clean, user_id=actor.id, now=_now())
        await self.documents.log(
            action="document.form_filled",
            actor_id=actor.id,
            workspace_id=doc.workspace_id,
            document_id=doc.id,
            ip=ip,
            metadata={"fields": len(clean)},
        )
        await self.uow.commit()
        await self.events.publish(
            [doc_channel(doc.id)],
            "form.updated",
            {"document_id": str(doc.id), "values": clean, "by": str(actor.id)},
        )
        return await self.form_of(doc)


def _problem(widgets: list[FormField], value: str | bool) -> str | None:
    """Why `value` doesn't fit the field (a radio group is several widgets), or None."""
    field = widgets[0]
    kind = field.field_type
    if kind == "checkbox":
        return None if isinstance(value, bool) else "expected true or false"
    if kind == "radio":
        states = {w.export_value for w in widgets if w.export_value}
        return (
            None
            if isinstance(value, str) and value in states
            else (f"expected one of {sorted(states)}")
        )
    if kind == "choice":
        ok = isinstance(value, str) and (not value or value in field.options)
        return None if ok else "not one of the field's options"
    if kind == "text":
        limit = field.max_length or MAX_TEXT_VALUE
        ok = isinstance(value, str) and len(value) <= limit
        return None if ok else f"expected text of at most {limit} characters"
    return "signature fields are signed by placing a signature"


def validate_values(
    fields: list[FormField], values: dict[str, str | bool | None]
) -> dict[str, str | bool | None]:
    """Check each value against the field it names; 422 lists every problem at once."""
    by_name: dict[str, list[FormField]] = {}
    for f in fields:
        by_name.setdefault(f.name, []).append(f)
    errors: list[dict[str, Any]] = []
    clean: dict[str, str | bool | None] = {}
    for name, value in values.items():
        widgets = by_name.get(name)
        if not widgets:
            problem: str | None = "no such field"
        elif widgets[0].read_only:
            problem = "the field is read-only"
        else:
            problem = None if value is None else _problem(widgets, value)
        if problem:
            errors.append({"loc": ["values", name], "msg": problem, "type": "value_error"})
        else:
            clean[name] = value
    if errors:
        raise UnprocessableError("Some form values are invalid", code="invalid_form", errors=errors)
    return clean


# ------------------------------------------------------------------ signatures


class SignatureService:
    def __init__(self, *, repo: SignatureRepository, uow: SqlUnitOfWork) -> None:
        self.repo = repo
        self.uow = uow

    async def list(self, actor: User) -> list[Signature]:
        return await self.repo.list_for(actor.id)

    async def create(self, actor: User, kind: SignatureKind, data: dict[str, Any]) -> Signature:
        if await self.repo.count_for(actor.id) >= MAX_SIGNATURES:
            raise ConflictError(
                f"You can keep up to {MAX_SIGNATURES} signatures; delete one first",
                code="too_many_signatures",
            )
        signature = Signature(id=uuid7(), user_id=actor.id, kind=kind, data=data)
        self.repo.add(signature)
        await self.uow.commit()
        return signature

    async def delete(self, actor: User, signature_id: uuid.UUID) -> None:
        signature = await self.repo.get(signature_id)
        # Someone else's signature is reported as missing: ids don't reveal anything.
        if signature is None or signature.user_id != actor.id:
            raise NotFoundError("Signature not found", code="signature_not_found")
        await self.repo.delete(signature)
        await self.uow.commit()


# ------------------------------------------------------------------ search


@dataclass(frozen=True, slots=True)
class Snippet:
    text: str
    highlights: list[tuple[int, int]]


def parse_snippet(marked: str) -> Snippet:
    """Turn ts_headline's sentinel-marked text into plain text plus [start, end) offsets."""
    out: list[str] = []
    highlights: list[tuple[int, int]] = []
    start: int | None = None
    length = 0
    for ch in marked:
        if ch == MATCH_START:
            start = length
        elif ch == MATCH_END:
            if start is not None and length > start:
                highlights.append((start, length))
            start = None
        else:
            out.append(ch)
            length += 1
    return Snippet(" ".join("".join(out).split("\n")), highlights)


@dataclass(frozen=True, slots=True)
class PageResult:
    document_id: uuid.UUID
    document_name: str
    page_number: int
    snippet: Snippet


@dataclass(frozen=True, slots=True)
class SearchResults:
    documents: list[NameHit]
    pages: list[PageResult]


class SearchService:
    def __init__(self, *, repo: SearchRepository) -> None:
        self.repo = repo

    async def search(
        self,
        actor: User,
        q: str,
        *,
        workspace_id: uuid.UUID | None = None,
        limit: int = 20,
    ) -> SearchResults:
        query = " ".join(q.split())
        if workspace_id is not None:
            grants = await load_workspace_grants(
                self.repo.session, user_id=actor.id, workspace_id=workspace_id
            )
            authorize(grants, Action.WORKSPACE_READ, resource="workspace")
        now = _now()
        names = await self.repo.names(
            actor.id, query, now=now, workspace_id=workspace_id, limit=limit
        )
        pages = await self.repo.pages(
            actor.id, query, now=now, workspace_id=workspace_id, limit=limit
        )
        return SearchResults(
            documents=names,
            pages=[
                PageResult(
                    p.document_id, p.document_name, p.page_index + 1, parse_snippet(p.snippet)
                )
                for p in pages
            ],
        )
