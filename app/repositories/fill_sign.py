"""Form fields and values, saved signatures, and global search (Phase 8)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Float, and_, func, literal, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.uuid7 import uuid7
from app.models import Document, DocumentPage, FormField, FormValue, Signature
from app.repositories.documents import accessible_documents, escape_like


class FormRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def fields(self, version_id: uuid.UUID) -> list[FormField]:
        rows = await self.session.scalars(
            select(FormField)
            .where(FormField.version_id == version_id)
            .order_by(FormField.page_index, FormField.created_at, FormField.id)
        )
        return list(rows)

    async def values(self, document_id: uuid.UUID) -> list[FormValue]:
        rows = await self.session.scalars(
            select(FormValue).where(FormValue.document_id == document_id).order_by(FormValue.name)
        )
        return list(rows)

    async def upsert(
        self,
        document_id: uuid.UUID,
        values: dict[str, Any],
        *,
        user_id: uuid.UUID,
        now: datetime,
    ) -> None:
        """One statement per save; a concurrent save of the same field is last-writer-wins."""
        if not values:
            return
        rows = [
            {
                "id": uuid7(),
                "document_id": document_id,
                "name": name,
                "value": value,
                "updated_by": user_id,
                "created_at": now,
                "updated_at": now,
            }
            for name, value in values.items()
        ]
        stmt = insert(FormValue).values(rows)
        stmt = stmt.on_conflict_do_update(
            index_elements=[FormValue.document_id, FormValue.name],
            set_={
                "value": stmt.excluded.value,
                "updated_by": stmt.excluded.updated_by,
                "updated_at": stmt.excluded.updated_at,
            },
        )
        await self.session.execute(stmt)


class SignatureRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    def add(self, signature: Signature) -> None:
        self.session.add(signature)

    async def list_for(self, user_id: uuid.UUID) -> list[Signature]:
        rows = await self.session.scalars(
            select(Signature)
            .where(Signature.user_id == user_id)
            .order_by(Signature.created_at.desc(), Signature.id.desc())
        )
        return list(rows)

    async def count_for(self, user_id: uuid.UUID) -> int:
        return int(
            await self.session.scalar(
                select(func.count()).select_from(Signature).where(Signature.user_id == user_id)
            )
            or 0
        )

    async def get(self, signature_id: uuid.UUID) -> Signature | None:
        return await self.session.get(Signature, signature_id)

    async def delete(self, signature: Signature) -> None:
        await self.session.delete(signature)


@dataclass(frozen=True, slots=True)
class NameHit:
    document: Document
    score: float


@dataclass(frozen=True, slots=True)
class PageHit:
    document_id: uuid.UUID
    document_name: str
    page_index: int
    snippet: str
    rank: float


# Control characters can't occur in extracted text (it's cleaned) and survive ts_headline, so
# they mark matches without any HTML: the API turns them into offsets.
MATCH_START = "\x02"
MATCH_END = "\x03"
HEADLINE_OPTIONS = (
    f"StartSel={MATCH_START}, StopSel={MATCH_END}, MaxWords=24, MinWords=10, "
    "ShortWord=2, MaxFragments=2, FragmentDelimiter= … "
)


class SearchRepository:
    """Permission filtering happens in SQL (`accessible_documents`), never afterwards (§13)."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    def _visible(self, user_id: uuid.UUID, now: datetime, workspace_id: uuid.UUID | None) -> Any:
        conditions = [accessible_documents(user_id, now), Document.deleted_at.is_(None)]
        if workspace_id is not None:
            conditions.append(Document.workspace_id == workspace_id)
        return and_(*conditions)

    async def names(
        self,
        user_id: uuid.UUID,
        q: str,
        *,
        now: datetime,
        workspace_id: uuid.UUID | None,
        limit: int,
    ) -> list[NameHit]:
        # word_similarity: how well the query matches the best part of the name, so one typo
        # in "Quartely" still finds "Quarterly report.pdf" (plain similarity would dilute it).
        score = func.word_similarity(q, Document.name).cast(Float)
        contains = Document.name.ilike(f"%{escape_like(q)}%", escape="\\")
        rows = await self.session.execute(
            select(Document, score)
            .where(self._visible(user_id, now, workspace_id), contains | (score > literal(0.45)))
            .order_by(contains.desc(), score.desc(), Document.updated_at.desc())
            .limit(limit)
        )
        return [NameHit(d, float(s or 0)) for d, s in rows.tuples()]

    async def pages(
        self,
        user_id: uuid.UUID,
        q: str,
        *,
        now: datetime,
        workspace_id: uuid.UUID | None,
        limit: int,
    ) -> list[PageHit]:
        query = func.websearch_to_tsquery("simple", q)
        rank = func.ts_rank_cd(DocumentPage.text_tsv, query)
        # Rank and limit first, then build snippets for the few rows we return (ts_headline
        # re-parses the text, so it's the expensive part).
        top = (
            select(
                DocumentPage.id.label("page_id"),
                Document.id.label("document_id"),
                Document.name.label("document_name"),
                DocumentPage.page_index,
                rank.label("rank"),
            )
            .join(Document, Document.current_version_id == DocumentPage.version_id)
            .where(self._visible(user_id, now, workspace_id), DocumentPage.text_tsv.op("@@")(query))
            .order_by(rank.desc(), Document.updated_at.desc(), DocumentPage.page_index)
            .limit(limit)
            .subquery()
        )
        snippet = func.ts_headline(
            "simple", DocumentPage.text_content, query, HEADLINE_OPTIONS
        ).label("snippet")
        rows = await self.session.execute(
            select(
                top.c.document_id,
                top.c.document_name,
                top.c.page_index,
                snippet,
                top.c.rank,
            )
            .join(DocumentPage, DocumentPage.id == top.c.page_id)
            .order_by(top.c.rank.desc(), top.c.page_index)
        )
        return [
            PageHit(doc_id, name, int(page), str(snip or ""), float(r or 0))
            for doc_id, name, page, snip, r in rows.tuples()
        ]
