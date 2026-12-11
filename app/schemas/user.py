from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import Field

from app.models import User
from app.schemas.common import APIModel


class UserOut(APIModel):
    id: uuid.UUID
    email: str
    name: str
    email_verified: bool = Field(description="Whether the email address has been confirmed")
    created_at: datetime

    @classmethod
    def from_user(cls, user: User) -> UserOut:
        return cls(
            id=user.id,
            email=user.email,
            name=user.name,
            email_verified=user.email_verified_at is not None,
            created_at=user.created_at,
        )
