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
    from mypy_boto3_s3.type_defs import ObjectIdentifierTypeDef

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


# ---------------------------------------------------------------- uploads (API side)


def presign_upload_part(key: str, upload_id: str, part_number: int, *, ttl: int) -> str:
    return get_presign_client().generate_presigned_url(
        "upload_part",
        Params={
            "Bucket": get_settings().s3_bucket,
            "Key": key,
            "UploadId": upload_id,
            "PartNumber": part_number,
        },
        ExpiresIn=ttl,
    )


def create_multipart_upload(key: str, *, content_type: str = PDF_CONTENT_TYPE) -> str:
    resp = get_s3_client().create_multipart_upload(
        Bucket=get_settings().s3_bucket, Key=key, ContentType=content_type
    )
    return resp["UploadId"]


def complete_multipart_upload(key: str, upload_id: str, parts: list[tuple[int, str]]) -> None:
    get_s3_client().complete_multipart_upload(
        Bucket=get_settings().s3_bucket,
        Key=key,
        UploadId=upload_id,
        MultipartUpload={"Parts": [{"PartNumber": n, "ETag": etag} for n, etag in sorted(parts)]},
    )


def abort_multipart_uploads(key: str) -> int:
    """Abort every unfinished multipart upload for `key` (orphan cleanup)."""
    client, bucket = get_s3_client(), get_settings().s3_bucket
    resp = client.list_multipart_uploads(Bucket=bucket, Prefix=key)
    uploads = [u for u in resp.get("Uploads", []) if u.get("Key") == key]
    for u in uploads:
        client.abort_multipart_upload(Bucket=bucket, Key=key, UploadId=u["UploadId"])
    return len(uploads)


def object_size(key: str) -> int | None:
    """Size in bytes, or None if the object doesn't exist."""
    from botocore.exceptions import ClientError  # noqa: PLC0415

    try:
        head = get_s3_client().head_object(Bucket=get_settings().s3_bucket, Key=key)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in {"404", "NoSuchKey", "NotFound"}:
            return None
        raise
    return int(head["ContentLength"])


# ---------------------------------------------------------------- workers (streaming)


def download_file(key: str, dest: str) -> None:
    get_s3_client().download_file(get_settings().s3_bucket, key, dest)


def upload_file(src: str, key: str, *, content_type: str = PDF_CONTENT_TYPE) -> None:
    get_s3_client().upload_file(
        src, get_settings().s3_bucket, key, ExtraArgs={"ContentType": content_type}
    )


def put_bytes(key: str, data: bytes, *, content_type: str) -> None:
    get_s3_client().put_object(
        Bucket=get_settings().s3_bucket, Key=key, Body=data, ContentType=content_type
    )


def delete_object(key: str) -> None:
    get_s3_client().delete_object(Bucket=get_settings().s3_bucket, Key=key)


def delete_prefix(prefix: str) -> int:
    client, bucket = get_s3_client(), get_settings().s3_bucket
    deleted = 0
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        objects: list[ObjectIdentifierTypeDef] = [
            {"Key": o["Key"]} for o in page.get("Contents", [])
        ]
        if objects:
            client.delete_objects(Bucket=bucket, Delete={"Objects": objects, "Quiet": True})
            deleted += len(objects)
    return deleted
