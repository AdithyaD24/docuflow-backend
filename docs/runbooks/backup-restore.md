# Backup and restore

What holds data, how it's backed up, and how to restore it. **CI runs the database part on
every push** (`Load test, metrics & backup/restore` job). It backs up a database the load test
just filled, restores the dump into an empty database, and compares every table's row count.

| Store | Holds | Backup | Recovery point | Retention |
| --- | --- | --- | --- | --- |
| RDS Postgres | Users, documents, annotations, jobs, chunks | Automated snapshots + PITR (Terraform `db_backup_retention_days`, 14 d); nightly `scripts/backup.sh` dump to a separate, versioned, object-locked bucket | ≤ 5 min (PITR) | 14 d PITR, 90 d dumps |
| S3 documents bucket | Every PDF version, thumbnails, exports | Versioning on; deleted/overwritten objects kept as noncurrent versions for 90 days. For disaster recovery, add cross-region replication. | 0 (versioned) | 90 d noncurrent |
| Redis | Cache, rate limits, pub/sub, Celery broker, AI quotas | None needed: it can be rebuilt. Queued jobs that are lost get re-queued by the stuck-job sweeper (`stuck_job_minutes`). | n/a | n/a |

Secrets (JWT secret, API keys) live in Secrets Manager with a 7-day recovery window. Keep an
offline copy of `JWT_SECRET`. Losing it only signs everyone out.

## Logical backup (portable, testable)

```bash
# DATABASE_URL may be the app's SQLAlchemy URL; the +psycopg suffix is stripped.
BACKUP_S3_URI=s3://docuflow-backups-<account>/staging scripts/backup.sh "$DATABASE_URL"
# -> docuflow-20261215T020000Z.dump + .sha256, uploaded when BACKUP_S3_URI is set
```

In AWS, run it nightly as a scheduled ECS task. Use a `postgres:16` image with the AWS CLI
added (the app image has no Postgres client). It reads `DATABASE_URL` from the app secret.

## Restore drill: database

Always restore into a **new, empty** database, never over the live one. `restore.sh` will
not run if the target already has tables.

1. **Pick the recovery point.**
   - Point in time: RDS console → *Restore to point in time* → new instance
     `docuflow-<env>-restore`. Skip steps 2–3: the restored instance is already complete.
   - Dump:
     ```bash
     aws s3 cp s3://docuflow-backups-<account>/<env>/<file>.dump .
     aws s3 cp s3://docuflow-backups-<account>/<env>/<file>.dump.sha256 .
     ```
2. **Create an empty database** on the target server:
   `psql "$ADMIN_URL" -c "create database docuflow_restore"`.
3. **Restore:**
   `scripts/restore.sh <file>.dump postgresql://…/docuflow_restore`.
   It checks the checksum, creates the `vector` and `pg_trgm` extensions, restores in one
   transaction, and confirms Alembic is at head.
4. **Verify** against the source, if the source is still reachable:
   `uv run python scripts/compare_databases.py "$SOURCE_URL" "$RESTORED_URL"`.
   Then spot-check in the app: sign in, open a document, check that annotations show.
5. **Cut over.**
   - Put the new URL in the app secret's `DATABASE_URL`.
   - Force a new deployment of every service (`aws ecs update-service --force-new-deployment`, or re-run the Deploy workflow).
   - Watch `/health/ready` and the Grafana dashboard.
6. **Afterwards:** keep the old instance stopped (not deleted) for 7 days, and write up the
   incident.

## Restore drill: documents

- **One object** (deleted or overwritten by mistake):
  ```bash
  aws s3api list-object-versions --bucket <docs-bucket> --prefix <key>
  aws s3api copy-object --bucket <docs-bucket> --key <key> \
    --copy-source "<docs-bucket>/<key>?versionId=<id>"
  ```
- **A whole prefix after a bad job:** do the same in a loop over the versions from before the
  incident time.
- **Document metadata and storage must agree.** If Postgres goes back to time T, objects
  created after T become orphans. The nightly orphan sweep (`orphan_upload_hours`) removes
  them. Objects deleted after T can be brought back from their noncurrent versions.

## Drill schedule

- **Each quarter:** restore the latest dump into a scratch database, then run
  `compare_databases.py` against a PITR restore taken at the same time.
- **Record the timings here.** The target RTO is 1 hour.

| Date | Who | Source | Duration | Result |
| --- | --- | --- | --- | --- |
| CI, every push | GitHub Actions | load-test database (~1k rows) | < 1 min | ✅ automated |
