"""Annotations, comment threads, @mentions and XFDF (spec §2, §7, §9; Phase 4).

Annotations are a data layer next to the immutable PDF. They belong to the document's current
version; page operations (Phase 6) will migrate them to new versions. Every write bumps `rev`,
updates need `If-Match: "<rev>"` (last writer wins, guarded), and deletes are soft so that
reconnecting clients receive tombstones from `?since=`.

Permissions (DECISIONS D-040):
- read annotations and threads: `document.read` (viewer)
- create, and change or delete your own: `document.annotate` (commenter)
- change or delete someone else's: also `document.edit` (editor)
- redaction marks: also `document.redact`; signatures: also `document.sign`
- comment, reply, resolve: `document.comment` (commenter)
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from app.core.errors import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    PreconditionFailedError,
    UnprocessableError,
)
from app.db.uuid7 import uuid7
from app.models import Annotation, Comment, CommentThread, Document, Notification, User
from app.models.enums import AnnotationType, DocumentStatus
from app.permissions import Action, DocumentGrants, authorize, can
from app.permissions.resolver import load_document_grants
from app.realtime.events import doc_channel
from app.repositories.annotations import AnnotationRepository
from app.repositories.documents import DocumentRepository
from app.repositories.sql import SqlUnitOfWork
from app.schemas.annotation import (
    MAX_CONTENT,
    AnnotationOut,
    CommentOut,
    ThreadOut,
    validate_geometry,
    validate_style,
)
from app.services import xfdf
from app.services.documents import download_name, parse_if_match
from app.services.gateways import EventPublisher
from app.services.mentions import excerpt, parse_mentions, plain_text
from app.services.notifications import MENTION, Notifier

# Resync window overlap: writes commit in a different order than their timestamps.
SYNC_OVERLAP = timedelta(seconds=5)
MENTIONABLE_LIMIT = 20
MENTION_NOTIFICATION = MENTION


def annotation_etag(annotation: Annotation) -> str:
    return f'"{annotation.rev}"'


@dataclass(frozen=True, slots=True)
class AnnotationDraft:
    page_index: int
    type: AnnotationType
    geometry: dict[str, Any]
    style: dict[str, Any] | None
    content: str | None
    id: uuid.UUID | None = None


@dataclass(frozen=True, slots=True)
class AnnotationChanges:
    """Fields to change; `fields` says which were sent (so `None` can clear a value)."""

    fields: frozenset[str]
    geometry: dict[str, Any] | None = None
    style: dict[str, Any] | None = None
    content: str | None = None


@dataclass(frozen=True, slots=True)
class AnnotationListing:
    items: list[AnnotationOut]
    synced_at: datetime


@dataclass(frozen=True, slots=True)
class ImportOutcome:
    imported: int
    skipped: list[xfdf.Skipped]


class AnnotationService:
    def __init__(
        self,
        *,
        repo: AnnotationRepository,
        documents: DocumentRepository,
        uow: SqlUnitOfWork,
        events: EventPublisher,
        notifier: Notifier,
    ) -> None:
        self.repo = repo
        self.documents = documents
        self.uow = uow
        self.events = events
        self.notifier = notifier

    @staticmethod
    def _now() -> datetime:
        return datetime.now(UTC)

    # ------------------------------------------------------------ authorization

    async def _grants(self, user_id: uuid.UUID, document_id: uuid.UUID) -> DocumentGrants:
        return await load_document_grants(
            self.repo.session, user_id=user_id, document_id=document_id
        )

    async def _document(
        self, actor: User, document_id: uuid.UUID, *actions: Action, resource: str = "document"
    ) -> tuple[Document, DocumentGrants]:
        grants = await self._grants(actor.id, document_id)
        for action in actions:
            authorize(grants, action, resource=resource)
        doc = await self.documents.get(document_id)
        if doc is None:
            raise NotFoundError(f"{resource.capitalize()} not found", code=f"{resource}_not_found")
        return doc, grants

    @staticmethod
    def _write_actions(kind: AnnotationType, *, own: bool) -> list[Action]:
        actions = [Action.DOCUMENT_ANNOTATE]
        if kind is AnnotationType.REDACTION:
            actions.append(Action.DOCUMENT_REDACT)
        if kind is AnnotationType.SIGNATURE:
            actions.append(Action.DOCUMENT_SIGN)
        if not own:
            actions.append(Action.DOCUMENT_EDIT)
        return actions

    async def _ready_version(self, doc: Document) -> tuple[uuid.UUID, int]:
        current = (
            await self.documents.lock_current_version(doc.id)
            if doc.status is DocumentStatus.READY
            else None
        )
        if current is None:
            raise ConflictError("The document is not ready yet", code="document_not_ready")
        version = await self.documents.get_version(current)
        if version is None:
            raise ConflictError("The document is not ready yet", code="document_not_ready")
        return version.id, version.page_count or 0

    @staticmethod
    def _check_page(page_index: int, page_count: int) -> None:
        if page_index >= page_count:
            raise UnprocessableError(
                f"page_index must be below the page count ({page_count})",
                code="page_out_of_range",
                errors=[{"loc": ["body", "page_index"], "msg": "out of range", "type": "range"}],
            )

    async def _annotation(
        self, actor: User, annotation_id: uuid.UUID, *, deleted: bool = False
    ) -> tuple[Annotation, Document, DocumentGrants]:
        """The annotation (locked), its document and the actor's grants, or 404."""
        a = await self.repo.get(annotation_id, for_update=True)
        missing = NotFoundError("Annotation not found", code="annotation_not_found")
        if a is None or (a.deleted_at is not None) != deleted:
            raise missing
        doc, grants = await self._document(
            actor, a.document_id, Action.DOCUMENT_READ, resource="annotation"
        )
        if a.version_id != doc.current_version_id:
            raise missing  # belongs to an older version
        return a, doc, grants

    async def _out(self, a: Annotation, author: User | None = None) -> AnnotationOut:
        return AnnotationOut.build(a, author or await self.repo.get_user(a.user_id))

    async def _emit(self, document_id: uuid.UUID, event: str, payload: dict[str, Any]) -> None:
        await self.events.publish([doc_channel(document_id)], event, payload)

    # ------------------------------------------------------------ annotations: read

    async def list_annotations(
        self,
        actor: User,
        document_id: uuid.UUID,
        *,
        page_index: int | None,
        since: datetime | None,
    ) -> AnnotationListing:
        synced_at = self._now()
        doc, _ = await self._document(actor, document_id, Action.DOCUMENT_READ)
        if doc.current_version_id is None:
            return AnnotationListing([], synced_at)
        if since is not None and since.tzinfo is None:
            since = since.replace(tzinfo=UTC)
        rows = await self.repo.list_for_version(
            doc.id,
            doc.current_version_id,
            page_index=page_index,
            changed_since=since - SYNC_OVERLAP if since else None,
        )
        return AnnotationListing([AnnotationOut.build(a, u) for a, u in rows], synced_at)

    async def get_annotation(self, actor: User, annotation_id: uuid.UUID) -> AnnotationOut:
        a, _, _ = await self._annotation(actor, annotation_id)
        return await self._out(a)

    # ------------------------------------------------------------ annotations: write

    async def create_annotation(
        self, actor: User, document_id: uuid.UUID, draft: AnnotationDraft
    ) -> tuple[AnnotationOut, bool]:
        """(annotation, created). A retried create with the same client id returns the original."""
        doc, grants = await self._document(actor, document_id, Action.DOCUMENT_READ)
        for action in self._write_actions(draft.type, own=True):
            authorize(grants, action, resource="document")
        version_id, page_count = await self._ready_version(doc)
        self._check_page(draft.page_index, page_count)

        if draft.id is not None and (existing := await self.repo.get(draft.id)) is not None:
            if existing.document_id == doc.id and existing.user_id == actor.id:
                return await self._out(existing, actor), False
            raise ConflictError("That annotation id is already in use", code="annotation_id_taken")

        a = Annotation(
            id=draft.id or uuid7(),
            document_id=doc.id,
            version_id=version_id,
            user_id=actor.id,
            page_index=draft.page_index,
            type=draft.type,
            geometry=validate_geometry(draft.type, draft.geometry),
            style=validate_style(draft.style),
            content=draft.content,
            rev=1,
            deleted_at=None,
        )
        self.repo.add(a)
        await self.uow.commit()
        out = AnnotationOut.build(a, actor)
        await self._emit(doc.id, "annotation.created", out.model_dump(mode="json"))
        return out, True

    async def update_annotation(
        self,
        actor: User,
        annotation_id: uuid.UUID,
        changes: AnnotationChanges,
        *,
        if_match: str | None,
    ) -> AnnotationOut:
        expected = parse_if_match(if_match)
        a, doc, grants = await self._annotation(actor, annotation_id)
        for action in self._write_actions(a.type, own=a.user_id == actor.id):
            authorize(grants, action, resource="annotation")
        if a.rev != expected:
            raise PreconditionFailedError(
                "The annotation changed since you loaded it", code="etag_mismatch"
            )
        if "geometry" in changes.fields:
            a.geometry = validate_geometry(a.type, changes.geometry)
        if "style" in changes.fields:
            a.style = validate_style(changes.style)
        if "content" in changes.fields:
            a.content = changes.content
        a.rev += 1
        await self.uow.commit()
        out = await self._out(a)
        await self._emit(doc.id, "annotation.updated", out.model_dump(mode="json"))
        return out

    async def delete_annotation(
        self, actor: User, annotation_id: uuid.UUID, *, if_match: str | None
    ) -> None:
        a, doc, grants = await self._annotation(actor, annotation_id)
        for action in self._write_actions(a.type, own=a.user_id == actor.id):
            authorize(grants, action, resource="annotation")
        if if_match is not None and a.rev != parse_if_match(if_match):
            raise PreconditionFailedError(
                "The annotation changed since you loaded it", code="etag_mismatch"
            )
        a.deleted_at = self._now()
        a.rev += 1
        await self.uow.commit()
        await self._emit(
            doc.id,
            "annotation.deleted",
            {"id": str(a.id), "document_id": str(doc.id), "page_index": a.page_index, "rev": a.rev},
        )

    async def restore_annotation(self, actor: User, annotation_id: uuid.UUID) -> AnnotationOut:
        """Undo of a delete: brings the same annotation back (same id, threads still attached)."""
        a, doc, grants = await self._annotation(actor, annotation_id, deleted=True)
        for action in self._write_actions(a.type, own=a.user_id == actor.id):
            authorize(grants, action, resource="annotation")
        a.deleted_at = None
        a.rev += 1
        await self.uow.commit()
        out = await self._out(a)
        await self._emit(doc.id, "annotation.created", out.model_dump(mode="json"))
        return out

    # ------------------------------------------------------------ XFDF

    async def export_xfdf(
        self, actor: User, document_id: uuid.UUID, *, ip: str | None
    ) -> tuple[bytes, str]:
        doc, _ = await self._document(actor, document_id, Action.DOCUMENT_DOWNLOAD)
        rows = (
            await self.repo.list_for_version(doc.id, doc.current_version_id)
            if doc.current_version_id
            else []
        )
        threads = await self.repo.threads_for_annotations([a.id for a, _ in rows])
        comments = await self.repo.comments_for_threads(
            [t.id for t in threads], include_deleted=False
        )
        thread_of = {t.id: t.annotation_id for t in threads}
        replies: dict[uuid.UUID, list[xfdf.ExportReply]] = {}
        for c, u in comments:
            anchor = thread_of.get(c.thread_id)
            if anchor is not None:
                replies.setdefault(anchor, []).append(
                    xfdf.ExportReply(
                        id=str(c.id),
                        author=u.name if u else "Deleted user",
                        body=plain_text(c.body),
                        created_at=c.created_at,
                    )
                )
        items = [
            xfdf.ExportAnnotation(
                id=str(a.id),
                page_index=a.page_index,
                type=a.type,
                geometry=a.geometry,
                style=a.style or {},
                content=a.content,
                author=u.name if u else "Deleted user",
                created_at=a.created_at,
                updated_at=a.updated_at,
                replies=replies.get(a.id, []),
            )
            for a, u in rows
        ]
        data = xfdf.export_xfdf(items, file_name=download_name(doc.name))
        await self.documents.log(
            action="annotations.exported",
            actor_id=actor.id,
            workspace_id=doc.workspace_id,
            document_id=doc.id,
            ip=ip,
            metadata={"format": "xfdf", "count": len(items)},
        )
        await self.uow.commit()
        stem = download_name(doc.name)[:-4]
        return data, f"{stem}.xfdf"

    async def import_xfdf(
        self, actor: User, document_id: uuid.UUID, data: bytes, *, ip: str | None
    ) -> ImportOutcome:
        doc, grants = await self._document(actor, document_id, Action.DOCUMENT_ANNOTATE)
        version_id, page_count = await self._ready_version(doc)
        parsed = xfdf.parse_xfdf(data)
        if len(parsed.annotations) > xfdf.MAX_IMPORT_ANNOTATIONS:
            raise UnprocessableError(
                f"At most {xfdf.MAX_IMPORT_ANNOTATIONS} annotations can be imported at once",
                code="too_many_annotations",
            )
        skipped = list(parsed.skipped)
        new: list[Annotation] = []
        for p in parsed.annotations:
            if p.page_index >= page_count:
                skipped.append(xfdf.Skipped(p.element, p.page_index, "page does not exist"))
                continue
            if not all(can(grants, act) for act in self._write_actions(p.type, own=True)):
                skipped.append(xfdf.Skipped(p.element, p.page_index, "not allowed for your role"))
                continue
            try:
                geometry = validate_geometry(p.type, p.geometry)
                style = validate_style(p.style)
            except UnprocessableError:
                skipped.append(xfdf.Skipped(p.element, p.page_index, "invalid geometry or style"))
                continue
            new.append(
                Annotation(
                    id=uuid7(),
                    document_id=doc.id,
                    version_id=version_id,
                    user_id=actor.id,
                    page_index=p.page_index,
                    type=p.type,
                    geometry=geometry,
                    style=style,
                    content=p.content[:MAX_CONTENT] if p.content else None,
                    rev=1,
                    deleted_at=None,
                )
            )
        self.repo.add_all(new)
        await self.documents.log(
            action="annotations.imported",
            actor_id=actor.id,
            workspace_id=doc.workspace_id,
            document_id=doc.id,
            ip=ip,
            metadata={"format": "xfdf", "imported": len(new), "skipped": len(skipped)},
        )
        await self.uow.commit()
        if new:
            # One event, not thousands: clients refetch the list (DECISIONS D-040).
            await self._emit(
                doc.id, "annotations.imported", {"document_id": str(doc.id), "count": len(new)}
            )
        return ImportOutcome(len(new), skipped)

    # ------------------------------------------------------------ threads

    async def _thread(
        self, actor: User, thread_id: uuid.UUID, action: Action, *, for_update: bool = False
    ) -> tuple[CommentThread, Document, DocumentGrants]:
        t = await self.repo.get_thread(thread_id, for_update=for_update)
        if t is None:
            raise NotFoundError("Thread not found", code="thread_not_found")
        doc, grants = await self._document(actor, t.document_id, action, resource="thread")
        return t, doc, grants

    async def _thread_out(self, t: CommentThread) -> ThreadOut:
        rows = await self.repo.comments_for_threads([t.id])
        return ThreadOut.build(t, [CommentOut.build(c, u) for c, u in rows])

    async def list_threads(
        self, actor: User, document_id: uuid.UUID, *, resolved: bool | None
    ) -> list[ThreadOut]:
        doc, _ = await self._document(actor, document_id, Action.DOCUMENT_READ)
        return await self.threads_of(doc, resolved=resolved)

    async def annotations_of(self, doc: Document) -> list[AnnotationOut]:
        """The current version's annotations. The caller has authorized access to `doc`
        (share-link guests, Phase 7)."""
        if doc.current_version_id is None:
            return []
        rows = await self.repo.list_for_version(doc.id, doc.current_version_id)
        return [AnnotationOut.build(a, u) for a, u in rows]

    async def threads_of(self, doc: Document, *, resolved: bool | None) -> list[ThreadOut]:
        """Comment threads of `doc`; the caller has authorized access to it."""
        threads = await self.repo.list_threads(doc.id, resolved=resolved)
        rows = await self.repo.comments_for_threads([t.id for t in threads])
        by_thread: dict[uuid.UUID, list[CommentOut]] = {}
        for c, u in rows:
            by_thread.setdefault(c.thread_id, []).append(CommentOut.build(c, u))
        return [ThreadOut.build(t, by_thread.get(t.id, [])) for t in threads]

    async def create_thread(
        self,
        actor: User,
        document_id: uuid.UUID,
        *,
        annotation_id: uuid.UUID | None,
        page_index: int | None,
        body: str,
    ) -> ThreadOut:
        doc, _ = await self._document(actor, document_id, Action.DOCUMENT_COMMENT)
        if annotation_id is not None:
            a = await self.repo.get(annotation_id)
            if a is None or a.document_id != doc.id or a.deleted_at is not None:
                raise NotFoundError("Annotation not found", code="annotation_not_found")
            page_index = a.page_index
        elif page_index is not None:
            _, page_count = await self._ready_version(doc)
            self._check_page(page_index, page_count)

        thread = CommentThread(
            id=uuid7(),
            document_id=doc.id,
            annotation_id=annotation_id,
            page_index=page_index,
            resolved_at=None,
            resolved_by=None,
        )
        self.repo.add(thread)
        await self.uow.flush()  # autoflush is off: insert the thread before its first comment
        comment, notified = await self._new_comment(actor, doc, thread, body)
        await self.uow.commit()
        out = ThreadOut.build(thread, [CommentOut.build(comment, actor)])
        await self._emit(doc.id, "thread.created", out.model_dump(mode="json"))
        await self._notify(notified)
        return out

    async def add_comment(self, actor: User, thread_id: uuid.UUID, body: str) -> CommentOut:
        thread, doc, _ = await self._thread(
            actor, thread_id, Action.DOCUMENT_COMMENT, for_update=True
        )
        reopened = thread.resolved_at is not None
        if reopened:  # replying to a resolved thread reopens it
            thread.resolved_at = None
            thread.resolved_by = None
        comment, notified = await self._new_comment(actor, doc, thread, body)
        await self.uow.commit()
        out = CommentOut.build(comment, actor)
        await self._emit(doc.id, "comment.created", out.model_dump(mode="json"))
        if reopened:
            await self._emit(doc.id, "thread.reopened", {"id": str(thread.id)})
        await self._notify(notified)
        return out

    async def update_comment(self, actor: User, comment_id: uuid.UUID, body: str) -> CommentOut:
        comment, doc = await self._own_comment(actor, comment_id, Action.DOCUMENT_COMMENT)
        if comment.user_id != actor.id:
            raise ForbiddenError("Only the author can edit a comment", code="not_comment_author")
        thread = await self.repo.get_thread(comment.thread_id)
        assert thread is not None  # noqa: S101  # FK
        before = set(comment.mentions)
        mentions = await self._valid_mentions(actor, doc, body)
        comment.body = body
        comment.mentions = mentions
        comment.edited_at = self._now()
        notified = self._mention_notifications(
            actor, doc, thread, comment, [m for m in mentions if m not in before]
        )
        await self.uow.commit()
        out = CommentOut.build(comment, actor)
        await self._emit(doc.id, "comment.updated", out.model_dump(mode="json"))
        await self._notify(notified)
        return out

    async def delete_comment(self, actor: User, comment_id: uuid.UUID) -> None:
        comment, doc = await self._own_comment(actor, comment_id, Action.DOCUMENT_COMMENT)
        if comment.user_id != actor.id:
            grants = await self._grants(actor.id, doc.id)
            authorize(grants, Action.DOCUMENT_EDIT, resource="comment")
        comment.deleted_at = self._now()
        await self.uow.commit()
        await self._emit(
            doc.id, "comment.deleted", {"id": str(comment.id), "thread_id": str(comment.thread_id)}
        )

    async def set_resolved(self, actor: User, thread_id: uuid.UUID, *, resolved: bool) -> ThreadOut:
        thread, doc, _ = await self._thread(
            actor, thread_id, Action.DOCUMENT_COMMENT, for_update=True
        )
        if (thread.resolved_at is not None) != resolved:
            thread.resolved_at = self._now() if resolved else None
            thread.resolved_by = actor.id if resolved else None
            await self.uow.commit()
            await self._emit(
                doc.id,
                "thread.resolved" if resolved else "thread.reopened",
                {"id": str(thread.id), "resolved_by": str(actor.id) if resolved else None},
            )
        return await self._thread_out(thread)

    async def mentionable(self, actor: User, document_id: uuid.UUID, q: str | None) -> list[User]:
        doc, _ = await self._document(actor, document_id, Action.DOCUMENT_COMMENT)
        return await self.repo.mentionable(
            doc, q=q.strip() if q else None, now=self._now(), limit=MENTIONABLE_LIMIT
        )

    # ------------------------------------------------------------ comment helpers

    async def _own_comment(
        self, actor: User, comment_id: uuid.UUID, action: Action
    ) -> tuple[Comment, Document]:
        comment = await self.repo.get_comment(comment_id, for_update=True)
        if comment is None or comment.deleted_at is not None:
            raise NotFoundError("Comment not found", code="comment_not_found")
        thread = await self.repo.get_thread(comment.thread_id)
        if thread is None:
            raise NotFoundError("Comment not found", code="comment_not_found")
        doc, _ = await self._document(actor, thread.document_id, action, resource="comment")
        return comment, doc

    async def _valid_mentions(self, actor: User, doc: Document, body: str) -> list[uuid.UUID]:
        """Mentioned people who can read the document (others are ignored, not revealed)."""
        valid: list[uuid.UUID] = []
        for user_id in parse_mentions(body):
            if user_id == actor.id:
                continue
            if can(await self._grants(user_id, doc.id), Action.DOCUMENT_READ):
                valid.append(user_id)
        return valid

    async def _new_comment(
        self, actor: User, doc: Document, thread: CommentThread, body: str
    ) -> tuple[Comment, list[Notification]]:
        comment = Comment(
            id=uuid7(),
            thread_id=thread.id,
            user_id=actor.id,
            body=body,
            mentions=await self._valid_mentions(actor, doc, body),
            edited_at=None,
            deleted_at=None,
        )
        self.repo.add(comment)
        return comment, self._mention_notifications(actor, doc, thread, comment, comment.mentions)

    def _mention_notifications(
        self,
        actor: User,
        doc: Document,
        thread: CommentThread,
        comment: Comment,
        user_ids: list[uuid.UUID],
    ) -> list[Notification]:
        notes = [
            Notification(
                id=uuid7(),
                user_id=user_id,
                type=MENTION_NOTIFICATION,
                payload={
                    "document_id": str(doc.id),
                    "document_name": doc.name,
                    "thread_id": str(thread.id),
                    "comment_id": str(comment.id),
                    "page_index": thread.page_index,
                    "actor": {"id": str(actor.id), "name": actor.name},
                    "excerpt": excerpt(comment.body),
                },
                read_at=None,
            )
            for user_id in user_ids
        ]
        for note in notes:
            self.repo.add(note)
        return notes

    async def _notify(self, notes: list[Notification]) -> None:
        """After commit: `notification.new` on each recipient's channel, plus an email."""
        if not notes:
            return
        recipients = {n.user_id: await self.repo.get_user(n.user_id) for n in notes}
        await self.notifier.deliver(notes, recipients)
