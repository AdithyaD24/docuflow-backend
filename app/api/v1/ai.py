"""AI (spec §7 "AI", §10; Phase 9). Every route works only when AI is enabled and configured
(`GET /ai/status` tells the client); otherwise they answer 503 `ai_disabled` and the rest of
the app is unaffected.

Long work runs on the `ai` worker queue: summaries, extraction and redaction suggestions are
jobs (202 + `job_id`, results on `GET /jobs/{id}`), and a chat answer streams back as
Server-Sent Events relayed from the worker.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Response, status
from fastapi.responses import StreamingResponse

from app.api.deps import (
    AIRateLimit,
    AIServiceDep,
    ChatStreamDep,
    ClientInfoDep,
    CurrentUser,
    LimitDep,
)
from app.models import ProcessingJob
from app.schemas.ai import (
    AIJobAccepted,
    AIStatusOut,
    ConversationCreate,
    ConversationOut,
    ExtractRequest,
    MessageCreate,
    MessageOut,
    SummaryRequest,
)
from app.schemas.common import Problem

router = APIRouter(tags=["ai"])
PROBLEMS: dict[int | str, dict[str, object]] = {
    s: {"model": Problem} for s in (401, 403, 404, 409, 422, 429, 503)
}
ANSWER_TIMEOUT_SECONDS = 300.0

SSE_DOC = (
    "A `text/event-stream`. Events (each `data` is JSON):\n\n"
    "- `question`: the stored question (a message)\n"
    "- `status`: `{state: searching | answering}`\n"
    "- `delta`: `{text}`, the next piece of the answer\n"
    "- `done`: `{message}`, the stored answer with `citations: [{page, chunk_id, snippet, "
    "spans}]`\n"
    "- `error`: `{code, detail}`\n\n"
    "Comment lines (`: ping`) keep the connection alive. If the stream drops, the answer is "
    "still saved: list the conversation's messages."
)


def _accepted(job: ProcessingJob, cached: bool) -> AIJobAccepted:
    return AIJobAccepted(job_id=str(job.id), cached=cached)


@router.get(
    "/ai/status",
    response_model=AIStatusOut,
    responses={401: {"model": Problem}},
    summary="Whether AI features are available, and your monthly usage",
)
async def ai_status(user: CurrentUser, svc: AIServiceDep) -> AIStatusOut:
    return AIStatusOut.model_validate(await svc.status(user))


@router.post(
    "/documents/{document_id}/ai/summary",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=AIJobAccepted,
    responses=PROBLEMS,
    dependencies=[AIRateLimit],
    summary="Summarize the current version (cached per version)",
)
async def summarize(
    document_id: uuid.UUID,
    body: SummaryRequest,
    user: CurrentUser,
    svc: AIServiceDep,
    client: ClientInfoDep,
) -> AIJobAccepted:
    job, cached = await svc.summary(user, document_id, length=body.length, ip=client.ip)
    return _accepted(job, cached)


@router.post(
    "/documents/{document_id}/ai/extract",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=AIJobAccepted,
    responses=PROBLEMS,
    dependencies=[AIRateLimit],
    summary="Extract named fields, each with the page it was found on",
)
async def extract(
    document_id: uuid.UUID,
    body: ExtractRequest,
    user: CurrentUser,
    svc: AIServiceDep,
    client: ClientInfoDep,
) -> AIJobAccepted:
    fields = [(f.field, f.description) for f in body.fields]
    job, cached = await svc.extract(user, document_id, fields=fields, ip=client.ip)
    return _accepted(job, cached)


@router.post(
    "/documents/{document_id}/ai/redaction-suggestions",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=AIJobAccepted,
    responses=PROBLEMS,
    dependencies=[AIRateLimit],
    summary="Find personal data to review for redaction (never applied automatically)",
)
async def redaction_suggestions(
    document_id: uuid.UUID, user: CurrentUser, svc: AIServiceDep, client: ClientInfoDep
) -> AIJobAccepted:
    job, cached = await svc.redaction_suggestions(user, document_id, ip=client.ip)
    return _accepted(job, cached)


@router.post(
    "/documents/{document_id}/ai/conversations",
    status_code=status.HTTP_201_CREATED,
    response_model=ConversationOut,
    responses=PROBLEMS,
    summary="Start a chat about this document",
)
async def start_conversation(
    document_id: uuid.UUID, body: ConversationCreate, user: CurrentUser, svc: AIServiceDep
) -> ConversationOut:
    return ConversationOut.of(await svc.start_conversation(user, document_id, title=body.title))


@router.get(
    "/documents/{document_id}/ai/conversations",
    response_model=list[ConversationOut],
    responses=PROBLEMS,
    summary="Your chats about this document, most recent first",
)
async def list_conversations(
    document_id: uuid.UUID, user: CurrentUser, svc: AIServiceDep, limit: LimitDep
) -> list[ConversationOut]:
    return [ConversationOut.of(c) for c in await svc.conversations(user, document_id, limit=limit)]


@router.get(
    "/ai/conversations/{conversation_id}/messages",
    response_model=list[MessageOut],
    responses=PROBLEMS,
    summary="Messages of one of your chats, oldest first",
)
async def list_messages(
    conversation_id: uuid.UUID, user: CurrentUser, svc: AIServiceDep
) -> list[MessageOut]:
    return [MessageOut.of(m) for m in await svc.messages(user, conversation_id)]


@router.delete(
    "/ai/conversations/{conversation_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    responses=PROBLEMS,
    summary="Delete one of your chats",
)
async def delete_conversation(
    conversation_id: uuid.UUID, user: CurrentUser, svc: AIServiceDep
) -> Response:
    await svc.delete_conversation(user, conversation_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"


@router.post(
    "/ai/conversations/{conversation_id}/messages",
    response_class=StreamingResponse,
    responses={
        200: {
            "description": SSE_DOC,
            "content": {"text/event-stream": {"schema": {"type": "string"}}},
        },
        **PROBLEMS,
    },
    dependencies=[AIRateLimit],
    summary="Ask a question; the answer streams back with page citations (SSE)",
)
async def ask(
    conversation_id: uuid.UUID,
    body: MessageCreate,
    user: CurrentUser,
    svc: AIServiceDep,
    reader: ChatStreamDep,
) -> StreamingResponse:
    question = await svc.ask(user, conversation_id, content=body.content)
    first = MessageOut.of(question).model_dump(mode="json")

    async def stream() -> AsyncIterator[str]:
        yield _sse("question", {"message": first})
        async for event, data in reader.events(question.id, max_wait=ANSWER_TIMEOUT_SECONDS):
            yield ": ping\n\n" if event == "ping" else _sse(event, data)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
