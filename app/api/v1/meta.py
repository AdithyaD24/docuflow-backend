"""Public, unauthenticated service metadata. Lets the SPA discover feature flags."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from app import __version__
from app.core.config import Settings, get_settings

router = APIRouter(prefix="/meta", tags=["meta"])


class FeatureFlags(BaseModel):
    ai: bool


class MetaResponse(BaseModel):
    name: str
    version: str
    environment: str
    features: FeatureFlags
    upload_max_bytes: int


@router.get("", response_model=MetaResponse, summary="Service info and feature flags")
async def get_meta(settings: Annotated[Settings, Depends(get_settings)]) -> MetaResponse:
    return MetaResponse(
        name=settings.app_name,
        version=__version__,
        environment=settings.environment.value,
        features=FeatureFlags(ai=settings.ai_available),
        upload_max_bytes=settings.upload_max_bytes,
    )
