"""Demo data for local development (spec §15): `make seed` after `make dev`.

Creates three verified users, a shared workspace with each role, and the sample PDFs from
tests/fixtures/pdfs, processed by the real ingest pipeline (scan, sanitize, thumbnails, text).
Idempotent: re-running skips what already exists. Refuses to run outside local/test.
"""

from __future__ import annotations

import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from sqlalchemy import select  # noqa: E402

from app.core.config import Environment, get_settings  # noqa: E402
from app.core.security import hash_password  # noqa: E402
from app.db.session import sync_session  # noqa: E402
from app.db.uuid7 import uuid7  # noqa: E402
from app.models import (  # noqa: E402
    Document,
    ProcessingJob,
    User,
    Workspace,
    WorkspaceMember,
)
from app.models.enums import DocumentStatus, JobStatus, JobType, WorkspaceRole  # noqa: E402
from app.storage import keys, s3  # noqa: E402
from app.storage.bootstrap import ensure_bucket  # noqa: E402
from app.worker.pipelines.ingest import IngestRun  # noqa: E402
from app.worker.tasks.ingest import default_deps  # noqa: E402

PASSWORD = "docuflow-demo"  # noqa: S105 — public demo accounts, local/test only
PEOPLE = [
    ("demo@docuflow.dev", "Dana Demo", WorkspaceRole.OWNER),
    ("alice@docuflow.dev", "Alice Editor", WorkspaceRole.EDITOR),
    ("bob@docuflow.dev", "Bob Viewer", WorkspaceRole.VIEWER),
]
SHARED_WORKSPACE = "Acme Legal (demo)"
FIXTURES = ROOT / "tests" / "fixtures" / "pdfs"
# The encrypted and malformed samples are rejected by ingest on purpose: they show the failure UI.
DOCUMENTS = [
    "small.pdf",
    "long-300-pages.pdf",
    "with-forms.pdf",
    "scanned.pdf",
    "encrypted-password-docuflow.pdf",
    "malformed.pdf",
]


def user(email: str, name: str) -> User:
    with sync_session() as s:
        found = s.scalar(select(User).where(User.email == email))
        if found is not None:
            return found
        u = User(
            id=uuid7(),
            email=email,
            name=name,
            password_hash=hash_password(PASSWORD),
            is_active=True,
            email_verified_at=datetime.now(UTC),
            avatar_key=None,
        )
        s.add(u)
        s.flush()
        ws = Workspace(id=uuid7(), name=f"{name}'s workspace", owner_id=u.id)
        s.add(ws)
        s.flush()
        s.add(WorkspaceMember(workspace_id=ws.id, user_id=u.id, role=WorkspaceRole.OWNER))
        return u


def shared_workspace(owner: User, members: list[tuple[User, WorkspaceRole]]) -> uuid.UUID:
    with sync_session() as s:
        ws = s.scalar(select(Workspace).where(Workspace.name == SHARED_WORKSPACE))
        if ws is None:
            ws = Workspace(id=uuid7(), name=SHARED_WORKSPACE, owner_id=owner.id)
            s.add(ws)
            s.flush()
        for member, role in [(owner, WorkspaceRole.OWNER), *members]:
            exists = s.get(WorkspaceMember, (ws.id, member.id))
            if exists is None:
                s.add(WorkspaceMember(workspace_id=ws.id, user_id=member.id, role=role))
        return ws.id


def document(owner: User, workspace_id: uuid.UUID, path: Path) -> str:
    with sync_session() as s:
        if s.scalar(
            select(Document.id).where(
                Document.workspace_id == workspace_id, Document.name == path.name
            )
        ):
            return "exists"
        doc = Document(
            id=uuid7(),
            workspace_id=workspace_id,
            folder_id=None,
            owner_id=owner.id,
            name=path.name,
            status=DocumentStatus.SCANNING,
            size_bytes=path.stat().st_size,
            mime_type="application/pdf",
            is_scanned=False,
            page_count=None,
            current_version_id=None,
            deleted_at=None,
        )
        s.add(doc)
        s.flush()
        key = keys.upload_key(workspace_id, doc.id)
        s3.upload_file(str(path), key)
        job = ProcessingJob(
            id=uuid7(),
            document_id=doc.id,
            user_id=owner.id,
            job_type=JobType.INGEST,
            status=JobStatus.QUEUED,
            progress=0,
            params={"upload_key": key},
            attempts=0,
        )
        s.add(job)
        job_id = job.id
    IngestRun(job_id, default_deps()).run()
    with sync_session() as s:
        done = s.get(ProcessingJob, job_id)
        return done.status.value if done else "?"


def main() -> None:
    settings = get_settings()
    if settings.environment not in (Environment.LOCAL, Environment.TEST):
        sys.exit("seed only runs with ENVIRONMENT=local or test")
    ensure_bucket(attempts=5)
    people = [(user(email, name), role) for email, name, role in PEOPLE]
    owner = people[0][0]
    ws = shared_workspace(owner, people[1:])
    print(f"workspace  {SHARED_WORKSPACE}")
    for u, role in people:
        print(f"user       {u.email:24} {role.value:9} password: {PASSWORD}")
    for name in DOCUMENTS:
        print(f"document   {name:34} {document(owner, ws, FIXTURES / name)}")
    print(f"\nSign in at {settings.frontend_url}/login")


if __name__ == "__main__":
    main()
