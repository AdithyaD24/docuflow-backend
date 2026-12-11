# Architecture Decision Log

Short ADR-style entries. Newest phase at the bottom.

---

## Phase 0 — Foundation (2026-12-11)

### D-001 Separate backend and frontend repositories
**Context.** Spec §5 sketches a monorepo. The project owner asked for separate repos.
**Decision.** `docuflow-backend` (this repo) and `docuflow-frontend` are independent repos with
independent CI. The contract between them is the OpenAPI document at `/api/v1/openapi.json`; the
frontend generates its types with `openapi-typescript` against it. docker-compose for the backend
does not include the Vite dev server; the frontend repo runs it and points at `http://localhost:8000`.
**Consequence.** API changes need a backend release before the frontend can consume them;
breaking changes go behind a new path version.

### D-002 One PostgreSQL driver: psycopg 3 for async API and sync workers
**Decision.** `postgresql+psycopg://` for both `create_async_engine` (API, realtime) and
`create_engine` (Celery tasks, Alembic). Celery workers are synchronous processes; using one
driver means one `DATABASE_URL` and one set of type adapters. asyncpg was rejected only for this
reason.

### D-003 UUIDv7 generated application-side
Python 3.12 lacks `uuid.uuid7` (added in 3.14), so `app/db/uuid7.py` backports RFC 9562 with a
monotonic per-process counter. Generating ids in Python lets services know an id before flush
(useful for storage keys and idempotent job creation).

### D-004 Schema refinements to §6
- `folders` uniqueness is a **partial unique index with `NULLS NOT DISTINCT`**
  (`WHERE deleted_at IS NULL`): a plain `UNIQUE(workspace_id, parent_id, name)` would let duplicate
  root folders through (NULL parent) and would block re-using the name of a trashed folder. Needs PG ≥ 15.
- `document_pages.text_tsv` is a **generated stored column**
  (`to_tsvector('simple', coalesce(text_content,''))`) so FTS can never drift from text.
- `document_permissions` adds a partial unique index on `(document_id, email) WHERE user_id IS NULL`
  so an email can only have one pending invitation per document.
- Enum type names are distinct per meaning (`document_role` vs `share_link_role` vs
  `workspace_role`) because the spec reuses the column name `permission` with different value sets.
- `documents.lock_version` is mapped as SQLAlchemy's `version_id_col`, so every ORM UPDATE checks
  and bumps it automatically (optimistic concurrency; stale writes raise `StaleDataError` → 409).
- `activity_logs` has no foreign keys on purpose: it's an append-only audit trail that must outlive the
  rows it references and will be partitioned by month later.
- Every table has `created_at`/`updated_at` (the spec's convention), including those whose §6 sketch
  omitted them.
- `doc_chunks` gains a unique `(version_id, chunk_index)` so re-indexing is idempotent (upsert).
- `processing_jobs` gains an index on `(status, created_at)` for the stuck-job reconciliation sweep.
- The cycles `documents.current_version_id ↔ document_versions` and
  `document_versions.source_job_id → processing_jobs → documents` use `use_alter` FKs, added after
  all tables are created.

### D-005 Embedding dimension is a migration-time constant
`AI_EMBEDDING_DIM` (default 1024) sets the ORM column type, but the column in the database is
fixed by the migration. Changing providers or dimensions requires a new migration that alters
`doc_chunks.embedding`, rebuilds the HNSW index and re-embeds all chunks.

### D-006 Initial migration rendered from metadata
No database was available on the build machine, so `0001_initial` was rendered from
`Base.metadata` with Alembic's own operation renderer instead of `--autogenerate`. It was verified offline
(`alembic upgrade head --sql` and `alembic downgrade 0001_initial:base --sql`). CI runs it against a real
pgvector Postgres, and `tests/integration/test_migrations.py` checks upgrade → downgrade → upgrade.
Downgrade drops the enum types explicitly; extensions are left installed.

### D-007 Error format
Every error response, including FastAPI's own 404/405/422 and unhandled exceptions, is
`application/problem+json` with `{type, title, status, code, detail, instance, errors[]}`.
Unhandled exceptions return a generic 500 body and are logged with the traceback server-side only.
Readiness checks report only the exception class, never connection strings.

### D-008 One container image, many processes
`infra/docker/backend.Dockerfile` builds a single image; `api`, `realtime`, `worker`, `beat` and
`migrate` differ only by command. Locally one worker consumes all queues; in production each
queue gets its own ECS service (spec §4) so OCR can't starve ingest.

### D-009 Sentry SDK 3
SDK 3 removed `send_default_pii`; PII is off by default and we keep it that way.
