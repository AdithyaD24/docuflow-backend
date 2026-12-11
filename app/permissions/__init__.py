"""Central authorization policy: `can(grants, action)` (spec §11).

Every route and WS join must go through it. Grants are loaded by `app.permissions.resolver`.
"""

from app.permissions.policy import (
    Action,
    DocumentGrants,
    Grants,
    Level,
    WorkspaceGrants,
    authorize,
    can,
)

__all__ = ["Action", "DocumentGrants", "Grants", "Level", "WorkspaceGrants", "authorize", "can"]
