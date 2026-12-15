from __future__ import annotations

import time
import uuid

import jwt
import pytest
from pydantic import SecretStr

from app.core.config import Environment, Settings
from app.core.security import (
    InvalidTokenError,
    TokenPurpose,
    create_token,
    decode_token,
    hash_opaque_token,
    hash_password,
    password_fingerprint,
    verify_password,
)

UID = uuid.UUID("01900000-0000-7000-8000-000000000001")


def test_argon2id_roundtrip() -> None:
    h = hash_password("s3cret-passphrase")
    assert h.startswith("$argon2id$")
    assert verify_password("s3cret-passphrase", h)
    assert not verify_password("wrong", h)


def test_verify_without_hash_is_false() -> None:
    assert verify_password("anything", None) is False


def test_verify_with_garbage_hash_is_false() -> None:
    assert verify_password("anything", "not-a-hash") is False


def test_opaque_token_hash_is_stable_sha256() -> None:
    assert hash_opaque_token("abc") == hash_opaque_token("abc")
    assert len(hash_opaque_token("abc")) == 64


def test_password_fingerprint_changes_with_hash() -> None:
    assert password_fingerprint(hash_password("a" * 12)) != password_fingerprint(
        hash_password("a" * 12)
    )


def test_jwt_roundtrip(settings: Settings) -> None:
    token, _ = create_token(
        settings, subject=UID, purpose=TokenPurpose.ACCESS, ttl_seconds=60, extra={"x": 1}
    )
    claims = decode_token(settings, token, purpose=TokenPurpose.ACCESS)
    assert claims.subject == UID
    assert claims.extra == {"x": 1}


def test_jwt_purpose_is_enforced(settings: Settings) -> None:
    token, _ = create_token(
        settings, subject=UID, purpose=TokenPurpose.VERIFY_EMAIL, ttl_seconds=60
    )
    with pytest.raises(InvalidTokenError):
        decode_token(settings, token, purpose=TokenPurpose.ACCESS)


def test_jwt_expiry(settings: Settings) -> None:
    token, _ = create_token(settings, subject=UID, purpose=TokenPurpose.ACCESS, ttl_seconds=-1)
    with pytest.raises(InvalidTokenError):
        decode_token(settings, token, purpose=TokenPurpose.ACCESS)


def test_jwt_wrong_secret(settings: Settings) -> None:
    other = settings.model_copy(update={"jwt_secret": SecretStr("x" * 40)})
    token, _ = create_token(other, subject=UID, purpose=TokenPurpose.ACCESS, ttl_seconds=60)
    with pytest.raises(InvalidTokenError):
        decode_token(settings, token, purpose=TokenPurpose.ACCESS)


def test_jwt_alg_none_rejected(settings: Settings) -> None:
    now = int(time.time())
    forged = jwt.encode(
        {
            "sub": str(UID),
            "typ": "access",
            "iss": settings.jwt_issuer,
            "aud": settings.jwt_audience,
            "iat": now,
            "exp": now + 60,
        },
        key=None,  # type: ignore[arg-type]  # unsigned on purpose: alg "none"
        algorithm="none",
    )
    with pytest.raises(InvalidTokenError):
        decode_token(settings, forged, purpose=TokenPurpose.ACCESS)


@pytest.mark.parametrize("env", [Environment.STAGING, Environment.PRODUCTION])
def test_deployed_envs_refuse_default_secret(env: Environment) -> None:
    with pytest.raises(ValueError, match="JWT_SECRET"):
        Settings(environment=env)
    Settings(environment=env, jwt_secret=SecretStr("k" * 48))  # ok


def test_secure_cookies_default_by_environment() -> None:
    assert Settings(environment=Environment.LOCAL).secure_cookies is False
    prod = Settings(environment=Environment.PRODUCTION, jwt_secret=SecretStr("k" * 48))
    assert prod.secure_cookies is True
    assert Settings(cookie_secure=True).secure_cookies is True
