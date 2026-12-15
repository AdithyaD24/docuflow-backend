# DocuFlow — Backend

API, realtime gateway and background workers for **DocuFlow**, a web PDF collaboration platform
(upload, view, annotate, comment, page operations, sign, search, AI). Full specification:
[docs/PROJECT_SPEC.md](docs/PROJECT_SPEC.md). Decisions: [docs/DECISIONS.md](docs/DECISIONS.md).

The React SPA lives in the separate **docuflow-frontend** repository.

**Stack:** Python 3.12 · FastAPI · SQLAlchemy 2 (async) + Alembic · PostgreSQL 16 (pgvector, pg_trgm) ·
Redis 7 · Celery 5 · S3 (RustFS locally) · ClamAV · PyMuPDF · pikepdf/qpdf · ocrmypdf + Tesseract · Anthropic Claude ·
structlog · Prometheus · OpenTelemetry · Sentry · Terraform (AWS)

![The viewer with the AI assistant answering with page citations](https://raw.githubusercontent.com/AdithyaD24/docuflow-frontend/main/docs/screenshots/ai.png)

## Architecture

```mermaid
flowchart LR
  subgraph Browser
    SPA[React SPA<br/>PDF.js viewer]
  end
  SPA -- HTTPS /api --> CF[CloudFront]
  SPA -- WSS /ws --> CF
  SPA -- presigned PUT/GET --> S3[(S3 documents<br/>versioned)]
  CF -- static assets --> WEB[(S3 SPA bucket)]
  CF --> ALB[ALB]
  ALB -- /api --> API[API<br/>FastAPI + gunicorn]
  ALB -- /ws --> RT[Realtime gateway<br/>WebSockets]
  API --> PG[(Postgres 16<br/>pgvector, pg_trgm)]
  API --> R[(Redis<br/>cache, pub/sub, broker)]
  API -- enqueue --> R
  RT -- pub/sub --> R
  R -- tasks --> W1[worker-pdf<br/>ingest, page ops<br/>+ ClamAV sidecar]
  R -- tasks --> W2[worker-ocr<br/>ocrmypdf]
  R -- tasks --> W3[worker-ai<br/>Claude, embeddings]
  W1 & W2 & W3 --> PG
  W1 & W2 & W3 --> S3
  W1 & W2 & W3 -- events --> R
  W3 -- HTTPS --> LLM[Anthropic API]
  BEAT[beat<br/>housekeeping] --> R
  API & RT & W1 -. metrics, traces .-> OBS[Prometheus / Grafana<br/>OTel collector, Sentry]
```

- The request path never touches PyMuPDF, OCR or an LLM: the API enqueues a job and returns
  `202 {job_id}`, workers publish progress to Redis, and the realtime gateway pushes it to
  the browser.
- File bytes go browser ↔ S3 through presigned URLs only.
- Chat answers come from the AI worker through a Redis Stream, relayed to the browser as SSE
  (D-068).

| Screen | |
|---|---|
| Library | ![Library](https://raw.githubusercontent.com/AdithyaD24/docuflow-frontend/main/docs/screenshots/library.png) |
| Viewer with annotation tools and comments | ![Viewer](https://raw.githubusercontent.com/AdithyaD24/docuflow-frontend/main/docs/screenshots/viewer.png) |
| Fill & Sign | ![Fill and sign](https://raw.githubusercontent.com/AdithyaD24/docuflow-frontend/main/docs/screenshots/fillsign.png) |

## Operations

- **Runbooks:** [free hosting on Oracle Cloud + CI/CD](docs/runbooks/oracle.md), [deploy](docs/runbooks/deploy.md), [backup & restore](docs/runbooks/backup-restore.md), [observability](docs/runbooks/observability.md).
- **Infrastructure:** [`infra/terraform`](infra/terraform) (AWS), [`infra/grafana`](infra/grafana) (dashboard and alerts).
- **Load test:** [`loadtest/api.js`](loadtest/api.js) (k6). CI runs it on every push; for a real environment run `k6 run -e BASE_URL=https://… -e PROFILE=staging loadtest/api.js`.

## Status

| Phase | Scope | State |
|---|---|---|
| 0 | Foundation: app skeleton, config, logging, errors, health, full data model + migration, Celery queues, storage, compose, CI | ✅ |
| 1 | Auth (register, login, rotating refresh with reuse detection, email verification, password reset), workspaces + members, permission engine, rate limiting | ✅ |
| 2 | Presigned + multipart upload, ingest pipeline (ClamAV, sanitize, viewer-optimized output, pages, text, thumbnails), folders, documents (list/rename/move/trash/restore/download/versions), jobs, Beat housekeeping | ✅ |
| 3 | Viewer support: inline range-capable view URL (`GET /documents/{id}/view`), viewer-optimized storage (D-039). The viewer itself is in docuflow-frontend | ✅ |
| 4 | Annotations (13 types, per-type geometry validation, rev/If-Match, undo via restore, `?since=` resync with tombstones), comment threads with @mentions → notifications, resolve/reopen, XFDF export/import, realtime events | ✅ |
| 5 | WebSocket gateway (one-time tickets, permission-checked rooms, Redis pub/sub fan-out, heartbeats, resync), presence with live cursors, job progress streaming, notification inbox (`/notifications`), email for mentions and workspace invites | ✅ |
| 6 | Page operations as versioned jobs (organize/rotate/reorder/delete/insert/compress/restore), merge/split/extract into new documents, annotations migrated across versions, export with native or flattened annotations, idempotency keys | ✅ |
| 7 | Sharing by email with roles (invitations claimed on email verification), share links (password, expiry, revoke, read-only guests), permanent redaction (history purged), AES-256 password-protected export, activity feeds, per-user rate limits, audit events | ✅ |
| 8 | AcroForm fields read by the worker per version, form values saved per document and written into exports (baked when flattening), saved drawn/typed signatures placed as vector annotations and burned into exports, OCR (ocrmypdf + Tesseract, automatic for scans) as a versioned job, global search over names (trigram) and page text (FTS) with snippets and highlight offsets, filtered by permission in SQL | ✅ |
| 9 | AI behind a feature flag (the app works with it off): provider layer (Anthropic Claude by default, a fake for tests/demos), lazy page-aware indexing with optional Voyage embeddings, hybrid retrieval (FTS + pgvector, RRF), summaries and field extraction cached per version + prompt, chat answers streamed over SSE with grounded page citations, PII redaction suggestions located on the page for review, monthly token quotas and per-user rate limits | ✅ |
| 10 | Prometheus metrics (HTTP by route template, jobs, queue depth, AI tokens, WebSockets) + Grafana dashboard and alert rules, OpenTelemetry tracing API → Celery, k6 load test and backup → restore drill run in CI, Terraform for AWS (ECS Fargate, RDS, ElastiCache, S3, CloudFront, alarms, GitHub OIDC), deploy pipeline, runbooks | ✅ (staging deploy waits for an AWS account, D-075) |

## Realtime protocol (Phase 5)

1. `POST /api/v1/realtime/ticket` → `{ticket, expires_in: 60}` (single use).
2. Connect `ws://…:8001/ws?ticket=…` → `ready {connection_id, user, heartbeat_seconds}`.
3. Send `join {document_id}` → `joined {presence[]}`, then receive `annotation.*`, `thread.*`,
   `comment.*`, `presence.*`, `job.*`, `document.*` for that document. `notification.new` arrives
   on every connection of the user. `job.watch {job_id}` streams a job without opening its document.
4. Send `presence.update {document_id, page, cursor}` (≤ 20 Hz) and answer `ping` with `pong`.
   Presence events carry `document_id` and `connection_id`; ignore your own connection id.
5. On reconnect, or on a `resync` message, refetch with `GET …/annotations?since=<synced_at>`.

Close codes: 4401 bad ticket (get a new one), 4408 missed heartbeats, 4429 flooding, 1009 message
over 4 KB, 1013 too slow to keep up, 1008 foreign Origin. Messages are `{v: 1, type, data}`.

## Processes

| Process | Command | Port |
|---|---|---|
| api | `gunicorn -c infra/docker/gunicorn.conf.py app.main:app` | 8000 |
| realtime | `uvicorn app.realtime.main:app` | 8001 |
| worker | `celery -A app.worker worker -Q <ingest\|pdf_ops\|ocr\|ai\|default>` | — |
| beat | `celery -A app.worker beat` | — |

## Quick start

```bash
# Full stack (requires Docker)
make dev                 # postgres, redis, s3 (RustFS), clamav, mailpit, migrate, api, realtime, worker, beat
make dev-all             # …plus the frontend dev server (clone docuflow-frontend next to this repo)
make seed                # demo users (password docuflow-demo), a shared workspace, sample PDFs
open http://localhost:8000/docs
curl localhost:8000/health/ready

# Host-only development
make install             # uv sync + pre-commit hooks
make check               # ruff + mypy --strict + pytest
make test-integration    # migration round-trip against compose Postgres
```

Copy `.env.example` to `.env`; every setting is documented there.

**One server, with HTTPS** (for example a free-tier VM): fill in `.env.production` from
`.env.production.example`, then run `make prod`. This starts `docker-compose.prod.yml`: every
backend service, the frontend's nginx image and Caddy, which gets Let's Encrypt certificates
automatically. See [docs/runbooks/deploy.md](docs/runbooks/deploy.md#single-server-docker-composeprodyml).

**Free, with continuous deployment:** [docs/runbooks/oracle.md](docs/runbooks/oracle.md) sets this up on an
Oracle Cloud Always Free ARM VM. After that, every green push to `main` builds the images, deploys
them and rolls back automatically if the new release isn't healthy.

## Layout

```
app/
  main.py            FastAPI factory (REST API)
  core/              config, logging, errors (RFC 7807), middleware, redis, observability
  db/                declarative base, mixins, UUIDv7, sessions (async API / sync workers)
  models/            SQLAlchemy models for every table in spec §6
  schemas/           Pydantic request/response models
  api/               health probes + /api/v1 routers
  services/          business logic (no FastAPI imports)
  repositories/      DB access
  permissions/       can(user, action, resource) policy engine
  storage/           S3 client, presigned URLs, key builders
  pdf/               PyMuPDF/pikepdf wrappers (worker-only)
  ai/                provider protocol, chunking, RAG, prompts
  realtime/          WebSocket gateway (separate process)
  worker/            Celery app + one task module per queue
alembic/             migrations
infra/               Dockerfile + gunicorn config, Postgres init, Terraform, Grafana
loadtest/            k6 load test
scripts/             seed, backup/restore, deploy, CI helpers
tests/unit           fast, no services
tests/integration    real Postgres (TEST_DATABASE_URL)
```

## Endpoints so far

Job-starting POSTs accept `Idempotency-Key`. Page numbers in page-op bodies are 1-based.

| Method | Path | |
|---|---|---|
| GET | `/health/live` | liveness |
| GET | `/health/ready` | DB + Redis + S3, 503 if any fail |
| GET | `/api/v1/meta` | version + feature flags (AI on/off) |
| POST | `/api/v1/auth/register` · `login` · `refresh` · `logout` | sessions (refresh token in an httpOnly cookie, CSRF double-submit) |
| POST | `/api/v1/auth/verify-email` · `forgot-password` · `reset-password` | email flows |
| GET | `/api/v1/users/me` | current user |
| GET/POST | `/api/v1/workspaces` | list (cursor-paginated) / create |
| GET | `/api/v1/workspaces/{id}` | workspace + my role |
| GET/POST | `/api/v1/workspaces/{id}/members` | list / add by email |
| DELETE | `/api/v1/workspaces/{id}/members/{user_id}` | remove, or leave |
| GET/POST · PATCH/DELETE | `/api/v1/folders` · `/api/v1/folders/{id}` | folder tree |
| POST | `/api/v1/documents/uploads` | start upload → presigned PUT or multipart part URLs |
| POST | `/api/v1/documents/uploads/{id}/complete` | verify bytes, start ingest → 202 `{job_id}` |
| GET | `/api/v1/documents` | list: `workspace_id`, `folder_id` (or `root`), `status`, `q`, `trashed`, `sort`, cursor |
| GET · PATCH · DELETE | `/api/v1/documents/{id}` | detail (+pages, thumbnails, my permission) · rename/move (If-Match) · trash |
| POST | `/api/v1/documents/{id}/restore` | restore from trash |
| GET | `/api/v1/documents/{id}/download` · `/versions` · `/pages/{n}/thumbnail` | presigned download · history · thumbnail |
| GET · POST | `/api/v1/jobs/{id}` · `/api/v1/jobs/{id}/cancel` | job status/progress · cancel |
| POST | `/api/v1/documents/{id}/pages/organize` · `rotate` · `reorder` · `delete` · `insert` | new version → 202 `{job_id}` |
| POST | `/api/v1/documents/{id}/compress` · `/versions/{n}/restore` | new version → 202 |
| POST | `/api/v1/documents/merge` · `/{id}/split` · `/{id}/pages/extract` | new documents → 202 |
| POST | `/api/v1/documents/{id}/export` (or `GET …/download?flatten=true`) | export with annotations → 202 |
| GET | `/api/v1/jobs/{id}/download` | presigned URL of a finished export |
| GET · POST · PATCH · DELETE | `/api/v1/documents/{id}/access` · `/permissions` · `/permissions/{pid}` | who has access · share by email · change role · remove |
| POST · DELETE | `/api/v1/documents/{id}/share-links` · `/share-links/{lid}` | create (token shown once) · revoke |
| POST | `/api/v1/share/info` · `/api/v1/share/open` | inspect / open a link (token in the body) |
| GET | `/api/v1/share/session/document` · `view` · `annotations` · `threads` | guest reads (`X-Share-Token`) |
| POST | `/api/v1/documents/{id}/redact` | apply redactions permanently → 202 |
| GET | `/api/v1/documents/{id}/activity` · `/api/v1/workspaces/{id}/activity` | activity feed · audit trail |
| GET · PUT | `/api/v1/documents/{id}/form` | form fields of the current version + saved values · save values |
| GET · POST · DELETE | `/api/v1/signatures` · `/signatures/{sid}` | my saved signatures (drawn / typed) |
| POST | `/api/v1/documents/{id}/ocr` | make a scan searchable (new version, `ocr` queue) → 202 |
| GET | `/api/v1/search?q=&workspace_id=` | names + page text with snippets and highlight offsets |
| GET | `/api/v1/ai/status` | AI on/off, model, my monthly token use |
| POST | `/api/v1/documents/{id}/ai/summary` · `extract` · `redaction-suggestions` | AI jobs (cached per version) → 202 `{job_id, cached}` |
| GET · POST | `/api/v1/documents/{id}/ai/conversations` | my chats about a document · start one |
| GET · POST · DELETE | `/api/v1/ai/conversations/{cid}/messages` · `/ai/conversations/{cid}` | messages · ask (answer streams as SSE with citations) · delete |
| GET | `/api/v1/openapi.json` | the contract the frontend generates types from |
