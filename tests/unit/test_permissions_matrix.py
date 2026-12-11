"""Role × action matrix (Phase 1 acceptance). The expected tables are written out by hand, not
derived from the policy, so a change to the policy must be a deliberate change here too."""

from __future__ import annotations

import pytest

from app.core.errors import ForbiddenError, NotFoundError
from app.models.enums import DocumentRole, ShareLinkRole, WorkspaceRole
from app.permissions import Action, DocumentGrants, WorkspaceGrants, authorize, can
from app.permissions.policy import DOCUMENT_ACTIONS, REQUIRED_LEVEL, WORKSPACE_ACTIONS

A = Action
W = WorkspaceRole

WORKSPACE_MATRIX: dict[W | None, set[Action]] = {
    None: set(),
    W.VIEWER: {A.WORKSPACE_READ},
    W.EDITOR: {A.WORKSPACE_READ, A.WORKSPACE_CREATE_CONTENT},
    W.ADMIN: {
        A.WORKSPACE_READ,
        A.WORKSPACE_CREATE_CONTENT,
        A.WORKSPACE_MANAGE_MEMBERS,
        A.WORKSPACE_UPDATE,
    },
    W.OWNER: set(WORKSPACE_ACTIONS),
}

READ = {A.DOCUMENT_READ, A.DOCUMENT_DOWNLOAD, A.DOCUMENT_USE_AI}
COMMENT = READ | {A.DOCUMENT_COMMENT, A.DOCUMENT_ANNOTATE}
EDIT = COMMENT | {A.DOCUMENT_EDIT, A.DOCUMENT_SIGN, A.DOCUMENT_REDACT}
OWN = set(DOCUMENT_ACTIONS)

DOCUMENT_ROLE_MATRIX: dict[DocumentRole | None, set[Action]] = {
    None: set(),
    DocumentRole.VIEWER: READ,
    DocumentRole.COMMENTER: COMMENT,
    DocumentRole.EDITOR: EDIT,
    DocumentRole.OWNER: OWN,
}

WORKSPACE_ROLE_ON_DOCUMENTS: dict[W, set[Action]] = {
    W.VIEWER: READ,
    W.EDITOR: EDIT,
    W.ADMIN: OWN,
    W.OWNER: OWN,
}

SHARE_LINK_MATRIX: dict[ShareLinkRole, set[Action]] = {
    ShareLinkRole.VIEWER: READ,
    ShareLinkRole.COMMENTER: COMMENT,
}


def test_every_action_has_a_required_level() -> None:
    assert set(REQUIRED_LEVEL) == set(Action)
    assert set(Action) == WORKSPACE_ACTIONS | DOCUMENT_ACTIONS


@pytest.mark.parametrize("role", list(WORKSPACE_MATRIX))
@pytest.mark.parametrize("action", sorted(WORKSPACE_ACTIONS))
def test_workspace_matrix(role: W | None, action: Action) -> None:
    assert can(WorkspaceGrants(role=role), action) is (action in WORKSPACE_MATRIX[role])


@pytest.mark.parametrize("role", list(DOCUMENT_ROLE_MATRIX))
@pytest.mark.parametrize("action", sorted(DOCUMENT_ACTIONS))
def test_document_role_matrix(role: DocumentRole | None, action: Action) -> None:
    grants = DocumentGrants(document_role=role)
    assert can(grants, action) is (action in DOCUMENT_ROLE_MATRIX[role])


@pytest.mark.parametrize("role", list(WORKSPACE_ROLE_ON_DOCUMENTS))
@pytest.mark.parametrize("action", sorted(DOCUMENT_ACTIONS))
def test_workspace_role_on_documents(role: W, action: Action) -> None:
    grants = DocumentGrants(workspace_role=role)
    assert can(grants, action) is (action in WORKSPACE_ROLE_ON_DOCUMENTS[role])


@pytest.mark.parametrize("role", list(SHARE_LINK_MATRIX))
@pytest.mark.parametrize("action", sorted(DOCUMENT_ACTIONS))
def test_share_link_matrix(role: ShareLinkRole, action: Action) -> None:
    grants = DocumentGrants(share_link_role=role)
    assert can(grants, action) is (action in SHARE_LINK_MATRIX[role])


@pytest.mark.parametrize("action", sorted(DOCUMENT_ACTIONS))
def test_document_owner_can_do_everything(action: Action) -> None:
    assert can(DocumentGrants(is_owner=True), action)


def test_effective_permission_is_the_max_of_all_sources() -> None:
    # Workspace viewer, but an explicit editor grant on this document → editor.
    grants = DocumentGrants(workspace_role=W.VIEWER, document_role=DocumentRole.EDITOR)
    assert can(grants, A.DOCUMENT_EDIT)
    # Commenter link doesn't downgrade a workspace editor.
    grants = DocumentGrants(workspace_role=W.EDITOR, share_link_role=ShareLinkRole.COMMENTER)
    assert can(grants, A.DOCUMENT_REDACT)


def test_viewer_cannot_annotate() -> None:
    """Spec Phase 7 acceptance, enforced at the policy level from day one."""
    assert not can(DocumentGrants(document_role=DocumentRole.VIEWER), A.DOCUMENT_ANNOTATE)
    assert not can(DocumentGrants(share_link_role=ShareLinkRole.VIEWER), A.DOCUMENT_ANNOTATE)


def test_grant_kinds_do_not_cross() -> None:
    assert not can(WorkspaceGrants(role=W.OWNER), A.DOCUMENT_READ)
    assert not can(DocumentGrants(is_owner=True), A.WORKSPACE_READ)


def test_authorize_hides_existence_from_outsiders() -> None:
    with pytest.raises(NotFoundError) as exc:
        authorize(WorkspaceGrants(), A.WORKSPACE_READ, resource="workspace")
    assert exc.value.code == "workspace_not_found"


def test_authorize_forbids_insiders_without_the_right() -> None:
    with pytest.raises(ForbiddenError):
        authorize(WorkspaceGrants(role=W.VIEWER), A.WORKSPACE_MANAGE_MEMBERS)
    authorize(WorkspaceGrants(role=W.ADMIN), A.WORKSPACE_MANAGE_MEMBERS)  # no raise
