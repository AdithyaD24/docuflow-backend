"""`ai` queue pipelines (spec §10, Phase 9).

`AiJobRun` handles the job-backed features: summary, field extraction and redaction
suggestions. Each one:

    ensure the version is indexed → pick context (whole document or windows) → provider call(s)
    → validate the model's output against the document → job result → tokens to the quota

`ChatRun` answers one chat question: retrieval → streamed answer with citations (deltas go
to a Redis Stream the API relays as SSE) → the assistant message is stored with its
citations `[{page, chunk_id, snippet, spans}]`.

Model output is never trusted blindly: page numbers outside the document are dropped,
extraction keeps only the requested fields, and PII suggestions are kept only where their
text is actually found on the page (which also gives their rectangles). Suggestions are
returned for review; nothing is redacted or annotated automatically.
"""

from __future__ import annotations

import tempfile
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai import prompts, rag
from app.ai.guardrails import HISTORY_TURNS, SNIPPET_CHARS
from app.ai.indexer import ensure_index
from app.ai.providers.base import (
    AIProviderError,
    Answer,
    ChatMessage,
    EmbeddingProvider,
    LLMProvider,
    Usage,
)
from app.ai.streams import ChatSink
from app.core.config import Settings
from app.core.logging import get_logger
from app.db.uuid7 import uuid7
from app.models import (
    AIConversation,
    AIMessage,
    DocChunk,
    Document,
    DocumentVersion,
    ProcessingJob,
)
from app.models.enums import AIMessageRole, JobStatus, JobType
from app.pdf.errors import PdfRejectedError
from app.pdf.text_search import locate
from app.realtime.events import doc_channel, job_channel
from app.worker.errors import TransientError
from app.worker.pipelines.ingest import JobCancelledError, Publish, SessionFactory, WorkerStorage

log = get_logger(__name__)

REFUSAL_TEXT = "I can't help with that request."
NO_TEXT = "This document has no text to work with. Run text recognition (OCR) on it first."


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class AiDeps:
    settings: Settings
    session: SessionFactory
    storage: WorkerStorage
    publish: Publish
    llm: Callable[[], LLMProvider]
    embedder: Callable[[], EmbeddingProvider | None]
    record_usage: Callable[[uuid.UUID, uuid.UUID, int], None]
    chat: ChatSink


class AiFailedError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _provider_error(exc: AIProviderError) -> Exception:
    if exc.transient:
        return TransientError(exc.message)
    return AiFailedError("ai_failed", exc.message)


@dataclass(frozen=True, slots=True)
class JobInfo:
    job_type: JobType
    document_id: uuid.UUID
    workspace_id: uuid.UUID
    user_id: uuid.UUID
    version_id: uuid.UUID
    title: str
    page_count: int
    params: dict[str, Any]


class AiJobRun:
    def __init__(self, job_id: uuid.UUID, deps: AiDeps) -> None:
        self.job_id = job_id
        self.d = deps
        self.info: JobInfo | None = None
        self.usage = Usage()

    # ------------------------------------------------------------ state

    def _channels(self) -> list[str]:
        chans = [job_channel(self.job_id)]
        if self.info:
            chans.append(doc_channel(self.info.document_id))
        return chans

    def _start(self) -> bool:
        with self.d.session() as s:
            job = s.get(ProcessingJob, self.job_id, with_for_update=True)
            if job is None or job.status.is_terminal:
                return False
            doc = s.get(Document, job.document_id) if job.document_id else None
            version_id = uuid.UUID(str(job.params.get("version_id", "")) or str(uuid.UUID(int=0)))
            version = s.get(DocumentVersion, version_id)
            if doc is None or doc.deleted_at is not None or version is None:
                job.status = JobStatus.CANCELLED
                job.finished_at = _now()
                return False
            job.status = JobStatus.RUNNING
            job.attempts += 1
            job.started_at = job.started_at or _now()
            self.info = JobInfo(
                job_type=job.job_type,
                document_id=doc.id,
                workspace_id=doc.workspace_id,
                user_id=job.user_id,
                version_id=version.id,
                title=doc.name,
                page_count=version.page_count or doc.page_count or 0,
                params=dict(job.params),
            )
        return True

    def _progress(self, progress: int) -> None:
        with self.d.session() as s:
            job = s.get(ProcessingJob, self.job_id)
            if job is None or job.status is JobStatus.CANCELLED:
                raise JobCancelledError
            job.progress = progress
        assert self.info  # noqa: S101
        self.d.publish(
            self._channels(),
            "job.progress",
            {"job_id": self.job_id, "document_id": self.info.document_id, "progress": progress},
        )

    def _succeed(self, result: dict[str, Any]) -> None:
        assert self.info  # noqa: S101
        with self.d.session() as s:
            job = s.get(ProcessingJob, self.job_id, with_for_update=True)
            if job is None or job.status is JobStatus.CANCELLED:
                raise JobCancelledError
            job.status = JobStatus.SUCCEEDED
            job.progress = 100
            job.result = result
            job.finished_at = _now()
        payload = {
            "job_id": self.job_id,
            "document_id": self.info.document_id,
            "job_type": self.info.job_type.value,
        }
        self.d.publish(self._channels(), "job.completed", payload)

    def _fail(self, code: str, message: str) -> None:
        with self.d.session() as s:
            job = s.get(ProcessingJob, self.job_id, with_for_update=True)
            if job is not None and not job.status.is_terminal:
                job.status = JobStatus.FAILED
                job.error = message
                job.result = {"code": code}
                job.finished_at = _now()
        doc_id = self.info.document_id if self.info else None
        self.d.publish(
            self._channels(),
            "job.failed",
            {"job_id": self.job_id, "document_id": doc_id, "code": code},
        )
        log.info("ai_job_failed", job_id=str(self.job_id), code=code)

    def _add(self, usage: Usage) -> None:
        self.usage = Usage(
            self.usage.tokens_in + usage.tokens_in, self.usage.tokens_out + usage.tokens_out
        )

    def _record(self) -> None:
        if self.info and self.usage.total:
            self.d.record_usage(self.info.user_id, self.info.workspace_id, self.usage.total)

    # ------------------------------------------------------------ run

    def run(self) -> None:
        if not self._start():
            return
        assert self.info  # noqa: S101
        try:
            chunks = self._index()
            self._progress(30)
            handler = {
                JobType.AI_SUMMARIZE: self._summary,
                JobType.AI_EXTRACT: self._extract,
                JobType.AI_REDACTION: self._redaction,
            }[self.info.job_type]
            result = handler(chunks)
            self._succeed(
                {
                    **result,
                    "version_id": str(self.info.version_id),
                    "tokens": self.usage.total,
                }
            )
            log.info("ai_job_succeeded", job_id=str(self.job_id), tokens=self.usage.total)
        except JobCancelledError:
            log.info("ai_job_cancelled", job_id=str(self.job_id))
        except AiFailedError as exc:
            self._fail(exc.code, exc.message)
        except PdfRejectedError as exc:
            self._fail(exc.code, exc.message)
        finally:
            self._record()

    def fail_unexpectedly(self, reason: str) -> None:
        self._fail("ai_failed", reason)

    def _index(self) -> list[DocChunk]:
        assert self.info  # noqa: S101
        info, settings = self.info, self.d.settings
        try:
            with self.d.session() as s:
                chunks = ensure_index(
                    s,
                    document_id=info.document_id,
                    version_id=info.version_id,
                    embedder=self.d.embedder(),
                    max_tokens=settings.ai_chunk_tokens,
                    overlap_tokens=settings.ai_chunk_overlap_tokens,
                )
        except AIProviderError as exc:
            raise _provider_error(exc) from exc
        if not chunks:
            raise AiFailedError("no_text", NO_TEXT)
        return chunks

    def _llm(self) -> LLMProvider:
        try:
            return self.d.llm()
        except AIProviderError as exc:
            raise AiFailedError("ai_unavailable", exc.message) from exc

    # ------------------------------------------------------------ summary

    def _summary(self, chunks: list[DocChunk]) -> dict[str, Any]:
        assert self.info  # noqa: S101
        length = str(self.info.params.get("length", "short"))
        context = next(rag.windows(chunks, budget=self.d.settings.ai_context_token_budget))
        try:
            out = self._llm().complete(
                system=prompts.SUMMARY_SYSTEM,
                prompt=prompts.SUMMARY_PROMPTS[length],
                sources=context.sources(),
                title=self.info.title,
            )
        except AIProviderError as exc:
            raise _provider_error(exc) from exc
        self._add(out.usage)
        if out.refused:
            raise AiFailedError("ai_refused", "The assistant declined to summarize this document")
        return {
            "kind": "summary",
            "length": length,
            "summary": out.text.strip(),
            "model": out.model,
            "prompt_version": prompts.SUMMARY_VERSION,
            "truncated": not context.whole,
            "pages_covered": len(context.pages),
        }

    # ------------------------------------------------------------ extraction

    def _structured(
        self, chunks: list[DocChunk], system: str, prompt: str, schema: dict[str, Any]
    ) -> Iterable[dict[str, Any]]:
        assert self.info  # noqa: S101
        llm = self._llm()
        windows = list(rag.windows(chunks, budget=self.d.settings.ai_context_token_budget))
        for n, context in enumerate(windows, start=1):
            try:
                out = llm.extract(
                    system=system,
                    prompt=prompt,
                    sources=context.sources(),
                    title=self.info.title,
                    schema=schema,
                )
            except AIProviderError as exc:
                raise _provider_error(exc) from exc
            self._add(out.usage)
            if out.refused:
                raise AiFailedError("ai_refused", "The assistant declined to process this document")
            yield dict(out.data)
            self._progress(30 + (60 * n) // len(windows))

    def _page(self, value: object) -> int | None:
        """A 1-based page number from the model, if it is inside the document."""
        assert self.info  # noqa: S101
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return value if 1 <= value <= self.info.page_count else None

    def _extract(self, chunks: list[DocChunk]) -> dict[str, Any]:
        assert self.info  # noqa: S101
        requested = [
            (str(f["field"]), str(f.get("description") or "")) for f in self.info.params["fields"]
        ]
        names = [n for n, _ in requested]
        found: dict[str, dict[str, Any]] = {}
        for data in self._structured(
            chunks,
            prompts.EXTRACT_SYSTEM,
            prompts.extract_prompt(requested),
            prompts.extract_schema(names),
        ):
            for item in data.get("fields", []):
                name = item.get("field")
                value = item.get("value")
                if name not in names or name in found or not isinstance(value, str) or not value:
                    continue
                quote = item.get("quote")
                found[name] = {
                    "field": name,
                    "value": value.strip()[:2000],
                    "page": self._page(item.get("page")),
                    "quote": quote.strip()[:SNIPPET_CHARS] if isinstance(quote, str) else None,
                }
        fields = [
            found.get(n, {"field": n, "value": None, "page": None, "quote": None}) for n in names
        ]
        return {"kind": "extract", "fields": fields, "prompt_version": prompts.EXTRACT_VERSION}

    # ------------------------------------------------------------ redaction suggestions

    def _redaction(self, chunks: list[DocChunk]) -> dict[str, Any]:
        assert self.info  # noqa: S101
        findings: list[dict[str, Any]] = []
        for data in self._structured(
            chunks, prompts.PII_SYSTEM, prompts.PII_PROMPT, prompts.pii_schema()
        ):
            for item in data.get("findings", []):
                page, text = self._page(item.get("page")), item.get("text")
                if page is None or not isinstance(text, str) or not text.strip():
                    continue
                category = item.get("category")
                findings.append(
                    {
                        "page_index": page - 1,
                        "text": text.strip()[:200],
                        "category": category if category in prompts.PII_CATEGORIES else "other",
                        "reason": str(item.get("reason") or "")[:200],
                    }
                )
        wanted: dict[int, list[str]] = {}
        for f in findings:
            wanted.setdefault(f["page_index"], []).append(f["text"])
        with tempfile.TemporaryDirectory(prefix="ai-") as tmp:
            path = self._download(Path(tmp) / "doc.pdf")
            rects = locate(path, wanted)
        suggestions: list[dict[str, Any]] = []
        seen: set[tuple[int, str]] = set()
        for f in findings:
            key = (f["page_index"], f["text"])
            if key in seen or key not in rects:
                continue  # duplicates, and text the model reported but the page doesn't have
            seen.add(key)
            suggestions.append({**f, "rects": rects[key]})
        return {
            "kind": "redaction",
            "suggestions": suggestions,
            "unmatched": len({(f["page_index"], f["text"]) for f in findings} - seen),
            "prompt_version": prompts.PII_VERSION,
        }

    def _download(self, dest: Path) -> Path:
        assert self.info  # noqa: S101
        with self.d.session() as s:
            version = s.get(DocumentVersion, self.info.version_id)
            if version is None:
                raise AiFailedError("version_missing", "The document version no longer exists")
            key = version.storage_key
        self.d.storage.download_file(key, str(dest))
        return dest


# ---------------------------------------------------------------------------------- chat


@dataclass(frozen=True, slots=True)
class Question:
    message_id: uuid.UUID
    conversation_id: uuid.UUID
    document_id: uuid.UUID
    workspace_id: uuid.UUID
    user_id: uuid.UUID
    version_id: uuid.UUID
    title: str
    text: str
    history: tuple[ChatMessage, ...]


def citations_for(answer: Answer, chunks: tuple[DocChunk, ...]) -> list[dict[str, Any]]:
    """Answer citations (indexes into the sources) → `[{page, chunk_id, snippet, spans}]`.

    `spans` are [start, end) character ranges of the answer text each citation supports, so a
    client can place its marker. One entry per chunk, in order of first use.
    """
    out: dict[uuid.UUID, dict[str, Any]] = {}
    offset = 0
    for segment in answer.segments:
        start, end = offset, offset + len(segment.text)
        offset = end
        for c in segment.citations:
            if not 0 <= c.source_index < len(chunks):
                continue
            chunk = chunks[c.source_index]
            entry = out.setdefault(
                chunk.id,
                {
                    "page": chunk.page_start + 1,
                    "chunk_id": str(chunk.id),
                    "snippet": (c.cited_text or chunk.content).strip()[:SNIPPET_CHARS],
                    "spans": [],
                },
            )
            if [start, end] not in entry["spans"]:
                entry["spans"].append([start, end])
    return list(out.values())


class _Deltas:
    """Batches streamed tokens into reasonably sized `delta` events."""

    def __init__(self, emit: Callable[[str], None], size: int = 24) -> None:
        self.emit, self.size, self.buf = emit, size, ""

    def __call__(self, text: str) -> None:
        self.buf += text
        if len(self.buf) >= self.size or "\n" in text:
            self.flush()

    def flush(self) -> None:
        if self.buf:
            self.emit(self.buf)
            self.buf = ""


class ChatRun:
    def __init__(self, message_id: uuid.UUID, deps: AiDeps) -> None:
        self.message_id = message_id
        self.d = deps

    def _emit(self, event: str, data: dict[str, Any]) -> None:
        self.d.chat.emit(self.message_id, event, data)

    def _load(self, s: Session) -> Question | None:
        msg = s.get(AIMessage, self.message_id)
        if msg is None or msg.role is not AIMessageRole.USER:
            return None
        conv = s.get(AIConversation, msg.conversation_id)
        doc = s.get(Document, conv.document_id) if conv else None
        if conv is None or doc is None or doc.deleted_at is not None or not doc.current_version_id:
            return None
        earlier = list(
            s.scalars(
                select(AIMessage)
                .where(AIMessage.conversation_id == conv.id, AIMessage.id < msg.id)
                .order_by(AIMessage.id.desc())
                .limit(HISTORY_TURNS * 2)
            )
        )[::-1]
        history = tuple(
            ChatMessage("user" if m.role is AIMessageRole.USER else "assistant", m.content)
            for m in earlier
            if m.content
        )
        # The API answers questions in order; a history must start with a question.
        while history and history[0].role != "user":
            history = history[1:]
        return Question(
            message_id=msg.id,
            conversation_id=conv.id,
            document_id=doc.id,
            workspace_id=doc.workspace_id,
            user_id=conv.user_id,
            version_id=doc.current_version_id,
            title=doc.name,
            text=msg.content,
            history=history,
        )

    def run(self) -> None:
        with self.d.session() as s:
            question = self._load(s)
        if question is None:
            self._emit("error", {"code": "not_found", "detail": "The question no longer exists"})
            return
        usage = Usage()
        try:
            usage = self._answer(question)
        except AiFailedError as exc:
            self._emit("error", {"code": exc.code, "detail": exc.message})
        except AIProviderError as exc:
            code = "ai_busy" if exc.transient else "ai_failed"
            self._emit("error", {"code": code, "detail": exc.message})
            log.warning("ai_chat_failed", message_id=str(self.message_id), code=code)
        finally:
            if usage.total:
                self.d.record_usage(question.user_id, question.workspace_id, usage.total)

    def fail_unexpectedly(self) -> None:
        self._emit("error", {"code": "ai_failed", "detail": "The answer failed; please try again"})

    def _answer(self, q: Question) -> Usage:
        settings = self.d.settings
        self._emit("status", {"state": "searching"})
        embedder = self.d.embedder()
        with self.d.session() as s:
            chunks = ensure_index(
                s,
                document_id=q.document_id,
                version_id=q.version_id,
                embedder=embedder,
                max_tokens=settings.ai_chunk_tokens,
                overlap_tokens=settings.ai_chunk_overlap_tokens,
            )
            if not chunks:
                raise AiFailedError("no_text", NO_TEXT)
            context = rag.for_question(
                s,
                chunks,
                q.text,
                budget=settings.ai_context_token_budget,
                top_k=settings.ai_retrieval_top_k,
                embedder=embedder,
            )
        try:
            llm = self.d.llm()
        except AIProviderError as exc:
            raise AiFailedError("ai_unavailable", exc.message) from exc
        self._emit("status", {"state": "answering"})
        deltas = _Deltas(lambda text: self._emit("delta", {"text": text}))
        answer = llm.answer(
            system=prompts.QA_SYSTEM,
            history=q.history,
            question=q.text,
            sources=context.sources(),
            title=q.title,
            on_delta=deltas,
        )
        deltas.flush()
        text = REFUSAL_TEXT if answer.refused else answer.text.strip()
        citations = [] if answer.refused else citations_for(answer, context.chunks)
        with self.d.session() as s:
            reply = AIMessage(
                id=uuid7(),
                conversation_id=q.conversation_id,
                role=AIMessageRole.ASSISTANT,
                content=text,
                citations=citations,
                tokens_in=answer.usage.tokens_in,
                tokens_out=answer.usage.tokens_out,
                model=answer.model,
            )
            s.add(reply)
            s.flush()
            message = {
                "id": str(reply.id),
                "role": "assistant",
                "content": text,
                "citations": citations,
                "model": answer.model,
                "tokens_in": answer.usage.tokens_in,
                "tokens_out": answer.usage.tokens_out,
                "refused": answer.refused,
                "created_at": _now().isoformat(),
            }
        self._emit("done", {"message": message})
        log.info(
            "ai_chat_answered",
            message_id=str(self.message_id),
            tokens=answer.usage.total,
            citations=len(citations),
            whole=context.whole,
        )
        return answer.usage
