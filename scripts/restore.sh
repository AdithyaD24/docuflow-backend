#!/usr/bin/env bash
# Restore a scripts/backup.sh dump into an EMPTY database (runbook: docs/runbooks/backup-restore.md).
#
#   scripts/restore.sh docuflow-20261215T020000Z.dump postgresql://user:pass@host:5432/docuflow_restore
#
# Refuses to run when the checksum doesn't match or the target already has tables, so a typo
# can't overwrite production. Extensions (vector, pg_trgm) are created first, then the dump is
# restored in one transaction and Alembic confirms the schema is at head.
set -euo pipefail

dump="${1:?usage: restore.sh DUMP_FILE TARGET_DATABASE_URL}"
url="${2:?usage: restore.sh DUMP_FILE TARGET_DATABASE_URL}"
url="${url/postgresql+psycopg:/postgresql:}"

# Client and server must share a major version: a newer pg_dump writes settings (for example
# transaction_timeout in 17) that an older server rejects on restore.
server_major=$(psql "$url" -Atc "select current_setting('server_version_num')::int / 10000")
client_major=$(pg_restore --version | grep -oE '[0-9]+' | head -1)
if [[ "$server_major" != "$client_major" ]]; then
  echo "pg_restore is version $client_major but the server is $server_major; use matching client tools" >&2
  exit 1
fi

if [[ -f "$dump.sha256" ]]; then
  [[ "$(sha256sum "$dump" | awk '{print $1}')" == "$(cat "$dump.sha256")" ]] \
    || { echo "checksum mismatch: $dump" >&2; exit 1; }
fi

tables=$(psql "$url" -Atc "select count(*) from pg_tables where schemaname = 'public'")
if [[ "$tables" != "0" ]]; then
  echo "refusing: target already has $tables tables (restore into an empty database)" >&2
  exit 1
fi

psql "$url" -v ON_ERROR_STOP=1 -qc "create extension if not exists vector; create extension if not exists pg_trgm;"
pg_restore --no-owner --no-privileges --single-transaction --exit-on-error --dbname="$url" "$dump"

if command -v uv >/dev/null && [[ -f alembic.ini ]]; then
  DATABASE_URL="${url/postgresql:/postgresql+psycopg:}" uv run alembic current 2>/dev/null | grep -q "(head)" \
    || { echo "restored schema is not at the Alembic head" >&2; exit 1; }
fi
echo "restore: $dump -> $(psql "$url" -Atc 'select current_database()') ok"
