"""Ensure the documents bucket exists with browser CORS (local dev / CI only).

    python -m app.storage.bootstrap

Production buckets are managed by Terraform (spec §15); this exists so docker-compose and CI need
no S3-vendor-specific client image. Safe to run repeatedly.
"""

from __future__ import annotations

import time

from botocore.exceptions import BotoCoreError, ClientError

from app.core.config import get_settings
from app.core.logging import configure_logging, get_logger
from app.storage.s3 import get_s3_client

log = get_logger(__name__)


def ensure_bucket(*, attempts: int = 30, delay: float = 2.0) -> None:
    settings = get_settings()
    client, bucket = get_s3_client(), settings.s3_bucket
    for attempt in range(1, attempts + 1):
        try:
            existing = {b["Name"] for b in client.list_buckets().get("Buckets", [])}
            break
        except (BotoCoreError, ClientError):
            if attempt == attempts:
                raise
            time.sleep(delay)  # object store still starting
    if bucket not in existing:
        client.create_bucket(Bucket=bucket)
        log.info("bucket_created", bucket=bucket)
    try:
        client.put_bucket_cors(
            Bucket=bucket,
            CORSConfiguration={
                "CORSRules": [
                    {
                        "AllowedOrigins": settings.cors_allow_origins,
                        "AllowedMethods": ["GET", "PUT", "HEAD"],
                        "AllowedHeaders": ["*"],
                        # The browser reads ETag to complete multipart uploads (DECISIONS D-021);
                        # the viewer's range requests read Content-Range (D-038).
                        "ExposeHeaders": [
                            "ETag",
                            "Content-Range",
                            "Accept-Ranges",
                            "Content-Length",
                        ],
                        "MaxAgeSeconds": 3600,
                    }
                ]
            },
        )
    except ClientError as exc:  # some local S3 servers don't implement bucket CORS
        log.warning("bucket_cors_not_set", error=exc.response.get("Error", {}).get("Code"))


if __name__ == "__main__":
    s = get_settings()
    configure_logging(s.log_level, json_logs=s.log_json)
    ensure_bucket()
    print(f"bucket {s.s3_bucket} ready")
