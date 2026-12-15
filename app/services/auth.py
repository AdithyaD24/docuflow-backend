"""Registration, login, refresh-token rotation, email verification, password reset.

Refresh tokens rotate on every use. Presenting an already-rotated token is treated as theft:
the whole token family is revoked, so both the attacker and the victim must log in again
(spec §11, "rotation with reuse detection").
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

from app.core.config import Settings
from app.core.errors import ConflictError, ForbiddenError, UnauthorizedError
from app.core.logging import get_logger
from app.core.security import (
    InvalidTokenError,
    TokenPurpose,
    create_token,
    decode_token,
    generate_opaque_token,
    hash_opaque_token,
    hash_password,
    password_fingerprint,
    password_needs_rehash,
    verify_password,
)
from app.db.uuid7 import uuid7
from app.models import RefreshToken, User, Workspace, WorkspaceMember
from app.models.enums import WorkspaceRole
from app.repositories.interfaces import (
    RefreshTokenRepository,
    UnitOfWork,
    UserRepository,
    WorkspaceRepository,
)
from app.services.mail import Mailer

log = get_logger(__name__)

INVALID_CREDENTIALS = "Invalid email or password"


@dataclass(frozen=True, slots=True)
class ClientInfo:
    ip: str | None = None
    user_agent: str | None = None


@dataclass(frozen=True, slots=True)
class IssuedTokens:
    user: User
    access_token: str
    access_expires_at: datetime
    refresh_token: str
    refresh_expires_at: datetime


def normalize_email(email: str) -> str:
    return email.strip().lower()


class InvitationClaimer(Protocol):
    async def claim_invitations(self, user_id: uuid.UUID, email: str) -> list[uuid.UUID]: ...


class AuthService:
    def __init__(
        self,
        *,
        settings: Settings,
        uow: UnitOfWork,
        users: UserRepository,
        refresh_tokens: RefreshTokenRepository,
        workspaces: WorkspaceRepository,
        mailer: Mailer,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        invitations: InvitationClaimer | None = None,
    ) -> None:
        self.invitations = invitations
        self.settings = settings
        self.uow = uow
        self.users = users
        self.refresh_tokens = refresh_tokens
        self.workspaces = workspaces
        self.mailer = mailer
        self.now = clock

    # ------------------------------------------------------------ registration

    async def register(self, *, email: str, name: str, password: str) -> User:
        email = normalize_email(email)
        if await self.users.get_by_email(email) is not None:
            raise ConflictError("An account with this email already exists", code="email_taken")

        user = User(
            id=uuid7(),
            email=email,
            name=name.strip(),
            password_hash=hash_password(password),
            is_active=True,
            # Set explicitly so no attribute is unloaded after INSERT (async lazy-load guard).
            email_verified_at=None,
            avatar_key=None,
        )
        await self.users.add(user)
        await self.uow.flush()
        # Every account starts with a personal workspace it owns.
        workspace = Workspace(id=uuid7(), name=f"{user.name}'s workspace", owner_id=user.id)
        await self.workspaces.add(workspace)
        await self.uow.flush()
        await self.workspaces.add_member(
            WorkspaceMember(workspace_id=workspace.id, user_id=user.id, role=WorkspaceRole.OWNER)
        )
        await self.uow.commit()

        self._send_verification_email(user)
        log.info("user_registered", user_id=str(user.id))
        return user

    def _send_verification_email(self, user: User) -> None:
        token, _ = create_token(
            self.settings,
            subject=user.id,
            purpose=TokenPurpose.VERIFY_EMAIL,
            ttl_seconds=self.settings.email_verification_ttl_seconds,
            extra={"email": user.email},
        )
        # Token in the URL fragment: never sent to servers, so it stays out of access logs.
        link = f"{self.settings.frontend_url}/verify-email#token={token}"
        self.mailer.send(
            to=user.email,
            subject="Verify your DocuFlow email",
            body=f"Hi {user.name},\n\nConfirm your email address:\n{link}\n",
        )

    async def verify_email(self, token: str) -> User:
        try:
            claims = decode_token(self.settings, token, purpose=TokenPurpose.VERIFY_EMAIL)
        except InvalidTokenError as exc:
            raise UnauthorizedError("Invalid or expired link", code="invalid_token") from exc
        user = await self.users.get(claims.subject)
        if user is None or claims.extra.get("email") != user.email:
            raise UnauthorizedError("Invalid or expired link", code="invalid_token")
        if user.email_verified_at is None:
            user.email_verified_at = self.now()
            if self.invitations is not None:
                # Documents shared with this address before the account existed (Phase 7).
                await self.invitations.claim_invitations(user.id, user.email)
            await self.uow.commit()
        return user

    # ------------------------------------------------------------ sessions

    async def login(self, *, email: str, password: str, client: ClientInfo) -> IssuedTokens:
        user = await self.users.get_by_email(normalize_email(email))
        # verify_password always runs Argon2, even without a user (timing-safe).
        if not verify_password(password, user.password_hash if user else None) or user is None:
            log.info("login_failed")
            raise UnauthorizedError(INVALID_CREDENTIALS, code="invalid_credentials")
        if not user.is_active:
            raise ForbiddenError("This account is disabled", code="account_disabled")
        if user.password_hash and password_needs_rehash(user.password_hash):
            user.password_hash = hash_password(password)

        tokens = await self._issue(user, family_id=uuid7(), client=client)
        await self.uow.commit()
        log.info("login_succeeded", user_id=str(user.id))
        return tokens

    async def refresh(self, refresh_token: str | None, *, client: ClientInfo) -> IssuedTokens:
        if not refresh_token:
            raise UnauthorizedError("Not signed in", code="missing_refresh_token")
        stored = await self.refresh_tokens.get_by_hash_for_update(hash_opaque_token(refresh_token))
        if stored is None:
            raise UnauthorizedError("Session is invalid", code="invalid_refresh_token")

        now = self.now()
        if stored.revoked_at is not None:
            # Reuse of a rotated token → assume theft and kill every session in the family.
            # Commit now: the error response below would otherwise roll the revocation back.
            revoked = await self.refresh_tokens.revoke_family(stored.family_id, now)
            await self.uow.commit()
            log.warning(
                "refresh_token_reuse_detected",
                user_id=str(stored.user_id),
                family_id=str(stored.family_id),
                revoked=revoked,
            )
            raise UnauthorizedError("Session is no longer valid", code="refresh_token_reused")
        if stored.expires_at <= now:
            raise UnauthorizedError("Session expired", code="refresh_token_expired")

        user = await self.users.get(stored.user_id)
        if user is None or not user.is_active:
            await self.refresh_tokens.revoke_family(stored.family_id, now)
            await self.uow.commit()
            raise UnauthorizedError("Session is no longer valid", code="invalid_refresh_token")

        stored.revoked_at = now
        tokens = await self._issue(user, family_id=stored.family_id, client=client)
        await self.uow.commit()
        return tokens

    async def logout(self, refresh_token: str | None) -> None:
        """Revoke the presented session's whole family. Idempotent."""
        if not refresh_token:
            return
        stored = await self.refresh_tokens.get_by_hash_for_update(hash_opaque_token(refresh_token))
        if stored is not None:
            await self.refresh_tokens.revoke_family(stored.family_id, self.now())
            await self.uow.commit()

    async def user_from_access_token(self, token: str) -> User:
        try:
            claims = decode_token(self.settings, token, purpose=TokenPurpose.ACCESS)
        except InvalidTokenError as exc:
            raise UnauthorizedError(
                "Invalid or expired access token",
                code="invalid_access_token",
                headers={"WWW-Authenticate": "Bearer"},
            ) from exc
        user = await self.users.get(claims.subject)
        if user is None or not user.is_active:
            raise UnauthorizedError(
                "Invalid or expired access token",
                code="invalid_access_token",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return user

    async def _issue(self, user: User, *, family_id: uuid.UUID, client: ClientInfo) -> IssuedTokens:
        access, access_exp = create_token(
            self.settings,
            subject=user.id,
            purpose=TokenPurpose.ACCESS,
            ttl_seconds=self.settings.access_token_ttl_seconds,
        )
        raw_refresh = generate_opaque_token()
        refresh_exp = self.now() + timedelta(seconds=self.settings.refresh_token_ttl_seconds)
        await self.refresh_tokens.add(
            RefreshToken(
                id=uuid7(),
                user_id=user.id,
                token_hash=hash_opaque_token(raw_refresh),
                family_id=family_id,
                expires_at=refresh_exp,
                user_agent=(client.user_agent or "")[:512] or None,
                ip=client.ip,
            )
        )
        return IssuedTokens(
            user=user,
            access_token=access,
            access_expires_at=access_exp,
            refresh_token=raw_refresh,
            refresh_expires_at=refresh_exp,
        )

    # ------------------------------------------------------------ password reset

    async def request_password_reset(self, email: str) -> None:
        """Always succeeds from the caller's view, so it can't be used to probe accounts."""
        user = await self.users.get_by_email(normalize_email(email))
        if user is None or not user.is_active:
            return
        token, _ = create_token(
            self.settings,
            subject=user.id,
            purpose=TokenPurpose.RESET_PASSWORD,
            ttl_seconds=self.settings.password_reset_ttl_seconds,
            extra={"pwd": password_fingerprint(user.password_hash)},
        )
        link = f"{self.settings.frontend_url}/reset-password#token={token}"
        self.mailer.send(
            to=user.email,
            subject="Reset your DocuFlow password",
            body=(
                f"Hi {user.name},\n\nReset your password (link valid for "
                f"{self.settings.password_reset_ttl_seconds // 60} minutes):\n{link}\n\n"
                "If you didn't ask for this, ignore this email.\n"
            ),
        )

    async def reset_password(self, *, token: str, new_password: str) -> None:
        try:
            claims = decode_token(self.settings, token, purpose=TokenPurpose.RESET_PASSWORD)
        except InvalidTokenError as exc:
            raise UnauthorizedError("Invalid or expired link", code="invalid_token") from exc
        user = await self.users.get(claims.subject)
        # The fingerprint makes the link single-use: it no longer matches after a reset.
        if (
            user is None
            or not user.is_active
            or claims.extra.get("pwd") != password_fingerprint(user.password_hash)
        ):
            raise UnauthorizedError("Invalid or expired link", code="invalid_token")

        user.password_hash = hash_password(new_password)
        if user.email_verified_at is None:
            user.email_verified_at = self.now()  # proved control of the mailbox
        await self.refresh_tokens.revoke_all_for_user(user.id, self.now())
        await self.uow.commit()
        log.info("password_reset", user_id=str(user.id))
