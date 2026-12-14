"""Domain errors and RFC 7807 problem+json handlers (spec §7).

Services raise `AppError` subclasses (no FastAPI imports there); the handlers registered in
`register_exception_handlers` turn them into `application/problem+json` responses:
`{type, title, status, detail, code, errors[]}`.
"""

from __future__ import annotations

from http import HTTPStatus
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.logging import get_logger

PROBLEM_JSON = "application/problem+json"
PROBLEM_TYPE_BASE = "https://docuflow.dev/problems/"

log = get_logger(__name__)


class AppError(Exception):
    """Base for every expected, user-facing error."""

    status: int = HTTPStatus.INTERNAL_SERVER_ERROR
    code: str = "internal_error"
    title: str = "Internal Server Error"

    def __init__(
        self,
        detail: str | None = None,
        *,
        code: str | None = None,
        errors: list[dict[str, Any]] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(detail or self.title)
        self.detail = detail
        if code is not None:
            self.code = code
        self.errors = errors or []
        self.headers = headers


class BadRequestError(AppError):
    status, code, title = HTTPStatus.BAD_REQUEST, "bad_request", "Bad Request"


class UnauthorizedError(AppError):
    status, code, title = HTTPStatus.UNAUTHORIZED, "unauthorized", "Unauthorized"


class ForbiddenError(AppError):
    status, code, title = HTTPStatus.FORBIDDEN, "forbidden", "Forbidden"


class NotFoundError(AppError):
    status, code, title = HTTPStatus.NOT_FOUND, "not_found", "Not Found"


class ConflictError(AppError):
    status, code, title = HTTPStatus.CONFLICT, "conflict", "Conflict"


class UnprocessableError(AppError):
    """Semantic validation that needs data the request schema can't see (e.g. a page count)."""

    status, code, title = (
        HTTPStatus.UNPROCESSABLE_ENTITY,
        "validation_error",
        "Validation Error",
    )


class PreconditionFailedError(AppError):
    status, code, title = (
        HTTPStatus.PRECONDITION_FAILED,
        "precondition_failed",
        "Precondition Failed",
    )


class PreconditionRequiredError(AppError):
    status, code, title = (
        HTTPStatus.PRECONDITION_REQUIRED,
        "precondition_required",
        "Precondition Required",
    )


class UnsupportedMediaTypeError(AppError):
    status, code, title = (
        HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
        "unsupported_media_type",
        "Unsupported Media Type",
    )


class NotImplementedYetError(AppError):
    status, code, title = HTTPStatus.NOT_IMPLEMENTED, "not_implemented", "Not Implemented"


class PayloadTooLargeError(AppError):
    status, code, title = HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "payload_too_large", "Too Large"


class RateLimitedError(AppError):
    status, code, title = HTTPStatus.TOO_MANY_REQUESTS, "rate_limited", "Too Many Requests"


class ServiceUnavailableError(AppError):
    status, code, title = (
        HTTPStatus.SERVICE_UNAVAILABLE,
        "service_unavailable",
        "Service Unavailable",
    )


def problem(
    status: int,
    *,
    code: str,
    title: str | None = None,
    detail: str | None = None,
    errors: list[dict[str, Any]] | None = None,
    instance: str | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "type": f"{PROBLEM_TYPE_BASE}{code}",
        "title": title or HTTPStatus(status).phrase,
        "status": status,
        "code": code,
        "detail": detail,
        "errors": errors or [],
    }
    if instance:
        body["instance"] = instance
    return body


def _response(body: dict[str, Any], headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse(body, status_code=body["status"], media_type=PROBLEM_JSON, headers=headers)


async def _app_error_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, AppError)  # noqa: S101 — registered for AppError only
    return _response(
        problem(
            exc.status,
            code=exc.code,
            title=exc.title,
            detail=exc.detail,
            errors=exc.errors,
            instance=request.url.path,
        ),
        exc.headers,
    )


async def _http_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, StarletteHTTPException)  # noqa: S101
    status = exc.status_code
    code = HTTPStatus(status).phrase.lower().replace(" ", "_").replace("-", "_")
    return _response(
        problem(status, code=code, detail=str(exc.detail), instance=request.url.path),
        dict(exc.headers) if exc.headers else None,
    )


async def _validation_error_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)  # noqa: S101
    errors = [
        {
            "loc": list(err.get("loc", ())),
            "msg": err.get("msg", ""),
            "type": err.get("type", ""),
        }
        for err in exc.errors()
    ]
    return _response(
        problem(
            HTTPStatus.UNPROCESSABLE_ENTITY,
            code="validation_error",
            title="Validation Error",
            detail="The request is invalid.",
            errors=errors,
            instance=request.url.path,
        )
    )


async def _unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
    log.exception("unhandled_error", path=request.url.path, exc_type=type(exc).__name__)
    return _response(
        problem(
            HTTPStatus.INTERNAL_SERVER_ERROR,
            code="internal_error",
            detail="An unexpected error occurred.",
            instance=request.url.path,
        )
    )


def register_exception_handlers(app: FastAPI) -> None:
    app.add_exception_handler(AppError, _app_error_handler)
    app.add_exception_handler(StarletteHTTPException, _http_exception_handler)
    app.add_exception_handler(RequestValidationError, _validation_error_handler)
    app.add_exception_handler(Exception, _unhandled_error_handler)
