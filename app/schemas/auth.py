from __future__ import annotations

from typing import Annotated, Literal

from pydantic import EmailStr, Field, StringConstraints

from app.schemas.common import APIModel
from app.schemas.user import UserOut

# NIST SP 800-63B: length over composition rules. Upper bound caps hashing cost.
Password = Annotated[str, Field(min_length=10, max_length=128)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Token = Annotated[str, Field(min_length=1, max_length=4096)]


class RegisterRequest(APIModel):
    email: EmailStr
    name: Name
    password: Password


class LoginRequest(APIModel):
    email: EmailStr
    password: Annotated[str, Field(min_length=1, max_length=128)]


class TokenResponse(APIModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"  # noqa: S105 — OAuth2 token type, not a secret
    expires_in: int = Field(description="Access token lifetime in seconds")
    user: UserOut


class VerifyEmailRequest(APIModel):
    token: Token


class ForgotPasswordRequest(APIModel):
    email: EmailStr


class ResetPasswordRequest(APIModel):
    token: Token
    new_password: Password
