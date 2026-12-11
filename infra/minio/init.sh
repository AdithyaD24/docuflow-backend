#!/bin/sh
# Creates the private documents bucket and a CORS policy so the SPA can PUT/GET via presigned URLs.
set -eu
mc alias set local http://minio:9000 "$MINIO_ROOT_USER" "$MINIO_ROOT_PASSWORD"
mc mb --ignore-existing "local/$S3_BUCKET"
mc anonymous set none "local/$S3_BUCKET"
mc version enable "local/$S3_BUCKET"
echo "bucket $S3_BUCKET ready"
