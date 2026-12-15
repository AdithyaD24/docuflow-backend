"""Application settings. All configuration comes from the environment (spec §17).

Every key added here must also be documented in `.env.example`.
"""

from __future__ import annotations

from enum import StrEnum
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, PostgresDsn, RedisDsn, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

DEFAULT_JWT_SECRET = "change-me-in-env-insecure-local-development-key"  # noqa: S105 — sentinel, rejected outside local/test
MIN_JWT_SECRET_LENGTH = 32


class Environment(StrEnum):
    LOCAL = "local"
    TEST = "test"
    STAGING = "staging"
    PRODUCTION = "production"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # ---------------------------------------------------------------- app
    app_name: str = "DocuFlow"
    environment: Environment = Environment.LOCAL
    debug: bool = False
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_json: bool = True
    api_v1_prefix: str = "/api/v1"
    cors_allow_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["http://localhost:5173"]
    )

    # ---------------------------------------------------------------- database
    database_url: PostgresDsn = PostgresDsn(
        "postgresql+psycopg://docuflow:docuflow@localhost:5432/docuflow"
    )
    database_pool_size: int = 10
    database_max_overflow: int = 10
    database_echo: bool = False

    # ---------------------------------------------------------------- redis / celery
    redis_url: RedisDsn = RedisDsn("redis://localhost:6379/0")
    celery_broker_url: str = "redis://localhost:6379/1"
    celery_result_backend: str = "redis://localhost:6379/2"
    celery_task_always_eager: bool = False

    # OCR (Phase 8): scans are queued for text recognition when ingest finds no text layer.
    ocr_auto_on_ingest: bool = True
    ocr_default_language: str = "eng"
    ocr_jobs_per_task: int = 1

    # ---------------------------------------------------------------- object storage
    s3_endpoint_url: str | None = "http://localhost:9000"  # None → real AWS S3
    s3_public_endpoint_url: str | None = None  # host the browser uses for presigned URLs
    s3_region: str = "us-east-1"
    s3_access_key_id: SecretStr | None = SecretStr("minioadmin")
    s3_secret_access_key: SecretStr | None = SecretStr("minioadmin")
    s3_bucket: str = "docuflow-docs"
    s3_presign_ttl_seconds: int = 300  # spec §11: download URLs expire in 5 min
    upload_max_bytes: int = 200 * 1024 * 1024  # spec §11: default 200 MB
    multipart_threshold_bytes: int = 50 * 1024 * 1024  # spec §7: multipart > 50 MB
    multipart_part_size_bytes: int = 16 * 1024 * 1024
    upload_ttl_seconds: int = 3600  # presigned PUT/part URLs; uploads are slow on bad links

    # ---------------------------------------------------------------- PDF processing
    pdf_max_pages: int = 5_000  # PDF-bomb guard (spec §11)
    pdf_max_objects: int = 2_000_000
    trash_retention_days: int = 30
    orphan_upload_hours: int = 24
    stuck_job_minutes: int = 60

    # ---------------------------------------------------------------- auth
    jwt_secret: SecretStr = SecretStr(DEFAULT_JWT_SECRET)
    jwt_algorithm: Literal["HS256"] = "HS256"
    jwt_issuer: str = "docuflow"
    jwt_audience: str = "docuflow-api"
    access_token_ttl_seconds: int = 15 * 60
    refresh_token_ttl_seconds: int = 14 * 24 * 3600
    email_verification_ttl_seconds: int = 24 * 3600
    password_reset_ttl_seconds: int = 30 * 60
    ws_ticket_ttl_seconds: int = 60
    cookie_secure: bool | None = None  # None → Secure only in staging/production
    auth_rate_limit_per_minute: int = 5  # spec §11: 5/min/IP on auth endpoints
    share_link_rate_limit_per_minute: int = 10  # per IP: link opens (password guessing)
    job_rate_limit_per_minute: int = 30  # per user: page ops, exports, redaction
    write_rate_limit_per_minute: int = 600  # per user: annotations, comments, invitations
    share_session_ttl_seconds: int = 3600  # anonymous viewing through a share link
    export_password_ttl_seconds: int = 3600  # held in Redis until the export job runs
    frontend_url: str = "http://localhost:5173"  # links in verification / reset emails

    # ---------------------------------------------------------------- ClamAV / email
    clamav_enabled: bool = True  # may only be disabled in local/test (enforced below)
    clamav_host: str = "localhost"
    clamav_port: int = 3310
    smtp_host: str = "localhost"
    smtp_port: int = 1025
    smtp_from: str = "DocuFlow <no-reply@docuflow.local>"
    # Hosted providers (SES, SendGrid, Gmail...) need TLS and a login; Mailpit needs neither.
    smtp_security: Literal["none", "starttls", "ssl"] = "none"
    smtp_username: str | None = None
    smtp_password: SecretStr | None = None

    # ---------------------------------------------------------------- AI (spec §10)
    ai_enabled: bool = False
    # "fake" answers from the document text without any API (local demos and tests only).
    ai_provider: Literal["anthropic", "openai", "fake"] = "anthropic"
    ai_chat_model: str = "claude-opus-5-5"
    # Thinking depth for every AI call: low | medium | high | xhigh | max.
    ai_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    # Anthropic server-side refusal fallback ("default" lets the API pick); empty disables.
    ai_refusal_fallback: Literal["default", ""] = "default"
    ai_max_output_tokens: int = 16000
    # Documents up to this size go to the model whole; larger ones through retrieval.
    ai_context_token_budget: int = 150_000
    ai_retrieval_top_k: int = 8
    ai_chunk_tokens: int = 800
    ai_chunk_overlap_tokens: int = 100
    ai_embedding_provider: Literal["voyage", "openai", "none"] = "voyage"
    ai_embedding_model: str = "voyage-3.5"
    # Fixed at migration time: changing it requires a new Alembic migration.
    ai_embedding_dim: int = 1024
    anthropic_api_key: SecretStr | None = None
    openai_api_key: SecretStr | None = None
    voyage_api_key: SecretStr | None = None
    # Monthly token quotas (input + output) and a per-user request rate (spec §10).
    ai_monthly_tokens_per_user: int = 2_000_000
    ai_monthly_tokens_per_workspace: int = 20_000_000
    ai_rate_limit_per_minute: int = 20

    # ---------------------------------------------------------------- observability
    sentry_dsn: str | None = None
    otel_exporter_otlp_endpoint: str | None = None
    otel_sample_ratio: float = Field(default=1.0, ge=0.0, le=1.0)
    # Bearer token for GET /metrics; unset = the endpoint answers 404 (D-070).
    metrics_token: SecretStr | None = None

    @field_validator(
        "s3_endpoint_url",
        "s3_public_endpoint_url",
        "s3_access_key_id",
        "s3_secret_access_key",
        mode="before",
    )
    @classmethod
    def _blank_is_none(cls, v: object) -> object:
        # In AWS these are set to "" so the SDK uses real S3 and the task role (D-071).
        return None if isinstance(v, str) and not v.strip() else v

    @field_validator("cors_allow_origins", mode="before")
    @classmethod
    def _split_origins(cls, v: object) -> object:
        if isinstance(v, str):
            return [o.strip() for o in v.split(",") if o.strip()]
        return v

    @model_validator(mode="after")
    def _require_real_secret_when_deployed(self) -> Settings:
        secret = self.jwt_secret.get_secret_value()
        if self.is_production and (
            secret == DEFAULT_JWT_SECRET or len(secret) < MIN_JWT_SECRET_LENGTH
        ):
            raise ValueError(
                f"JWT_SECRET must be set to a random value of >= {MIN_JWT_SECRET_LENGTH} chars"
            )
        if self.is_production and not self.clamav_enabled:
            raise ValueError("CLAMAV_ENABLED=false is not allowed in staging/production")
        if self.is_production and self.ai_provider == "fake":
            raise ValueError("AI_PROVIDER=fake is not allowed in staging/production")
        return self

    @property
    def secure_cookies(self) -> bool:
        return self.is_production if self.cookie_secure is None else self.cookie_secure

    @property
    def is_production(self) -> bool:
        return self.environment in {Environment.STAGING, Environment.PRODUCTION}

    @property
    def database_url_str(self) -> str:
        return str(self.database_url)

    @property
    def ai_available(self) -> bool:
        """AI features degrade gracefully when disabled or unconfigured (spec §10)."""
        if not self.ai_enabled:
            return False
        if self.ai_provider == "fake":
            return True
        key = self.anthropic_api_key if self.ai_provider == "anthropic" else self.openai_api_key
        return key is not None and bool(key.get_secret_value())

    @property
    def embeddings_available(self) -> bool:
        """Without embeddings, retrieval falls back to full-text ranking only."""
        if self.ai_embedding_provider == "none" or self.ai_provider == "fake":
            return False
        key = self.voyage_api_key if self.ai_embedding_provider == "voyage" else self.openai_api_key
        return key is not None and bool(key.get_secret_value())


@lru_cache
def get_settings() -> Settings:
    return Settings()
