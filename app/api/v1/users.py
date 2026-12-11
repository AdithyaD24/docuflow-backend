from __future__ import annotations

from fastapi import APIRouter

from app.api.deps import CurrentUser
from app.schemas.common import Problem
from app.schemas.user import UserOut

router = APIRouter(prefix="/users", tags=["users"])


@router.get(
    "/me", response_model=UserOut, responses={401: {"model": Problem}}, summary="Current user"
)
async def me(user: CurrentUser) -> UserOut:
    return UserOut.from_user(user)
