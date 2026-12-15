"""Aggregates every /api/v1 router. Feature routers are added phase by phase (spec §16):

Phase 1: auth, users, workspaces  ✅
Phase 2: folders, documents (uploads, list, trash, download), jobs  ✅
Phase 4: annotations (+ XFDF), comment threads, mentions  ✅
Phase 5: realtime ticket, notifications  ✅
Phase 6: page operations, versions  ✅
Phase 7: permissions, share links, activity  ✅
Phase 8: search, signatures, forms, OCR  ✅
Phase 9: AI (summary, extraction, redaction suggestions, chat over SSE)  ✅
"""

from __future__ import annotations

from fastapi import APIRouter

from app.api.v1 import (
    ai,
    auth,
    documents,
    fill_sign,
    folders,
    jobs,
    meta,
    notifications,
    page_ops,
    realtime,
    sharing,
    users,
    workspaces,
)
from app.api.v1 import annotations as annotations_api

api_router = APIRouter()
api_router.include_router(meta.router)
api_router.include_router(auth.router)
api_router.include_router(users.router)
api_router.include_router(workspaces.router)
api_router.include_router(folders.router)
api_router.include_router(sharing.router)
api_router.include_router(fill_sign.router)
api_router.include_router(fill_sign.search_router)
api_router.include_router(page_ops.router)  # before documents: POST /documents/merge
api_router.include_router(documents.router)
api_router.include_router(jobs.router)
api_router.include_router(annotations_api.router)
api_router.include_router(annotations_api.comments_router)
api_router.include_router(notifications.router)
api_router.include_router(realtime.router)
api_router.include_router(ai.router)
