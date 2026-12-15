"""FastAPI dependencies: wiring of sessions → repositories → services, auth, rate limits."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.ai_quota import AIQuota
from app.core.config import Settings, get_settings
from app.core.errors import RateLimitedError, UnauthorizedError
from app.core.ratelimit import SlidingWindowRateLimiter
from app.core.redis import get_redis
from app.db.session import get_db_session
from app.models import User
from app.repositories.ai import AIRepository
from app.repositories.annotations import AnnotationRepository
from app.repositories.documents import DocumentRepository
from app.repositories.fill_sign import FormRepository, SearchRepository, SignatureRepository
from app.repositories.notifications import SqlNotificationRepository
from app.repositories.sharing import SharingRepository
from app.repositories.sql import (
    SqlRefreshTokenRepository,
    SqlUnitOfWork,
    SqlUserRepository,
    SqlWorkspaceRepository,
)
from app.schemas.pagination import DEFAULT_LIMIT, MAX_LIMIT
from app.services.ai import AIService
from app.services.annotations import AnnotationService
from app.services.auth import AuthService, ClientInfo
from app.services.documents import DocumentService
from app.services.fill_sign import FormsService, SearchService, SignatureService
from app.services.folders import FolderService
from app.services.gateways import (
    CeleryJobDispatcher,
    ChatStreamReader,
    EventPublisher,
    JobDispatcher,
    RedisChatStreamReader,
    RedisEventPublisher,
    S3UploadStorage,
    UploadStorage,
)
from app.services.jobs import JobService
from app.services.mail import CeleryMailer, Mailer
from app.services.notifications import NotificationService, Notifier
from app.services.page_ops import PageOpsService
from app.services.sharing import SharingService
from app.services.workspaces import WorkspaceService

SettingsDep = Annotated[Settings, Depends(get_settings)]
DBSession = Annotated[AsyncSession, Depends(get_db_session)]


def get_auth_service(session: DBSession, settings: SettingsDep) -> AuthService:
    return AuthService(
        settings=settings,
        uow=SqlUnitOfWork(session),
        users=SqlUserRepository(session),
        refresh_tokens=SqlRefreshTokenRepository(session),
        workspaces=SqlWorkspaceRepository(session),
        mailer=CeleryMailer(),
        invitations=SharingRepository(session),
    )


def get_event_publisher() -> EventPublisher:
    return RedisEventPublisher()


EventsDep = Annotated[EventPublisher, Depends(get_event_publisher)]


def get_mailer() -> Mailer:
    return CeleryMailer()


def get_notifier(
    settings: SettingsDep, events: EventsDep, mailer: Annotated[Mailer, Depends(get_mailer)]
) -> Notifier:
    return Notifier(events=events, mailer=mailer, frontend_url=settings.frontend_url)


NotifierDep = Annotated[Notifier, Depends(get_notifier)]


def get_workspace_service(session: DBSession, notifier: NotifierDep) -> WorkspaceService:
    return WorkspaceService(
        uow=SqlUnitOfWork(session),
        workspaces=SqlWorkspaceRepository(session),
        users=SqlUserRepository(session),
        notifications=SqlNotificationRepository(session),
        notifier=notifier,
    )


def get_notification_service(session: DBSession) -> NotificationService:
    return NotificationService(repo=SqlNotificationRepository(session), uow=SqlUnitOfWork(session))


def get_upload_storage() -> UploadStorage:
    return S3UploadStorage()


def get_dispatcher() -> JobDispatcher:
    return CeleryJobDispatcher()


def get_document_service(
    session: DBSession,
    settings: SettingsDep,
    storage: Annotated[UploadStorage, Depends(get_upload_storage)],
    dispatcher: Annotated[JobDispatcher, Depends(get_dispatcher)],
) -> DocumentService:
    return DocumentService(
        settings=settings,
        repo=DocumentRepository(session),
        uow=SqlUnitOfWork(session),
        storage=storage,
        dispatcher=dispatcher,
    )


def get_folder_service(session: DBSession) -> FolderService:
    return FolderService(repo=DocumentRepository(session), uow=SqlUnitOfWork(session))


def get_sharing_service(
    session: DBSession, settings: SettingsDep, notifier: NotifierDep
) -> SharingService:
    return SharingService(
        settings=settings,
        repo=SharingRepository(session),
        documents=DocumentRepository(session),
        users=SqlUserRepository(session),
        uow=SqlUnitOfWork(session),
        notifier=notifier,
    )


def get_page_ops_service(
    session: DBSession,
    settings: SettingsDep,
    storage: Annotated[UploadStorage, Depends(get_upload_storage)],
    dispatcher: Annotated[JobDispatcher, Depends(get_dispatcher)],
) -> PageOpsService:
    return PageOpsService(
        settings=settings,
        repo=DocumentRepository(session),
        uow=SqlUnitOfWork(session),
        dispatcher=dispatcher,
        storage=storage,
    )


def get_job_service(
    session: DBSession, dispatcher: Annotated[JobDispatcher, Depends(get_dispatcher)]
) -> JobService:
    return JobService(
        repo=DocumentRepository(session), uow=SqlUnitOfWork(session), dispatcher=dispatcher
    )


def get_annotation_service(
    session: DBSession, events: EventsDep, notifier: NotifierDep
) -> AnnotationService:
    return AnnotationService(
        repo=AnnotationRepository(session),
        documents=DocumentRepository(session),
        uow=SqlUnitOfWork(session),
        events=events,
        notifier=notifier,
    )


def get_forms_service(session: DBSession, events: EventsDep) -> FormsService:
    return FormsService(
        forms=FormRepository(session),
        documents=DocumentRepository(session),
        uow=SqlUnitOfWork(session),
        events=events,
    )


def get_signature_service(session: DBSession) -> SignatureService:
    return SignatureService(repo=SignatureRepository(session), uow=SqlUnitOfWork(session))


def get_search_service(session: DBSession) -> SearchService:
    return SearchService(repo=SearchRepository(session))


def get_ai_quota(settings: SettingsDep) -> AIQuota:
    return AIQuota(
        get_redis(),
        user_limit=settings.ai_monthly_tokens_per_user,
        workspace_limit=settings.ai_monthly_tokens_per_workspace,
    )


def get_chat_stream() -> ChatStreamReader:
    return RedisChatStreamReader()


def get_ai_service(
    session: DBSession,
    settings: SettingsDep,
    dispatcher: Annotated[JobDispatcher, Depends(get_dispatcher)],
    quota: Annotated[AIQuota, Depends(get_ai_quota)],
) -> AIService:
    return AIService(
        settings=settings,
        ai=AIRepository(session),
        documents=DocumentRepository(session),
        uow=SqlUnitOfWork(session),
        dispatcher=dispatcher,
        quota=quota,
    )


AIServiceDep = Annotated[AIService, Depends(get_ai_service)]
ChatStreamDep = Annotated[ChatStreamReader, Depends(get_chat_stream)]
AnnotationServiceDep = Annotated[AnnotationService, Depends(get_annotation_service)]
FormsServiceDep = Annotated[FormsService, Depends(get_forms_service)]
SignatureServiceDep = Annotated[SignatureService, Depends(get_signature_service)]
SearchServiceDep = Annotated[SearchService, Depends(get_search_service)]
AuthServiceDep = Annotated[AuthService, Depends(get_auth_service)]
DocumentServiceDep = Annotated[DocumentService, Depends(get_document_service)]
FolderServiceDep = Annotated[FolderService, Depends(get_folder_service)]
NotificationServiceDep = Annotated[NotificationService, Depends(get_notification_service)]
JobServiceDep = Annotated[JobService, Depends(get_job_service)]
PageOpsServiceDep = Annotated[PageOpsService, Depends(get_page_ops_service)]
SharingServiceDep = Annotated[SharingService, Depends(get_sharing_service)]
WorkspaceServiceDep = Annotated[WorkspaceService, Depends(get_workspace_service)]

_bearer = HTTPBearer(auto_error=False, description="Access token from /auth/login")


async def get_current_user(
    auth: AuthServiceDep,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> User:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise UnauthorizedError(
            "Authentication required",
            code="not_authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return await auth.user_from_access_token(credentials.credentials)


CurrentUser = Annotated[User, Depends(get_current_user)]


async def get_optional_user(
    auth: AuthServiceDep,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> User | None:
    """The signed-in user, or None for guests (share links). A bad token is still a 401."""
    if credentials is None or credentials.scheme.lower() != "bearer":
        return None
    return await auth.user_from_access_token(credentials.credentials)


OptionalUser = Annotated[User | None, Depends(get_optional_user)]


def client_info(request: Request) -> ClientInfo:
    # Behind the ALB, uvicorn/gunicorn run with --proxy-headers + trusted forwarded IPs.
    return ClientInfo(
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )


ClientInfoDep = Annotated[ClientInfo, Depends(client_info)]


def get_rate_limiter() -> SlidingWindowRateLimiter:
    return SlidingWindowRateLimiter(get_redis())


def rate_limit(
    scope: str, setting: str = "auth_rate_limit_per_minute"
) -> Callable[..., Awaitable[None]]:
    """Per-IP limit on a group of endpoints (spec §11: auth 5/min/IP)."""

    async def dependency(
        request: Request,
        settings: SettingsDep,
        limiter: Annotated[SlidingWindowRateLimiter, Depends(get_rate_limiter)],
    ) -> None:
        ip = request.client.host if request.client else "unknown"
        await _hit(limiter, f"{scope}:{ip}", int(getattr(settings, setting)))

    return dependency


def user_rate_limit(scope: str, setting: str) -> Callable[..., Awaitable[None]]:
    """Per-user limit (job starts, writes): one noisy account can't starve the workers."""

    async def dependency(
        user: CurrentUser,
        settings: SettingsDep,
        limiter: Annotated[SlidingWindowRateLimiter, Depends(get_rate_limiter)],
    ) -> None:
        await _hit(limiter, f"{scope}:user:{user.id}", int(getattr(settings, setting)))

    return dependency


async def _hit(limiter: SlidingWindowRateLimiter, key: str, limit: int) -> None:
    result = await limiter.hit(key, limit=limit, window_seconds=60)
    if not result.allowed:
        raise RateLimitedError(
            "Too many requests. Try again later.",
            headers={"Retry-After": str(result.retry_after)},
        )


JobRateLimit = Depends(user_rate_limit("jobs", "job_rate_limit_per_minute"))
WriteRateLimit = Depends(user_rate_limit("writes", "write_rate_limit_per_minute"))
ShareLinkRateLimit = Depends(rate_limit("share-link", "share_link_rate_limit_per_minute"))
AIRateLimit = Depends(user_rate_limit("ai", "ai_rate_limit_per_minute"))


def pagination_limit(limit: int = DEFAULT_LIMIT) -> int:
    return max(1, min(limit, MAX_LIMIT))


LimitDep = Annotated[int, Depends(pagination_limit)]
