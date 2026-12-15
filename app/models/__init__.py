"""Import every model so `Base.metadata` is complete (Alembic autogenerate relies on this)."""

from app.db.base import Base
from app.models.activity import ActivityLog, Notification
from app.models.ai import AIConversation, AIMessage, DocChunk
from app.models.annotation import Annotation, Comment, CommentThread, Signature
from app.models.document import (
    Document,
    DocumentPage,
    DocumentPermission,
    DocumentVersion,
    ShareLink,
)
from app.models.form import FormField, FormValue
from app.models.job import ProcessingJob
from app.models.user import RefreshToken, User
from app.models.workspace import Folder, Workspace, WorkspaceMember

__all__ = [
    "AIConversation",
    "AIMessage",
    "ActivityLog",
    "Annotation",
    "Base",
    "Comment",
    "CommentThread",
    "DocChunk",
    "Document",
    "DocumentPage",
    "DocumentPermission",
    "DocumentVersion",
    "Folder",
    "FormField",
    "FormValue",
    "Notification",
    "ProcessingJob",
    "RefreshToken",
    "ShareLink",
    "Signature",
    "User",
    "Workspace",
    "WorkspaceMember",
]
