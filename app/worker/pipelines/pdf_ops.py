"""Page operations, version restore and export (spec §7-8, Phase 6).

Every op that changes a document's pages produces version N+1 (versions are immutable, spec §2):

    download base version → pikepdf op → sanitize + extract → upload version + thumbnails
    → one transaction: version, pages, annotations/threads moved, document points at it

The base version is pinned by the API when the job is created. If the document moved on in
the meantime (another op, a restore) the job fails with `version_conflict` instead of silently
overwriting someone else's change. Annotations follow their page through the op's page map:
moved, or tombstoned when their page was deleted (rev+1 and `updated_at`, so `?since=` resync
sees the change).

Merge, split and extract create new documents instead. Export writes a one-off file with the
annotations as native PDF annotations (or burned in) under `exports/`.

Idempotent per job like ingest: a terminal job is a no-op and object keys derive from the job
id (new document ids are chosen by the API and stored in the job params).
"""

from __future__ import annotations

import tempfile
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core import job_secrets
from app.core.logging import get_logger
from app.db.uuid7 import uuid7
from app.models import (
    ActivityLog,
    Annotation,
    Comment,
    CommentThread,
    Document,
    DocumentPage,
    DocumentVersion,
    FormValue,
    ProcessingJob,
    User,
)
from app.models.enums import AnnotationType, DocumentStatus, JobStatus, JobType
from app.pdf import ops
from app.pdf.errors import PdfRejectedError
from app.pdf.export import ExportAnnotation, export_with_annotations
from app.pdf.extract import render_thumbnails
from app.pdf.forms import FieldValue
from app.pdf.ocr import ocr
from app.pdf.redact import encrypt, redact
from app.pdf.sanitize import SanitizeLimits
from app.realtime.events import doc_channel, job_channel
from app.storage import keys
from app.worker.errors import PermanentError
from app.worker.pipelines.ingest import IngestDeps, JobCancelledError
from app.worker.pipelines.processing import Processed, form_field_rows, sanitize_and_extract

log = get_logger(__name__)

PdfOpDeps = IngestDeps


class VersionConflictError(Exception):
    pass


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class Stored:
    """A processed file uploaded as a version of `document_id`."""

    document_id: uuid.UUID
    version_number: int
    key: str
    processed: Processed
    thumbs: dict[int, str]


@dataclass(frozen=True, slots=True)
class JobInfo:
    job_type: JobType
    params: dict[str, Any]
    user_id: uuid.UUID
    document_id: uuid.UUID
    workspace_id: uuid.UUID


SUMMARIES = {
    JobType.ROTATE: "Rotated pages",
    JobType.REORDER: "Reordered pages",
    JobType.DELETE_PAGES: "Deleted pages",
    JobType.ORGANIZE: "Organized pages",
    JobType.INSERT_PAGES: "Inserted pages",
    JobType.COMPRESS: "Compressed",
    JobType.REDACT: "Applied redactions",
    JobType.OCR: "Made searchable (text recognition)",
}


class PdfOpRun:
    def __init__(self, job_id: uuid.UUID, deps: PdfOpDeps) -> None:
        self.job_id = job_id
        self.d = deps
        self.info: JobInfo | None = None

    # ------------------------------------------------------------ state helpers

    def _channels(self) -> list[str]:
        chans = [job_channel(self.job_id)]
        if self.info:
            chans.append(doc_channel(self.info.document_id))
        return chans

    def _progress(self, progress: int) -> None:
        with self.d.session() as s:
            job = s.get(ProcessingJob, self.job_id)
            if job is None or job.status is JobStatus.CANCELLED:
                raise JobCancelledError
            job.progress = progress
        self.d.publish(
            self._channels(),
            "job.progress",
            {"job_id": self.job_id, "document_id": self._doc_id(), "progress": progress},
        )

    def _doc_id(self) -> uuid.UUID | None:
        return self.info.document_id if self.info else None

    def _fail(self, *, code: str, message: str) -> None:
        with self.d.session() as s:
            job = s.get(ProcessingJob, self.job_id)
            if job is not None and not job.status.is_terminal:
                job.status = JobStatus.FAILED
                job.error = message
                job.result = {"code": code}
                job.finished_at = _now()
        self.d.publish(
            self._channels(),
            "job.failed",
            {"job_id": self.job_id, "document_id": self._doc_id(), "code": code, "error": message},
        )
        log.info("pdf_op_failed", job_id=str(self.job_id), code=code)

    def fail_unexpectedly(self, reason: str) -> None:
        if self.info is None:
            with self.d.session() as s:
                job = s.get(ProcessingJob, self.job_id)
                doc = s.get(Document, job.document_id) if job and job.document_id else None
                if job is not None and doc is not None:
                    self.info = JobInfo(
                        job.job_type, dict(job.params), job.user_id, doc.id, doc.workspace_id
                    )
        self._fail(code="processing_failed", message=reason)

    def _succeed(self, s: Session, result: dict[str, Any]) -> None:
        job = s.get(ProcessingJob, self.job_id, with_for_update=True)
        if job is None or job.status is JobStatus.CANCELLED:
            raise JobCancelledError
        job.status = JobStatus.SUCCEEDED
        job.progress = 100
        job.result = result
        job.finished_at = _now()

    # ------------------------------------------------------------ run

    def run(self) -> None:
        if not self._start():
            return
        try:
            self._run()
        finally:
            if self.info and self.info.params.get("protected"):
                job_secrets.forget(self.job_id, "password")

    def _run(self) -> None:
        try:
            with tempfile.TemporaryDirectory(prefix="pdfop-") as tmp:
                self._dispatch(Path(tmp))
        except JobCancelledError:
            log.info("pdf_op_cancelled", job_id=str(self.job_id))
        except VersionConflictError:
            self._fail(
                code="version_conflict",
                message="The document changed while this operation was queued; try again",
            )
        except PdfRejectedError as exc:
            self._fail(code=exc.code, message=exc.message)
        except PermanentError as exc:
            self._fail(code="processing_failed", message=str(exc))

    def _start(self) -> bool:
        with self.d.session() as s:
            job = s.get(ProcessingJob, self.job_id, with_for_update=True)
            if job is None or job.status.is_terminal:
                return False
            doc = s.get(Document, job.document_id) if job.document_id else None
            if doc is None or doc.deleted_at is not None:
                job.status = JobStatus.CANCELLED
                job.finished_at = _now()
                return False
            job.status = JobStatus.RUNNING
            job.attempts += 1
            job.started_at = job.started_at or _now()
            self.info = JobInfo(
                job.job_type, dict(job.params), job.user_id, doc.id, doc.workspace_id
            )
        self.d.publish(self._channels(), "job.progress", {"job_id": self.job_id, "progress": 0})
        return True

    def _dispatch(self, tmp: Path) -> None:
        assert self.info  # noqa: S101 — set by _start()
        kind = self.info.job_type
        if kind in SUMMARIES or kind is JobType.RESTORE_VERSION:
            self._new_version(tmp)
        elif kind in (JobType.EXTRACT_PAGES, JobType.SPLIT, JobType.MERGE):
            self._new_documents(tmp)
        elif kind is JobType.FLATTEN_EXPORT:
            self._export(tmp)
        else:
            raise PermanentError(f"Unsupported job type {kind.value}")

    # ------------------------------------------------------------ shared steps

    def _download(self, version_id: str | uuid.UUID, dest: Path) -> Path:
        with self.d.session() as s:
            version = s.get(DocumentVersion, uuid.UUID(str(version_id)))
            if version is None:
                raise PermanentError("A source version no longer exists")
            key = version.storage_key
        self.d.storage.download_file(key, str(dest))
        return dest

    def _limits(self) -> SanitizeLimits:
        st = self.d.settings
        return SanitizeLimits(max_pages=st.pdf_max_pages, max_objects=st.pdf_max_objects)

    def _store(
        self, out: Path, workdir: Path, document_id: uuid.UUID, version_number: int
    ) -> Stored:
        """Sanitize + extract the op's output, then upload it and its thumbnails."""
        assert self.info  # noqa: S101
        workdir.mkdir(parents=True, exist_ok=True)
        processed = sanitize_and_extract(out, workdir, limits=self._limits())
        ws = self.info.workspace_id
        key = keys.version_key(ws, document_id, version_number, self.job_id)
        self.d.storage.upload_file(str(processed.path), key)
        thumbs: dict[int, str] = {}
        for index, png in render_thumbnails(processed.path):
            tkey = keys.thumbnail_key(ws, document_id, version_number, index)
            self.d.storage.put_png(tkey, png)
            thumbs[index] = tkey
        return Stored(document_id, version_number, key, processed, thumbs)

    @staticmethod
    def _add_version(
        s: Session, stored: Stored, *, created_by: uuid.UUID, job_id: uuid.UUID, summary: str
    ) -> DocumentVersion:
        extract = stored.processed.extract
        version = DocumentVersion(
            id=uuid7(),
            document_id=stored.document_id,
            version_number=stored.version_number,
            storage_key=stored.key,
            sha256=stored.processed.sha256,
            size_bytes=stored.processed.size_bytes,
            page_count=len(extract.pages),
            created_by=created_by,
            change_summary=summary,
            source_job_id=job_id,
        )
        s.add(version)
        s.flush()
        s.add_all(
            DocumentPage(
                id=uuid7(),
                version_id=version.id,
                page_index=p.index,
                width_pt=p.width_pt,
                height_pt=p.height_pt,
                rotation=p.rotation,
                thumbnail_key=stored.thumbs.get(p.index),
                text_content=p.text or None,
            )
            for p in extract.pages
        )
        s.add_all(form_field_rows(version.id, stored.processed.fields))
        return version

    def _log(self, s: Session, action: str, document_id: uuid.UUID, meta: dict[str, Any]) -> None:
        assert self.info  # noqa: S101
        s.add(
            ActivityLog(
                id=uuid7(),
                workspace_id=self.info.workspace_id,
                document_id=document_id,
                actor_id=self.info.user_id,
                action=action,
                metadata_=meta,
            )
        )

    # ------------------------------------------------------------ new version of the document

    def _new_version(self, tmp: Path) -> None:
        assert self.info  # noqa: S101
        info, p = self.info, self.info.params
        base_id = str(p["base_version_id"])
        with self.d.session() as s:
            doc = s.get(Document, info.document_id)
            if doc is None or str(doc.current_version_id) != base_id:
                raise VersionConflictError
            number = (
                s.scalar(
                    select(func.max(DocumentVersion.version_number)).where(
                        DocumentVersion.document_id == doc.id
                    )
                )
                or 0
            ) + 1

        src = self._download(base_id, tmp / "base.pdf")
        self._progress(20)
        out = tmp / "out.pdf"
        mapping: ops.PageMap | None
        summary = SUMMARIES.get(info.job_type, "")
        if info.job_type is JobType.RESTORE_VERSION:
            self._download(p["version_id"], out)
            mapping = None  # pages keep their index where the restored file has them
            summary = f"Restored version {p['restored_number']}"
        elif info.job_type is JobType.INSERT_PAGES:
            other = self._download(p["source_version_id"], tmp / "other.pdf")
            mapping = ops.insert(src, other, out, after=int(p["after"]), pages=p.get("pages"))
        elif info.job_type is JobType.COMPRESS:
            ops.compress(src, out)
            mapping = None
        elif info.job_type is JobType.OCR:
            jobs = max(1, int(self.d.settings.ocr_jobs_per_task))
            ocr(src, out, language=str(p.get("language") or "eng"), jobs=jobs)
            mapping = None
        elif info.job_type is JobType.REDACT:
            areas = self._redaction_areas(uuid.UUID(base_id))
            if not areas:
                raise PdfRejectedError("nothing_to_redact", "Mark areas to redact first")
            redact(src, out, areas)
            mapping = None
        else:
            specs = [ops.PageSpec(int(x["source"]), int(x.get("rotate", 0))) for x in p["pages"]]
            mapping = ops.organize(src, out, specs)
        self._progress(50)

        stored = self._store(out, tmp / "processed", info.document_id, number)
        self._progress(90)
        result = self._commit_version(stored, base_id, mapping, summary)
        if info.job_type is JobType.REDACT and p.get("purge_history", True):
            self._purge_older(result)
        payload = {"job_id": self.job_id, "document_id": info.document_id, **result}
        self.d.publish(self._channels(), "job.completed", payload)
        self.d.publish([doc_channel(info.document_id)], "document.version_created", payload)
        log.info("pdf_op_succeeded", job_id=str(self.job_id), version=number)

    def _commit_version(
        self, stored: Stored, base_id: str, mapping: ops.PageMap | None, summary: str
    ) -> dict[str, Any]:
        assert self.info  # noqa: S101
        info = self.info
        with self.d.session() as s:
            doc = s.get(Document, info.document_id, with_for_update=True)
            if doc is None or doc.deleted_at is not None:
                raise JobCancelledError
            if str(doc.current_version_id) != base_id:
                raise VersionConflictError
            version = self._add_version(
                s, stored, created_by=info.user_id, job_id=self.job_id, summary=summary
            )
            page_count = len(stored.processed.extract.pages)
            consumed = (
                frozenset({AnnotationType.REDACTION})
                if info.job_type is JobType.REDACT
                else frozenset()
            )
            moved, removed = self._migrate(
                s, doc.id, base_id, version.id, mapping, page_count, consumed
            )
            doc.current_version_id = version.id
            doc.page_count = page_count
            doc.size_bytes = stored.processed.size_bytes
            doc.is_scanned = stored.processed.extract.is_scanned
            doc.status = DocumentStatus.READY
            result: dict[str, Any] = {
                "version_id": str(version.id),
                "version_number": version.version_number,
                "page_count": page_count,
                "annotations_moved": moved,
                "annotations_removed": removed,
            }
            self._succeed(s, result)
            self._log(
                s,
                "document.version_created",
                doc.id,
                {"version": version.version_number, "job_type": info.job_type.value},
            )
        return result

    @staticmethod
    def _migrate(
        s: Session,
        document_id: uuid.UUID,
        base_id: str,
        new_version_id: uuid.UUID,
        mapping: ops.PageMap | None,
        page_count: int,
        consumed: frozenset[AnnotationType] = frozenset(),
    ) -> tuple[int, int]:
        """Move the base version's annotations and page threads onto the new version."""

        def target(index: int) -> int | None:
            if mapping is None:
                return index if index < page_count else None
            return mapping.get(index)

        now = _now()
        moved = removed = 0
        rows = s.scalars(
            select(Annotation)
            .where(
                Annotation.document_id == document_id,
                Annotation.version_id == uuid.UUID(base_id),
                Annotation.deleted_at.is_(None),
            )
            .with_for_update()
        )
        for a in rows:
            new = target(a.page_index)
            a.version_id = new_version_id
            a.rev += 1
            a.updated_at = now
            if new is None or a.type in consumed:
                a.deleted_at = now
                removed += 1
            else:
                a.page_index = new
                moved += 1
        threads = s.scalars(
            select(CommentThread).where(
                CommentThread.document_id == document_id, CommentThread.page_index.is_not(None)
            )
        )
        for t in threads:
            assert t.page_index is not None  # noqa: S101
            t.page_index = target(t.page_index)
            t.updated_at = now
        return moved, removed

    def _redaction_areas(self, version_id: uuid.UUID) -> dict[int, list[list[float]]]:
        assert self.info  # noqa: S101
        areas: dict[int, list[list[float]]] = defaultdict(list)
        with self.d.session() as s:
            for a in s.scalars(
                select(Annotation).where(
                    Annotation.document_id == self.info.document_id,
                    Annotation.version_id == version_id,
                    Annotation.type == AnnotationType.REDACTION,
                    Annotation.deleted_at.is_(None),
                )
            ):
                for r in a.geometry.get("rects", []):
                    if isinstance(r, list) and len(r) == 4:
                        areas[a.page_index].append([float(v) for v in r])
        return dict(areas)

    def _purge_older(self, result: dict[str, Any]) -> None:
        """After a redaction, earlier versions and exports still hold the removed content:
        delete them (backend D-057). Rows go in one transaction, objects after it."""
        assert self.info  # noqa: S101
        info = self.info
        keep = uuid.UUID(str(result["version_id"]))
        with self.d.session() as s:
            older = list(
                s.scalars(
                    select(DocumentVersion).where(
                        DocumentVersion.document_id == info.document_id,
                        DocumentVersion.id != keep,
                    )
                )
            )
            numbers = [v.version_number for v in older]
            objects = [v.storage_key for v in older]
            for v in older:
                s.delete(v)
            self._log(s, "document.history_purged", info.document_id, {"versions": numbers})
            job = s.get(ProcessingJob, self.job_id)
            if job is not None and job.result is not None:
                job.result = {**job.result, "purged_versions": numbers}
        for key in objects:
            self.d.storage.delete_object(key)
        prefix = keys.document_prefix(info.workspace_id, info.document_id)
        for n in numbers:
            self.d.storage.delete_prefix(f"{prefix}v/{n}/")
        self.d.storage.delete_prefix(keys.export_prefix(info.workspace_id, info.document_id))
        result["purged_versions"] = numbers

    # ------------------------------------------------------------ new documents

    def _new_documents(self, tmp: Path) -> None:
        assert self.info  # noqa: S101
        info, p = self.info, self.info.params
        outputs: list[dict[str, str]] = list(p["outputs"])
        files: list[Path] = []
        if info.job_type is JobType.MERGE:
            parts = []
            for i, part in enumerate(p["parts"]):
                path = self._download(part["version_id"], tmp / f"part-{i}.pdf")
                parts.append((path, part.get("pages")))
            files.append(tmp / "out-0.pdf")
            ops.merge(parts, files[0])
        else:
            src = self._download(p["version_id"], tmp / "src.pdf")
            groups: list[list[int]] = (
                [list(p["pages"])] if info.job_type is JobType.EXTRACT_PAGES else p["groups"]
            )
            for i, group in enumerate(groups):
                files.append(tmp / f"out-{i}.pdf")
                ops.select(src, files[-1], group)
        if len(files) != len(outputs):
            raise PermanentError("The job's outputs don't match its page groups")
        self._progress(40)

        stored: list[Stored] = []
        for i, (path, out) in enumerate(zip(files, outputs, strict=True)):
            target = uuid.UUID(out["document_id"])
            stored.append(self._store(path, tmp / f"processed-{i}", target, 1))
            self._progress(40 + int(50 * (i + 1) / len(files)))

        created: list[dict[str, Any]] = []
        with self.d.session() as s:
            folder_id = p.get("folder_id")
            for st, out in zip(stored, outputs, strict=True):
                doc = s.get(Document, st.document_id)
                if doc is None:  # first attempt to get here; a retry finds it already made
                    doc = Document(
                        id=st.document_id,
                        workspace_id=uuid.UUID(str(p.get("workspace_id") or info.workspace_id)),
                        folder_id=uuid.UUID(folder_id) if folder_id else None,
                        owner_id=info.user_id,
                        name=out["name"],
                        status=DocumentStatus.PROCESSING,
                        mime_type="application/pdf",
                        is_scanned=False,
                        deleted_at=None,
                    )
                    s.add(doc)
                    s.flush()
                version = self._add_version(
                    s,
                    st,
                    created_by=info.user_id,
                    job_id=self.job_id,
                    summary=f"Created by {info.job_type.value.replace('_', ' ')}",
                )
                doc.current_version_id = version.id
                doc.page_count = len(st.processed.extract.pages)
                doc.size_bytes = st.processed.size_bytes
                doc.is_scanned = st.processed.extract.is_scanned
                doc.status = DocumentStatus.READY
                self._log(s, "document.created", doc.id, {"from_job": info.job_type.value})
                created.append(
                    {"document_id": str(doc.id), "name": doc.name, "page_count": doc.page_count}
                )
            result = {"documents": created}
            self._succeed(s, result)
        payload = {"job_id": self.job_id, "document_id": info.document_id, **result}
        self.d.publish(self._channels(), "job.completed", payload)
        log.info("pdf_op_succeeded", job_id=str(self.job_id), documents=len(created))

    # ------------------------------------------------------------ export

    def _export(self, tmp: Path) -> None:
        assert self.info  # noqa: S101
        info, p = self.info, self.info.params
        src = self._download(p["version_id"], tmp / "src.pdf")
        annotations = self._export_annotations(uuid.UUID(str(p["version_id"])))
        self._progress(40)
        out = tmp / "export.pdf"
        report = export_with_annotations(
            src,
            out,
            annotations,
            flatten=bool(p.get("flatten")),
            form_values=self._form_values(),
        )
        if p.get("protected"):
            password = job_secrets.read(self.job_id, "password")
            if password is None:
                raise PdfRejectedError(
                    "password_expired", "The export waited too long; start it again"
                )
            locked = tmp / "export-locked.pdf"
            encrypt(out, locked, password)
            out = locked
        key = keys.export_key(info.workspace_id, info.document_id, self.job_id)
        self.d.storage.upload_file(str(out), key)
        result = {
            "export_key": key,
            "file_name": str(p.get("file_name") or "export.pdf"),
            "flatten": bool(p.get("flatten")),
            "annotations": report.written,
            "skipped": report.skipped,
            "protected": bool(p.get("protected")),
        }
        with self.d.session() as s:
            self._succeed(s, result)
            self._log(s, "document.exported", info.document_id, {"flatten": result["flatten"]})
        public = {k: v for k, v in result.items() if k != "export_key"}
        self.d.publish(
            self._channels(),
            "job.completed",
            {"job_id": self.job_id, "document_id": info.document_id, **public},
        )

    def _form_values(self) -> dict[str, FieldValue]:
        assert self.info  # noqa: S101
        with self.d.session() as s:
            rows = s.execute(
                select(FormValue.name, FormValue.value).where(
                    FormValue.document_id == self.info.document_id
                )
            ).all()
        return {name: value for name, value in rows if isinstance(value, (str, bool))}

    def _export_annotations(self, version_id: uuid.UUID) -> list[ExportAnnotation]:
        assert self.info  # noqa: S101
        with self.d.session() as s:
            rows = s.execute(
                select(Annotation, User.name)
                .join(User, User.id == Annotation.user_id)
                .where(
                    Annotation.document_id == self.info.document_id,
                    Annotation.version_id == version_id,
                    Annotation.deleted_at.is_(None),
                )
                .order_by(Annotation.page_index, Annotation.created_at)
            ).all()
            comments: dict[uuid.UUID, list[tuple[str, str]]] = defaultdict(list)
            ids = [a.id for a, _ in rows]
            if ids:
                for annotation_id, author, body in s.execute(
                    select(CommentThread.annotation_id, User.name, Comment.body)
                    .join(Comment, Comment.thread_id == CommentThread.id)
                    .join(User, User.id == Comment.user_id)
                    .where(CommentThread.annotation_id.in_(ids), Comment.deleted_at.is_(None))
                    .order_by(Comment.created_at)
                ):
                    if annotation_id is not None:
                        comments[annotation_id].append((author, body))
            return [
                ExportAnnotation(
                    page_index=a.page_index,
                    type=a.type.value,
                    geometry=a.geometry,
                    style=a.style or {},
                    content=a.content,
                    author=author,
                    comments=tuple(comments.get(a.id, ())),
                )
                for a, author in rows
            ]
