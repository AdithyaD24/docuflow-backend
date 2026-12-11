"""Central authorization policy: `can(user, action, resource)` (spec §11).

Implemented in Phase 1. Every route and WS join must go through it; effective permission is
max(workspace role mapping, document permission, share link).
"""
