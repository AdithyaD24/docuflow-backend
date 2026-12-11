"""Auth endpoints (spec §7). The access token is returned in the body (kept in memory by the
SPA); the refresh token lives in an httpOnly cookie scoped to /api/v1/auth. Cookie-authenticated
endpoints (refresh, logout) require a double-submit CSRF token (spec §11)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Cookie, Depends, Header, Response, status

from app.api.deps import AuthServiceDep, ClientInfoDep, SettingsDep, rate_limit
from app.core.config import Settings
from app.core.errors import ForbiddenError
from app.core.security import constant_time_equals, generate_opaque_token
from app.schemas.auth import (
    ForgotPasswordRequest,
    LoginRequest,
    RegisterRequest,
    ResetPasswordRequest,
    TokenResponse,
    VerifyEmailRequest,
)
from app.schemas.common import Problem
from app.schemas.user import UserOut
from app.services.auth import IssuedTokens

router = APIRouter(prefix="/auth", tags=["auth"])

REFRESH_COOKIE = "docuflow_refresh"
CSRF_COOKIE = "docuflow_csrf"
CSRF_HEADER = "X-CSRF-Token"
PROBLEMS: dict[int | str, dict[str, object]] = {
    s: {"model": Problem} for s in (400, 401, 403, 409, 422, 429)
}


def _refresh_cookie_path(settings: Settings) -> str:
    return f"{settings.api_v1_prefix}/auth"


def _set_session_cookies(response: Response, settings: Settings, tokens: IssuedTokens) -> None:
    max_age = settings.refresh_token_ttl_seconds
    response.set_cookie(
        REFRESH_COOKIE,
        tokens.refresh_token,
        max_age=max_age,
        httponly=True,
        secure=settings.secure_cookies,
        samesite="lax",
        path=_refresh_cookie_path(settings),
    )
    # Readable by the SPA, which echoes it in X-CSRF-Token (double-submit cookie pattern).
    response.set_cookie(
        CSRF_COOKIE,
        generate_opaque_token(),
        max_age=max_age,
        httponly=False,
        secure=settings.secure_cookies,
        samesite="lax",
        path="/",
    )
    response.headers["Cache-Control"] = "no-store"


def _clear_session_cookies(response: Response, settings: Settings) -> None:
    response.delete_cookie(REFRESH_COOKIE, path=_refresh_cookie_path(settings))
    response.delete_cookie(CSRF_COOKIE, path="/")


def _token_response(settings: Settings, tokens: IssuedTokens) -> TokenResponse:
    return TokenResponse(
        access_token=tokens.access_token,
        expires_in=settings.access_token_ttl_seconds,
        user=UserOut.from_user(tokens.user),
    )


def require_csrf(
    csrf_cookie: Annotated[str | None, Cookie(alias=CSRF_COOKIE)] = None,
    csrf_header: Annotated[str | None, Header(alias=CSRF_HEADER)] = None,
) -> None:
    if not csrf_cookie or not csrf_header or not constant_time_equals(csrf_cookie, csrf_header):
        raise ForbiddenError("Missing or invalid CSRF token", code="csrf_failed")


RefreshCookie = Annotated[str | None, Cookie(alias=REFRESH_COOKIE)]


@router.post(
    "/register",
    status_code=status.HTTP_201_CREATED,
    response_model=UserOut,
    responses=PROBLEMS,
    dependencies=[Depends(rate_limit("auth"))],
    summary="Create an account and send a verification email",
)
async def register(body: RegisterRequest, auth: AuthServiceDep) -> UserOut:
    user = await auth.register(email=body.email, name=body.name, password=body.password)
    return UserOut.from_user(user)


@router.post(
    "/login",
    response_model=TokenResponse,
    responses=PROBLEMS,
    dependencies=[Depends(rate_limit("auth"))],
    summary="Exchange credentials for an access token and a refresh cookie",
)
async def login(
    body: LoginRequest,
    response: Response,
    auth: AuthServiceDep,
    settings: SettingsDep,
    client: ClientInfoDep,
) -> TokenResponse:
    tokens = await auth.login(email=body.email, password=body.password, client=client)
    _set_session_cookies(response, settings, tokens)
    return _token_response(settings, tokens)


@router.post(
    "/refresh",
    response_model=TokenResponse,
    responses=PROBLEMS,
    dependencies=[Depends(require_csrf)],
    summary="Rotate the refresh cookie and get a new access token",
)
async def refresh(
    response: Response,
    auth: AuthServiceDep,
    settings: SettingsDep,
    client: ClientInfoDep,
    refresh_token: RefreshCookie = None,
) -> TokenResponse:
    tokens = await auth.refresh(refresh_token, client=client)
    _set_session_cookies(response, settings, tokens)
    return _token_response(settings, tokens)


@router.post(
    "/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=PROBLEMS,
    dependencies=[Depends(require_csrf)],
    summary="Revoke this session (its whole refresh-token family)",
)
async def logout(
    response: Response,
    auth: AuthServiceDep,
    settings: SettingsDep,
    refresh_token: RefreshCookie = None,
) -> Response:
    await auth.logout(refresh_token)
    _clear_session_cookies(response, settings)
    response.status_code = status.HTTP_204_NO_CONTENT
    return response


@router.post(
    "/verify-email",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=PROBLEMS,
    summary="Confirm an email address with the emailed token",
)
async def verify_email(body: VerifyEmailRequest, auth: AuthServiceDep) -> None:
    await auth.verify_email(body.token)


@router.post(
    "/forgot-password",
    status_code=status.HTTP_202_ACCEPTED,
    responses=PROBLEMS,
    dependencies=[Depends(rate_limit("auth"))],
    summary="Email a reset link (same response whether or not the account exists)",
)
async def forgot_password(body: ForgotPasswordRequest, auth: AuthServiceDep) -> dict[str, str]:
    await auth.request_password_reset(body.email)
    return {"status": "accepted"}


@router.post(
    "/reset-password",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=PROBLEMS,
    dependencies=[Depends(rate_limit("auth"))],
    summary="Set a new password with the emailed token; signs out every session",
)
async def reset_password(body: ResetPasswordRequest, auth: AuthServiceDep) -> None:
    await auth.reset_password(token=body.token, new_password=body.new_password)
