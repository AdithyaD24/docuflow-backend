"""S3 / MinIO access. File bytes never pass through the API (spec §2.6): the API only issues
pre-signed URLs; workers stream objects to/from temp files.

boto3 is synchronous — call these from async code via `anyio.to_thread.run_sync`.
"""

from __future__ import annotations

from functools import lru_cache
from typing import TYPE_CHECKING
from urllib.parse import quote

import boto3
from botocore.config import Config

from app.core.config import Settings, get_settings

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

PDF_CONTENT_TYPE = "application/pdf"


def _make_client(settings: Settings, endpoint_url: str | None) -> S3Client:
    return boto3.client(
        "s3",
        endpoint_url=endpoint_url,
        region_name=settings.s3_region,
        aws_access_key_id=(
            settings.s3_access_key_id.get_secret_value() if settings.s3_access_key_id else None
        ),
        aws_secret_access_key=(
            settings.s3_secret_access_key.get_secret_value()
            if settings.s3_secret_access_key
            else None
        ),
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path" if endpoint_url else "auto"},
            retries={"max_attempts": 5, "mode": "adaptive"},
            connect_timeout=5,
            read_timeout=60,
        ),
    )


@lru_cache
def get_s3_client() -> S3Client:
    """Internal client (workers, health checks)."""
    s = get_settings()
    return _make_client(s, s.s3_endpoint_url)


@lru_cache
def get_presign_client() -> S3Client:
    """Client whose endpoint is reachable by the browser (differs from the internal one in
    docker-compose, where the API sees `minio:9000` but the browser sees `localhost:9000`)."""
    s = get_settings()
    return _make_client(s, s.s3_public_endpoint_url or s.s3_endpoint_url)


def presign_put(key: str, *, content_type: str = PDF_CONTENT_TYPE, ttl: int | None = None) -> str:
    s = get_settings()
    return get_presign_client().generate_presigned_url(
        "put_object",
        Params={"Bucket": s.s3_bucket, "Key": key, "ContentType": content_type},
        ExpiresIn=ttl or s.s3_presign_ttl_seconds,
    )


def presign_get(key: str, *, download_name: str | None = None, ttl: int | None = None) -> str:
    s = get_settings()
    params: dict[str, str] = {"Bucket": s.s3_bucket, "Key": key}
    if download_name:
        params["ResponseContentDisposition"] = content_disposition(download_name)
    return get_presign_client().generate_presigned_url(
        "get_object", Params=params, ExpiresIn=ttl or s.s3_presign_ttl_seconds
    )


def content_disposition(filename: str) -> str:
    """RFC 6266 attachment header with an ASCII fallback and a UTF-8 `filename*`."""
    ascii_name = (
        filename.encode("ascii", "ignore").decode().replace('"', "").replace("\\", "") or "document"
    )
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}"


def check_bucket() -> None:
    """Raises if the bucket is unreachable. Used by /health/ready."""
    get_s3_client().head_bucket(Bucket=get_settings().s3_bucket)
