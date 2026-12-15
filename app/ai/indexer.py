"""`ai_index`: chunk a version's page text → embed (batched) → `doc_chunks` (spec §10).

Indexing is lazy and idempotent (backend D-066): every AI job calls `ensure_index` for the
version it works on. A version that is already chunked is reused; chunks whose embedding is
missing (embeddings were off, or the provider failed earlier) are embedded when a provider
is available. A transaction-scoped advisory lock keeps two jobs from chunking one version
at the same time.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.ai.chunking import chunk_pages
from app.ai.providers.base import EmbeddingProvider
from app.db.uuid7 import uuid7
from app.models import DocChunk, DocumentPage


def _lock(session: Session, version_id: uuid.UUID) -> None:
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
        {"k": f"ai-index:{version_id}"},
    )


def _embed_missing(
    session: Session, chunks: Sequence[DocChunk], embedder: EmbeddingProvider | None
) -> None:
    missing = [c for c in chunks if c.embedding is None]
    if embedder is None or not missing:
        return
    vectors = embedder.embed([c.content for c in missing], input_type="document")
    for chunk, vector in zip(missing, vectors, strict=True):
        chunk.embedding = vector
    session.flush()


def ensure_index(
    session: Session,
    *,
    document_id: uuid.UUID,
    version_id: uuid.UUID,
    embedder: EmbeddingProvider | None,
    max_tokens: int,
    overlap_tokens: int,
) -> list[DocChunk]:
    """The version's chunks in reading order (empty when the version has no text)."""
    _lock(session, version_id)
    chunks = list(
        session.scalars(
            select(DocChunk).where(DocChunk.version_id == version_id).order_by(DocChunk.chunk_index)
        )
    )
    if not chunks:
        pages = session.execute(
            select(DocumentPage.page_index, DocumentPage.text_content)
            .where(DocumentPage.version_id == version_id)
            .order_by(DocumentPage.page_index)
        ).all()
        pieces = chunk_pages(
            ((p.page_index, p.text_content) for p in pages),
            max_tokens=max_tokens,
            overlap_tokens=overlap_tokens,
        )
        chunks = [
            DocChunk(
                id=uuid7(),
                document_id=document_id,
                version_id=version_id,
                page_start=c.page_index,
                page_end=c.page_index,
                chunk_index=c.chunk_index,
                content=c.content,
                token_count=c.token_count,
                embedding=None,
            )
            for c in pieces
        ]
        session.add_all(chunks)
        session.flush()
    _embed_missing(session, chunks, embedder)
    return chunks


def version_tokens(session: Session, version_id: uuid.UUID) -> int:
    total = session.scalar(
        select(func.coalesce(func.sum(DocChunk.token_count), 0)).where(
            DocChunk.version_id == version_id
        )
    )
    return int(total or 0)
