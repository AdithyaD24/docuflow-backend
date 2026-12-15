"""Context selection for AI calls (spec §10).

- A document that fits the context budget goes to the model **whole**: with a 1M-token model
  that is most documents, and nothing relevant can be missed by retrieval.
- A larger one goes through **hybrid retrieval** for questions: Postgres full-text ranking
  (OR of the question's words) and pgvector cosine similarity (when embeddings exist), merged
  with Reciprocal Rank Fusion, top-k. Without either signal, the first chunks are used.
- Whole-document tasks on large documents (extraction, PII) walk the chunks in budget-sized
  windows instead; summaries use the first window and say so.

Sources are always handed to the model in reading order and labelled with their page.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass

from sqlalchemy import func, literal_column, select
from sqlalchemy.orm import Session

from app.ai.providers.base import EmbeddingProvider, Source
from app.models import DocChunk

RRF_K = 60
CANDIDATES = 40
_WORD = re.compile(r"[^\W_]{2,}", re.UNICODE)
MAX_TERMS = 32


@dataclass(frozen=True, slots=True)
class Context:
    chunks: tuple[DocChunk, ...]  # reading order
    whole: bool  # the entire document is included
    pages: tuple[int, ...]  # 0-based page indexes covered

    def sources(self) -> list[Source]:
        return [source(c) for c in self.chunks]


def source(chunk: DocChunk) -> Source:
    return Source(label=f"Page {chunk.page_start + 1}", text=chunk.content)


def _context(chunks: Sequence[DocChunk], *, whole: bool) -> Context:
    ordered = tuple(sorted(chunks, key=lambda c: c.chunk_index))
    return Context(ordered, whole, tuple(sorted({c.page_start for c in ordered})))


def rrf(rankings: Sequence[Sequence[uuid.UUID]], *, k: int = RRF_K) -> list[uuid.UUID]:
    """Reciprocal Rank Fusion: score(d) = Σ 1 / (k + rank). Ties keep first-seen order."""
    scores: dict[uuid.UUID, float] = {}
    for ranking in rankings:
        for rank, item in enumerate(ranking, start=1):
            scores[item] = scores.get(item, 0.0) + 1.0 / (k + rank)
    return sorted(scores, key=lambda i: -scores[i])


def tsquery_terms(question: str) -> str:
    """'What is the notice period?' → 'what | is | the | notice | period' (safe for to_tsquery)."""
    words = list(dict.fromkeys(w.lower() for w in _WORD.findall(question)))[:MAX_TERMS]
    return " | ".join(words)


def _fts_ranking(session: Session, version_id: uuid.UUID, question: str) -> list[uuid.UUID]:
    terms = tsquery_terms(question)
    if not terms:
        return []
    query = func.to_tsquery(literal_column("'simple'::regconfig"), terms)
    vector = func.to_tsvector(literal_column("'simple'::regconfig"), DocChunk.content)
    return list(
        session.scalars(
            select(DocChunk.id)
            .where(DocChunk.version_id == version_id, vector.op("@@")(query))
            .order_by(func.ts_rank_cd(vector, query).desc(), DocChunk.chunk_index)
            .limit(CANDIDATES)
        )
    )


def _vector_ranking(
    session: Session, version_id: uuid.UUID, question: str, embedder: EmbeddingProvider | None
) -> list[uuid.UUID]:
    if embedder is None:
        return []
    [vector] = embedder.embed([question], input_type="query")
    return list(
        session.scalars(
            select(DocChunk.id)
            .where(DocChunk.version_id == version_id, DocChunk.embedding.is_not(None))
            .order_by(DocChunk.embedding.cosine_distance(vector))
            .limit(CANDIDATES)
        )
    )


def _budgeted(chunks: Sequence[DocChunk], budget: int) -> list[DocChunk]:
    out: list[DocChunk] = []
    used = 0
    for c in chunks:
        if out and used + c.token_count > budget:
            break
        out.append(c)
        used += c.token_count
    return out


def for_question(
    session: Session,
    chunks: Sequence[DocChunk],
    question: str,
    *,
    budget: int,
    top_k: int,
    embedder: EmbeddingProvider | None,
) -> Context:
    if sum(c.token_count for c in chunks) <= budget:
        return _context(chunks, whole=True)
    version_id = chunks[0].version_id
    ranked = rrf(
        [
            _fts_ranking(session, version_id, question),
            _vector_ranking(session, version_id, question, embedder),
        ]
    )
    by_id = {c.id: c for c in chunks}
    picked = [by_id[i] for i in ranked if i in by_id][:top_k] or list(chunks[:top_k])
    return _context(_budgeted(picked, budget), whole=False)


def windows(chunks: Sequence[DocChunk], *, budget: int) -> Iterator[Context]:
    """Budget-sized runs of consecutive chunks covering the whole document."""
    start = 0
    total = len(chunks)
    while start < total:
        window = _budgeted(chunks[start:], budget)
        start += len(window)
        yield _context(window, whole=start >= total and len(window) == total)
