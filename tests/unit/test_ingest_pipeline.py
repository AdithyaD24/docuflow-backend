"""The whole ingest pipeline on real PDFs (sanitize, extract, thumbnails) with fake DB/S3/AV."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import cast

import pytest

from app.core.config import Settings
from app.db.uuid7 import uuid7
from app.models import (
    ActivityLog,
    Document,
    DocumentPage,
    DocumentVersion,
    Notification,
    ProcessingJob,
)
from app.models.enums import DocumentStatus, JobStatus, JobType
from app.storage import keys
from app.worker.pipelines.ingest import IngestDeps, IngestRun, SessionFactory
from tests import pdf_factory as f
from tests.fakes_worker import FakeBus, FakeDatabase, FakeScanner, FakeWorkerStorage

EICAR = rb"X5O!P%@AP[4\PZX54(P^)7CC)7}$" + rb"EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"


class World:
    def __init__(self, tmp: Path, settings: Settings) -> None:
        self.tmp = tmp
        self.db = FakeDatabase()
        self.storage = FakeWorkerStorage(tmp)
        self.scanner = FakeScanner()
        self.bus = FakeBus()
        self.settings = settings
        self.ws, self.owner = uuid7(), uuid7()

    def deps(self, *, scanner: bool = True) -> IngestDeps:
        return IngestDeps(
            settings=self.settings,
            session=cast(SessionFactory, self.db.session),
            storage=self.storage,
            scanner=self.scanner if scanner else None,
            publish=self.bus,
        )

    def upload(
        self, data: bytes, *, status: JobStatus = JobStatus.QUEUED
    ) -> tuple[Document, ProcessingJob]:
        doc = self.db.put(
            Document(
                id=uuid7(),
                workspace_id=self.ws,
                owner_id=self.owner,
                name="contract.pdf",
                status=DocumentStatus.SCANNING,
                size_bytes=len(data),
                is_scanned=False,
                deleted_at=None,
                current_version_id=None,
            )
        )
        key = keys.upload_key(self.ws, doc.id)
        self.storage.objects[key] = data
        job = self.db.put(
            ProcessingJob(
                id=uuid7(),
                document_id=doc.id,
                user_id=self.owner,
                job_type=JobType.INGEST,
                status=status,
                progress=0,
                params={"upload_key": key},
                attempts=0,
            )
        )
        return doc, job

    def run(self, job: ProcessingJob, **kw: bool) -> None:
        IngestRun(job.id, self.deps(**kw)).run()


@pytest.fixture
def world(tmp_path: Path, settings: Settings) -> World:
    return World(tmp_path, settings)


def _pdf(world: World, name: str = "in.pdf", **kw: int) -> bytes:
    return f.text_pdf(world.tmp / name, **kw).read_bytes()


def test_happy_path(world: World) -> None:
    doc, job = world.upload(_pdf(world, pages=3, rotate_last=90))
    world.run(job)

    assert job.status is JobStatus.SUCCEEDED
    assert job.progress == 100
    assert job.attempts == 1
    assert job.result is not None
    assert job.result["page_count"] == 3
    assert doc.status is DocumentStatus.READY
    assert doc.page_count == 3
    assert not doc.is_scanned

    [version] = world.db.all(DocumentVersion)
    assert doc.current_version_id == version.id
    assert version.version_number == 1
    assert version.source_job_id == job.id
    assert version.storage_key == keys.version_key(world.ws, doc.id, 1, job.id)
    stored = world.tmp / "stored.pdf"
    stored.write_bytes(world.storage.objects[version.storage_key])
    f.assert_viewer_optimized(stored)

    pages = sorted(world.db.all(DocumentPage), key=lambda p: p.page_index)
    assert [p.page_index for p in pages] == [0, 1, 2]
    assert pages[2].rotation == 90
    assert "quarterly invoice" in (pages[0].text_content or "")
    for p in pages:
        assert p.thumbnail_key is not None
        assert world.storage.objects[p.thumbnail_key].startswith(b"\x89PNG")

    assert keys.upload_key(world.ws, doc.id) not in world.storage.objects  # raw upload removed
    assert world.scanner.scanned == 1
    assert [a.action for a in world.db.all(ActivityLog)] == ["document.uploaded"]
    types = world.bus.types()
    assert types[-2:] == ["job.completed", "document.ready"]
    assert "job.progress" in types
    progress = [p["progress"] for _, t, p in world.bus.events if t == "job.progress"]
    assert progress == sorted(progress)


def test_rerun_after_success_is_noop(world: World) -> None:
    _, job = world.upload(_pdf(world))
    world.run(job)
    events = len(world.bus.events)
    world.run(job)
    assert len(world.db.all(DocumentVersion)) == 1
    assert job.attempts == 1
    assert len(world.bus.events) == events


def test_eicar_is_quarantined(world: World) -> None:
    doc, job = world.upload(EICAR)
    world.run(job)
    assert doc.status is DocumentStatus.QUARANTINED
    assert job.status is JobStatus.FAILED
    assert job.result == {"code": "malware_detected", "signature": "Eicar-Test-Signature"}
    assert world.db.all(DocumentVersion) == []
    [note] = world.db.all(Notification)
    assert note.user_id == world.owner
    assert note.type == "document.quarantined"
    assert "job.failed" in world.bus.types()
    [(channel, pushed)] = [(c, d) for c, t, d in world.bus.events if t == "notification.new"]
    assert channel == [f"user:{world.owner}"]
    # Same shape as an inbox item, so the SPA can show it without refetching.
    assert pushed["id"] == str(note.id) and pushed["type"] == "document.quarantined"
    assert pushed["payload"] == note.payload and pushed["read_at"] is None


def test_malware_inside_a_real_pdf_is_quarantined(world: World) -> None:
    doc, job = world.upload(_pdf(world) + b"\n%" + EICAR)
    world.run(job)
    assert doc.status is DocumentStatus.QUARANTINED


@pytest.mark.parametrize(
    ("make", "code"),
    [
        (lambda w: f.encrypted_pdf(w.tmp / "e.pdf").read_bytes(), "encrypted"),
        (lambda w: b"MZ this is an exe", "not_a_pdf"),
        (lambda w: b"%PDF-1.7\n" + b"\x00junk" * 40, None),
    ],
    ids=["encrypted", "not-a-pdf", "garbage"],
)
def test_rejected_files_fail_with_a_code(world: World, make, code: str | None) -> None:  # type: ignore[no-untyped-def]
    doc, job = world.upload(make(world))
    world.run(job)
    assert doc.status is DocumentStatus.FAILED
    assert job.status is JobStatus.FAILED
    assert job.result is not None
    if code:
        assert job.result["code"] == code
    assert world.db.all(DocumentVersion) == []
    assert [n.type for n in world.db.all(Notification)] == ["document.failed"]


def test_page_limit(world: World) -> None:
    world.settings = world.settings.model_copy(update={"pdf_max_pages": 2})
    doc, job = world.upload(_pdf(world, pages=3))
    world.run(job)
    assert job.result == {"code": "too_many_pages"}
    assert doc.status is DocumentStatus.FAILED


def test_missing_upload(world: World) -> None:
    doc, job = world.upload(_pdf(world))
    world.storage.objects.clear()
    world.run(job)
    assert job.status is JobStatus.FAILED
    assert job.result == {"code": "processing_failed"}
    assert doc.status is DocumentStatus.FAILED


def test_oversized_object_is_rejected_before_download(world: World) -> None:
    world.settings = world.settings.model_copy(update={"upload_max_bytes": 100})
    _, job = world.upload(_pdf(world))
    world.run(job)
    assert job.result == {"code": "too_large"}
    assert world.scanner.scanned == 0


def test_scanned_document_is_flagged(world: World) -> None:
    doc, job = world.upload(f.image_only_pdf(world.tmp / "s.pdf").read_bytes())
    world.run(job)
    assert doc.status is DocumentStatus.READY
    assert doc.is_scanned
    assert job.result is not None
    assert job.result["is_scanned"] is True


def test_active_content_is_reported(world: World) -> None:
    _, job = world.upload(f.malicious_pdf(world.tmp / "m.pdf").read_bytes())
    world.run(job)
    assert job.status is JobStatus.SUCCEEDED
    assert job.result is not None
    assert job.result["removed_active_content"] >= 3


def test_cancelled_before_start_is_noop(world: World) -> None:
    doc, job = world.upload(_pdf(world), status=JobStatus.CANCELLED)
    world.run(job)
    assert doc.status is DocumentStatus.SCANNING
    assert world.scanner.scanned == 0


def test_cancel_mid_run_stops_and_fails_document(world: World) -> None:
    doc, job = world.upload(_pdf(world))
    real_scan = world.scanner.scan_file

    def scan_then_cancel(path: Path):  # type: ignore[no-untyped-def]
        job.status = JobStatus.CANCELLED  # user hit cancel while scanning
        return real_scan(path)

    world.scanner.scan_file = scan_then_cancel  # type: ignore[method-assign]
    world.run(job)
    assert job.status is JobStatus.CANCELLED
    assert doc.status is DocumentStatus.FAILED
    assert world.db.all(DocumentVersion) == []


def test_trashed_document_cancels_job(world: World) -> None:
    from datetime import UTC, datetime  # noqa: PLC0415

    doc, job = world.upload(_pdf(world))
    doc.deleted_at = datetime.now(UTC)
    world.run(job)
    assert job.status is JobStatus.CANCELLED


def test_scanner_disabled_still_processes(world: World) -> None:
    doc, job = world.upload(_pdf(world))
    world.run(job, scanner=False)
    assert doc.status is DocumentStatus.READY
    assert world.scanner.scanned == 0


def test_unknown_job_is_noop(world: World) -> None:
    IngestRun(uuid.uuid4(), world.deps()).run()
