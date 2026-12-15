"""Password hashing, JWTs and opaque tokens (spec §11).

* Passwords: Argon2id (argon2-cffi defaults follow RFC 9106 recommendations).
* Access tokens: short-lived JWT (15 min) sent as a Bearer header.
* Refresh / share-link tokens: random opaque strings; only their SHA-256 is stored.
* Email-verification / password-reset tokens: purpose-bound JWTs. The reset token embeds a
  fingerprint of the current password hash, so it stops working once the password changes.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from app.core.config import Settings

_hasher = PasswordHasher()
# Verified against when the account doesn't exist, so login timing doesn't reveal accounts.
_DUMMY_HASH = _hasher.hash(secrets.token_urlsafe(16))


class TokenPurpose(StrEnum):
    ACCESS = "access"
    VERIFY_EMAIL = "verify_email"
    RESET_PASSWORD = "reset_password"  # noqa: S105 — a purpose label, not a secret
    SHARE = "share"  # anonymous viewing through a share link (subject = link id)


class InvalidTokenError(Exception):
    """Expired, malformed, wrongly-signed or wrong-purpose token."""


# ---------------------------------------------------------------- passwords


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, password_hash: str | None) -> bool:
    """Constant-ish time: always performs one Argon2 verification."""
    try:
        return _hasher.verify(password_hash or _DUMMY_HASH, password) and password_hash is not None
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def password_needs_rehash(password_hash: str) -> bool:
    return _hasher.check_needs_rehash(password_hash)


def password_fingerprint(password_hash: str | None) -> str:
    return hashlib.sha256((password_hash or "").encode()).hexdigest()[:16]


# ---------------------------------------------------------------- opaque tokens


def generate_opaque_token() -> str:
    return secrets.token_urlsafe(32)


def hash_opaque_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def constant_time_equals(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


# ---------------------------------------------------------------- JWTs


@dataclass(frozen=True, slots=True)
class TokenClaims:
    subject: uuid.UUID
    purpose: TokenPurpose
    expires_at: datetime
    extra: dict[str, Any]


def _now() -> datetime:
    return datetime.now(UTC)


def create_token(
    settings: Settings,
    *,
    subject: uuid.UUID,
    purpose: TokenPurpose,
    ttl_seconds: int,
    extra: dict[str, Any] | None = None,
) -> tuple[str, datetime]:
    now = _now()
    expires_at = now + timedelta(seconds=ttl_seconds)
    payload: dict[str, Any] = {
        **(extra or {}),
        "sub": str(subject),
        "typ": purpose.value,
        "iss": settings.jwt_issuer,
        "aud": settings.jwt_audience,
        "iat": int(now.timestamp()),
        "nbf": int(now.timestamp()),
        "exp": int(expires_at.timestamp()),
        "jti": secrets.token_hex(8),
    }
    token = jwt.encode(
        payload, settings.jwt_secret.get_secret_value(), algorithm=settings.jwt_algorithm
    )
    return token, expires_at


def decode_token(settings: Settings, token: str, *, purpose: TokenPurpose) -> TokenClaims:
    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret.get_secret_value(),
            algorithms=[settings.jwt_algorithm],  # pin: never trust the header's alg
            audience=settings.jwt_audience,
            issuer=settings.jwt_issuer,
            options={"require": ["exp", "iat", "sub", "typ", "iss", "aud"]},
        )
        if payload.get("typ") != purpose.value:
            raise InvalidTokenError("wrong token purpose")
        subject = uuid.UUID(payload["sub"])
    except (jwt.PyJWTError, ValueError, KeyError) as exc:
        raise InvalidTokenError(str(exc)) from exc
    reserved = {"sub", "typ", "iss", "aud", "iat", "nbf", "exp", "jti"}
    return TokenClaims(
        subject=subject,
        purpose=purpose,
        expires_at=datetime.fromtimestamp(payload["exp"], UTC),
        extra={k: v for k, v in payload.items() if k not in reserved},
    )
