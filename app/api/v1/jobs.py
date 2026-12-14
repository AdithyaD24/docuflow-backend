from __future__ import annotations

import uuid

from fastapi import APIRouter

from app.api.deps import ClientInfoDep, CurrentUser, JobServiceDep, PageOpsServiceDep
from app.schemas.common import Problem
from app.schemas.document import JobOut
from app.schemas.page_ops import ExportDownloadOut

router = APIRouter(prefix="/jobs", tags=["jobs"])
PROBLEMS: dict[int | str, dict[str, object]] = {s: {"model": Problem} for s in (401, 404, 409)}


@router.get("/{job_id}", response_model=JobOut, responses=PROBLEMS, summary="Status and progress")
async def get_job(job_id: uuid.UUID, user: CurrentUser, svc: JobServiceDep) -> JobOut:
    return JobOut.from_job(await svc.get(user, job_id))


@router.post("/{job_id}/cancel", response_model=JobOut, responses=PROBLEMS)
async def cancel_job(job_id: uuid.UUID, user: CurrentUser, svc: JobServiceDep) -> JobOut:
    return JobOut.from_job(await svc.cancel(user, job_id))


@router.get(
    "/{job_id}/download",
    response_model=ExportDownloadOut,
    responses=PROBLEMS,
    summary="Presigned URL of a finished export job's file",
)
async def download_export(
    job_id: uuid.UUID, user: CurrentUser, svc: PageOpsServiceDep, client: ClientInfoDep
) -> ExportDownloadOut:
    d = await svc.export_download(user, job_id, ip=client.ip)
    return ExportDownloadOut(url=d.url, file_name=d.file_name, expires_in=d.expires_in)
