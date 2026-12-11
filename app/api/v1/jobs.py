from __future__ import annotations

import uuid

from fastapi import APIRouter

from app.api.deps import CurrentUser, JobServiceDep
from app.schemas.common import Problem
from app.schemas.document import JobOut

router = APIRouter(prefix="/jobs", tags=["jobs"])
PROBLEMS: dict[int | str, dict[str, object]] = {s: {"model": Problem} for s in (401, 404, 409)}


@router.get("/{job_id}", response_model=JobOut, responses=PROBLEMS, summary="Status and progress")
async def get_job(job_id: uuid.UUID, user: CurrentUser, svc: JobServiceDep) -> JobOut:
    return JobOut.from_job(await svc.get(user, job_id))


@router.post("/{job_id}/cancel", response_model=JobOut, responses=PROBLEMS)
async def cancel_job(job_id: uuid.UUID, user: CurrentUser, svc: JobServiceDep) -> JobOut:
    return JobOut.from_job(await svc.cancel(user, job_id))
