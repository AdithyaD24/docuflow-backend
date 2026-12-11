"""Application settings. All configuration comes from the environment (spec §17).

Every key added here must also be documented in `.env.example`.
"""

from __future__ import annotations

from enum import StrEnum
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, PostgresDsn, RedisDsn, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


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

    # ---------------------------------------------------------------- auth
    jwt_secret: SecretStr = SecretStr("change-me-in-env")
    jwt_algorithm: Literal["HS256", "RS256"] = "HS256"
    access_token_ttl_seconds: int = 15 * 60
    refresh_token_ttl_seconds: int = 14 * 24 * 3600
    ws_ticket_ttl_seconds: int = 60

    # ---------------------------------------------------------------- ClamAV / email
    clamav_host: str = "localhost"
    clamav_port: int = 3310
    smtp_host: str = "localhost"
    smtp_port: int = 1025
    smtp_from: str = "DocuFlow <no-reply@docuflow.local>"

    # ---------------------------------------------------------------- AI (spec §10)
    ai_enabled: bool = False
    ai_provider: Literal["anthropic", "openai"] = "anthropic"
    ai_chat_model: str = ""
    ai_embedding_provider: Literal["voyage", "openai"] = "voyage"
    ai_embedding_model: str = ""
    # Fixed at migration time: changing it requires a new Alembic migration.
    ai_embedding_dim: int = 1024
    anthropic_api_key: SecretStr | None = None
    openai_api_key: SecretStr | None = None

    # ---------------------------------------------------------------- observability
    sentry_dsn: str | None = None
    otel_exporter_otlp_endpoint: str | None = None

    @field_validator("cors_allow_origins", mode="before")
    @classmethod
    def _split_origins(cls, v: object) -> object:
        if isinstance(v, str):
            return [o.strip() for o in v.split(",") if o.strip()]
        return v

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
        key = self.anthropic_api_key if self.ai_provider == "anthropic" else self.openai_api_key
        return key is not None and bool(key.get_secret_value())


@lru_cache
def get_settings() -> Settings:
    return Settings()
