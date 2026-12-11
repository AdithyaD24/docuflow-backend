"""Authorization policy: `can(grants, action)` (spec §11).

Pure functions, no I/O: loaders in `app.permissions.resolver` gather a subject's grants on a
resource, and this module decides. Effective document permission is
max(workspace role mapping, document permission, share link), as the spec requires.

The capability ladder for documents is viewer < commenter < editor < owner.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum, StrEnum

from app.core.errors import ForbiddenError, NotFoundError
from app.models.enums import DocumentRole, ShareLinkRole, WorkspaceRole


class Level(IntEnum):
    NONE = 0
    VIEWER = 1
    COMMENTER = 2
    EDITOR = 3
    ADMIN = 4  # workspace administration only
    OWNER = 5


class Action(StrEnum):
    # Workspace
    WORKSPACE_READ = "workspace.read"
    WORKSPACE_UPDATE = "workspace.update"
    WORKSPACE_DELETE = "workspace.delete"
    WORKSPACE_MANAGE_MEMBERS = "workspace.manage_members"
    WORKSPACE_CREATE_CONTENT = "workspace.create_content"  # upload, create folders
    # Document
    DOCUMENT_READ = "document.read"
    DOCUMENT_DOWNLOAD = "document.download"
    DOCUMENT_USE_AI = "document.use_ai"
    DOCUMENT_COMMENT = "document.comment"
    DOCUMENT_ANNOTATE = "document.annotate"
    DOCUMENT_SIGN = "document.sign"
    DOCUMENT_EDIT = "document.edit"  # rename, move, page ops, versions, OCR, compress
    DOCUMENT_REDACT = "document.redact"
    DOCUMENT_SHARE = "document.share"  # permissions + share links
    DOCUMENT_DELETE = "document.delete"


WORKSPACE_ACTIONS = frozenset(a for a in Action if a.value.startswith("workspace."))
DOCUMENT_ACTIONS = frozenset(a for a in Action if a.value.startswith("document."))

REQUIRED_LEVEL: dict[Action, Level] = {
    Action.WORKSPACE_READ: Level.VIEWER,
    Action.WORKSPACE_CREATE_CONTENT: Level.EDITOR,
    Action.WORKSPACE_MANAGE_MEMBERS: Level.ADMIN,
    Action.WORKSPACE_UPDATE: Level.ADMIN,
    Action.WORKSPACE_DELETE: Level.OWNER,
    Action.DOCUMENT_READ: Level.VIEWER,
    Action.DOCUMENT_DOWNLOAD: Level.VIEWER,
    Action.DOCUMENT_USE_AI: Level.VIEWER,
    Action.DOCUMENT_COMMENT: Level.COMMENTER,
    Action.DOCUMENT_ANNOTATE: Level.COMMENTER,
    Action.DOCUMENT_SIGN: Level.EDITOR,
    Action.DOCUMENT_EDIT: Level.EDITOR,
    Action.DOCUMENT_REDACT: Level.EDITOR,
    Action.DOCUMENT_SHARE: Level.OWNER,
    Action.DOCUMENT_DELETE: Level.OWNER,
}

WORKSPACE_ROLE_LEVEL: dict[WorkspaceRole, Level] = {
    WorkspaceRole.OWNER: Level.OWNER,
    WorkspaceRole.ADMIN: Level.ADMIN,
    WorkspaceRole.EDITOR: Level.EDITOR,
    WorkspaceRole.VIEWER: Level.VIEWER,
}

# How a workspace role carries over to the documents inside it. Admins manage every document.
WORKSPACE_ROLE_TO_DOCUMENT_LEVEL: dict[WorkspaceRole, Level] = {
    WorkspaceRole.OWNER: Level.OWNER,
    WorkspaceRole.ADMIN: Level.OWNER,
    WorkspaceRole.EDITOR: Level.EDITOR,
    WorkspaceRole.VIEWER: Level.VIEWER,
}

DOCUMENT_ROLE_LEVEL: dict[DocumentRole, Level] = {
    DocumentRole.OWNER: Level.OWNER,
    DocumentRole.EDITOR: Level.EDITOR,
    DocumentRole.COMMENTER: Level.COMMENTER,
    DocumentRole.VIEWER: Level.VIEWER,
}

SHARE_LINK_ROLE_LEVEL: dict[ShareLinkRole, Level] = {
    ShareLinkRole.VIEWER: Level.VIEWER,
    ShareLinkRole.COMMENTER: Level.COMMENTER,
}


@dataclass(frozen=True, slots=True)
class WorkspaceGrants:
    role: WorkspaceRole | None = None

    @property
    def level(self) -> Level:
        return WORKSPACE_ROLE_LEVEL[self.role] if self.role else Level.NONE


@dataclass(frozen=True, slots=True)
class DocumentGrants:
    """Everything that may give a subject access to one document."""

    is_owner: bool = False
    workspace_role: WorkspaceRole | None = None
    document_role: DocumentRole | None = None
    share_link_role: ShareLinkRole | None = None

    @property
    def level(self) -> Level:
        levels = [Level.NONE]
        if self.is_owner:
            levels.append(Level.OWNER)
        if self.workspace_role:
            levels.append(WORKSPACE_ROLE_TO_DOCUMENT_LEVEL[self.workspace_role])
        if self.document_role:
            levels.append(DOCUMENT_ROLE_LEVEL[self.document_role])
        if self.share_link_role:
            levels.append(SHARE_LINK_ROLE_LEVEL[self.share_link_role])
        return max(levels)


Grants = WorkspaceGrants | DocumentGrants


def can(grants: Grants, action: Action) -> bool:
    if isinstance(grants, WorkspaceGrants) and action not in WORKSPACE_ACTIONS:
        return False
    if isinstance(grants, DocumentGrants) and action not in DOCUMENT_ACTIONS:
        return False
    return grants.level >= REQUIRED_LEVEL[action]


def authorize(grants: Grants, action: Action, *, resource: str = "resource") -> None:
    """Raise unless allowed.

    Subjects with no access at all get **404**, so a resource's existence never leaks (IDOR).
    Subjects who can see the resource but not perform the action get **403**.
    """
    if can(grants, action):
        return
    if grants.level == Level.NONE:
        raise NotFoundError(f"{resource.capitalize()} not found", code=f"{resource}_not_found")
    raise ForbiddenError(
        f"You don't have permission to perform '{action.value}'", code="permission_denied"
    )
