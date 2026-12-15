#!/usr/bin/env bash
# Logical Postgres backup (runbook: docs/runbooks/backup-restore.md).
#
#   scripts/backup.sh postgresql://user:pass@host:5432/docuflow [out.dump]
#
# Writes a custom-format dump (compressed, restorable table by table) and a .sha256 next to
# it. With BACKUP_S3_URI=s3://bucket/prefix the pair is also uploaded (needs the aws CLI and
# credentials; the bucket should have versioning + object lock). RDS automated snapshots and
# point-in-time recovery are the primary backup in AWS; this is the portable, testable one.
set -euo pipefail

url="${1:?usage: backup.sh DATABASE_URL [OUT_FILE]}"
url="${url/postgresql+psycopg:/postgresql:}"  # accept the app's SQLAlchemy URL as-is
out="${2:-docuflow-$(date -u +%Y%m%dT%H%M%SZ).dump}"

# Client and server must share a major version: a newer pg_dump writes settings (for example
# transaction_timeout in 17) that an older server rejects on restore.
server_major=$(psql "$url" -Atc "select current_setting('server_version_num')::int / 10000")
client_major=$(pg_dump --version | grep -oE '[0-9]+' | head -1)
if [[ "$server_major" != "$client_major" ]]; then
  echo "pg_dump is version $client_major but the server is $server_major; use matching client tools" >&2
  exit 1
fi

pg_dump --format=custom --compress=6 --no-owner --no-privileges --file="$out" "$url"
sha256sum "$out" | awk '{print $1}' > "$out.sha256"
echo "backup: $out ($(du -h "$out" | cut -f1), sha256 $(cat "$out.sha256"))"

if [[ -n "${BACKUP_S3_URI:-}" ]]; then
  aws s3 cp "$out" "$BACKUP_S3_URI/$(basename "$out")" --only-show-errors
  aws s3 cp "$out.sha256" "$BACKUP_S3_URI/$(basename "$out").sha256" --only-show-errors
  echo "uploaded to $BACKUP_S3_URI"
fi
