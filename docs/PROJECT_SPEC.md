# DocuFlow — Smart PDF Collaboration Platform

> **Project spec for Claude Code.** This document is the single source of truth for building DocuFlow.
> Read it fully before writing code. Build phase by phase (Section 16). Do not skip acceptance criteria.
> When something here is ambiguous, prefer the simpler option, note the decision in `docs/DECISIONS.md`, and continue.

---

## 1. Product Overview

DocuFlow is a web-based PDF platform (in the spirit of Adobe Acrobat Web, Lumin PDF, DocHub) where users can:

- Upload, organize (folders / workspaces), version and share PDFs
- View PDFs with fast, high-fidelity rendering in the browser
- Annotate: highlights, comments with @mentions and threads, sticky notes, freehand ink, shapes, text boxes
- Edit pages: merge, split, reorder, rotate, delete, extract, insert pages
- Fill forms and sign (typed / drawn / uploaded signature)
- Collaborate in real time (live cursors, presence avatars, live annotation sync, comment threads)
- Search across document names **and** extracted text (including OCR'd scans)
- Use AI: summarize, chat with a PDF (RAG with page citations), extract key fields/clauses, smart redaction suggestions, translate
- See activity history and receive notifications

### Non-goals (v1)
- Native desktop/mobile apps
- Full WYSIWYG reflow editing of arbitrary PDF body text (v1 supports *adding* text and replacing text via redact + overlay; true content-stream text editing is a stretch goal)
- Legally binding e-signature certification (PAdES/LTV) — v1 does visual signatures + audit trail; PKI signing is a stretch goal

---

## 2. Core Architectural Principle (how real PDF editors work)

Adobe / Lumin / Apryse-style editors **never re-write the PDF on every user action**. Follow this model:

1. **Original file is immutable.** Each upload is stored once in object storage and never modified.
2. **Annotations are a separate data layer.** Highlights, comments, ink, shapes, signatures are stored as structured JSON (coordinates in PDF user-space points, page index, type, style) in PostgreSQL. The viewer renders the PDF with PDF.js and draws annotations on an overlay layer.
3. **Page operations create new versions.** Merge / split / rotate / reorder / delete produce a *new* `document_version` via a background job. Old versions remain restorable.
4. **"Flatten / Export" is a job.** When the user downloads "with annotations", a worker burns annotations into a new PDF (as real PDF annotation objects via PyMuPDF, or flattened) and returns a pre-signed URL. Also support XFDF export/import for interoperability.
5. **Heavy work is async.** Anything that can take > ~300 ms (thumbnails, text extraction, OCR, merges, AI indexing) runs in a worker; the API returns `202 Accepted` + a job id; progress is pushed over WebSocket.
6. **Bytes never pass through the API server.** Uploads and downloads use pre-signed URLs directly to S3/MinIO.

---

## 3. Tech Stack

| Layer | Technology | Notes |
|---|---|---|
| Frontend | React 18+, TypeScript (strict), Vite | SPA |
| Styling / UI | Tailwind CSS, shadcn/ui (Radix primitives), lucide-react icons | Accessible components |
| State | TanStack Query (server state), Zustand (editor/UI state) | No Redux |
| Routing | React Router | |
| PDF rendering | `pdfjs-dist` (PDF.js) | Canvas + text layer; render in web worker |
| Annotation canvas | Custom SVG overlay per page (Konva optional for ink) | Coordinates stored in PDF points |
| Realtime client | native WebSocket wrapper with reconnect + backoff | |
| Forms/validation | React Hook Form + Zod | Zod schemas mirror backend Pydantic models |
| Backend | Python 3.12, FastAPI, Uvicorn (Gunicorn workers in prod) | Async |
| ORM / migrations | SQLAlchemy 2.0 (async) + Alembic | |
| Validation | Pydantic v2 + pydantic-settings | |
| Database | PostgreSQL 16 + `pgvector` + `pg_trgm` | FTS + vector search in one DB |
| Cache / broker / pubsub | Redis 7 | Celery broker, rate limiting, WS fan-out, caching |
| Object storage | S3 (prod) / MinIO (local) via `boto3` | Pre-signed URLs, multipart |
| PDF processing | PyMuPDF (fitz), pypdf, `qpdf`/`pikepdf` (repair, linearize, sanitize) | |
| OCR | `ocrmypdf` + Tesseract | Produces searchable PDF + text |
| Malware scan | ClamAV (`clamd`) | Every upload scanned before "ready" |
| Background jobs | Celery 5 + Redis, Celery Beat for schedules | Separate queues (see §8) |
| AI | Provider-agnostic LLM layer (Anthropic Claude default, OpenAI optional), embeddings into pgvector | See §10 |
| Auth | JWT access (15 min) + rotating refresh token (httpOnly cookie), Argon2id hashing | Optional Google OAuth later |
| Email | SMTP / AWS SES, Mailpit locally | |
| Observability | structlog JSON logs, OpenTelemetry traces, Prometheus metrics, Sentry | |
| Testing | pytest, pytest-asyncio, httpx, factory-boy, testcontainers; Vitest + React Testing Library; Playwright E2E | |
| Lint/format | Ruff + mypy (strict) ; ESLint + Prettier + `tsc --noEmit` | pre-commit hooks |
| Containers | Docker, docker compose (local) | |
| Deploy | AWS: ECS Fargate (api, ws, workers), RDS Postgres, ElastiCache Redis, S3, CloudFront, ALB; Terraform | |
| CI/CD | GitHub Actions | lint → test → build → push → deploy |

---

## 4. System Architecture

```mermaid
flowchart TD
    subgraph Client
        FE[React SPA<br/>PDF.js viewer + annotation overlay]
    end

    FE -->|HTTPS REST| CDN[CloudFront / Nginx]
    FE -->|WSS| WS[Realtime Gateway<br/>FastAPI WebSocket]
    FE -->|PUT/GET pre-signed URL| S3[(S3 / MinIO<br/>originals, versions, thumbnails, exports)]

    CDN --> API[FastAPI API<br/>stateless]
    API --> AUTH[Auth & RBAC]
    API --> PG[(PostgreSQL<br/>+ pgvector + FTS)]
    API --> R[(Redis<br/>cache, rate limit, pub/sub)]
    API -->|enqueue| Q[Celery broker on Redis]
    API -->|presign| S3

    Q --> W1[Worker: ingest<br/>scan, validate, thumbnails, text extract]
    Q --> W2[Worker: pdf_ops<br/>merge, split, rotate, flatten, export]
    Q --> W3[Worker: ocr]
    Q --> W4[Worker: ai<br/>chunk, embed, summarize]

    W1 & W2 & W3 & W4 --> S3
    W1 & W2 & W3 & W4 --> PG
    W1 & W2 & W3 & W4 -->|job events| R
    R -->|pub/sub fan-out| WS
    W4 --> LLM[LLM provider API]
    W1 --> AV[ClamAV]
```

### Services (separate processes, one codebase)
| Process | Command | Scales on |
|---|---|---|
| `api` | `gunicorn app.main:app -k uvicorn.workers.UvicornWorker` | HTTP RPS |
| `realtime` | `uvicorn app.realtime.main:app` | WS connections |
| `worker-ingest` | `celery -A app.worker worker -Q ingest` | queue depth |
| `worker-pdf` | `celery -A app.worker worker -Q pdf_ops` | queue depth |
| `worker-ocr` | `celery -A app.worker worker -Q ocr --concurrency=2` | CPU |
| `worker-ai` | `celery -A app.worker worker -Q ai` | queue depth / rate limits |
| `beat` | `celery -A app.worker beat` | single instance |

The realtime gateway is a separate process so long-lived sockets don't starve API workers. All instances subscribe to Redis pub/sub channels so any instance can deliver any event.

---

## 5. Repository Structure (monorepo)

```
docuflow/
├── CLAUDE.md                     # short pointer to this spec + coding rules
├── docs/
│   ├── PROJECT_SPEC.md           # this file
│   ├── DECISIONS.md              # ADR-style log of decisions
│   └── API.md                    # generated from OpenAPI
├── backend/
│   ├── pyproject.toml
│   ├── alembic/
│   ├── app/
│   │   ├── main.py               # FastAPI app factory
│   │   ├── core/                 # config, security, logging, errors, deps
│   │   ├── db/                   # session, base, mixins
│   │   ├── models/               # SQLAlchemy models
│   │   ├── schemas/              # Pydantic request/response
│   │   ├── api/v1/               # routers: auth, users, workspaces, folders,
│   │   │                         #   documents, versions, annotations, comments,
│   │   │                         #   shares, jobs, search, ai, activity, notifications
│   │   ├── services/             # business logic (no FastAPI imports)
│   │   ├── repositories/         # DB access
│   │   ├── storage/              # S3 client, presign, key builders
│   │   ├── pdf/                  # PyMuPDF/pypdf wrappers: merge, split, flatten, extract
│   │   ├── ai/                   # providers, chunking, embeddings, rag, prompts
│   │   ├── realtime/             # WS gateway, presence, pubsub
│   │   ├── worker/               # celery app + tasks per queue
│   │   └── permissions/          # policy engine (can(user, action, resource))
│   └── tests/ (unit/, integration/, fixtures/pdfs/)
├── frontend/
│   ├── package.json
│   ├── src/
│   │   ├── app/                  # router, providers, layout
│   │   ├── features/
│   │   │   ├── auth/
│   │   │   ├── dashboard/        # file manager, folders, search
│   │   │   ├── viewer/           # PDF.js rendering, virtualization, zoom, thumbnails
│   │   │   ├── annotations/      # tools, overlay, selection, undo/redo
│   │   │   ├── comments/         # threads, mentions, side panel
│   │   │   ├── organize/         # page grid: reorder/rotate/delete/merge/split
│   │   │   ├── sign/             # signature pad, placement
│   │   │   ├── share/            # share dialog, permissions
│   │   │   ├── ai/               # AI side panel: summary, chat, extract
│   │   │   └── notifications/
│   │   ├── lib/                  # api client, ws client, pdf coords utils
│   │   ├── components/ui/        # shadcn components
│   │   └── types/                # generated from OpenAPI (openapi-typescript)
│   └── tests/ + e2e/ (Playwright)
├── infra/
│   ├── docker/                   # Dockerfiles (api, worker, frontend/nginx)
│   ├── terraform/                # AWS modules
│   └── nginx/
├── docker-compose.yml
├── .github/workflows/
└── Makefile                      # make dev, make test, make lint, make migrate, make seed
```

---

## 6. Data Model (PostgreSQL)

Conventions: UUID v7 primary keys (`id`), `created_at`/`updated_at timestamptz` on every table, soft delete via `deleted_at` where noted, FKs with explicit `ON DELETE`, indexes on all FKs and filter columns.

```sql
users(id, email CITEXT UNIQUE NOT NULL, name, password_hash, avatar_key,
      email_verified_at, is_active, created_at, updated_at)

refresh_tokens(id, user_id FK, token_hash UNIQUE, family_id, expires_at,
               revoked_at, user_agent, ip, created_at)              -- rotation + reuse detection

workspaces(id, name, owner_id FK users, created_at, updated_at)
workspace_members(workspace_id FK, user_id FK, role ENUM('owner','admin','editor','viewer'),
                  PRIMARY KEY(workspace_id, user_id))

folders(id, workspace_id FK, parent_id FK folders NULL, name, created_by,
        deleted_at, UNIQUE(workspace_id, parent_id, name))

documents(id, workspace_id FK, folder_id FK NULL, owner_id FK users, name,
          current_version_id FK document_versions NULL,
          status ENUM('uploading','scanning','processing','ready','failed','quarantined'),
          page_count, size_bytes, mime_type, is_scanned BOOL,
          lock_version INT NOT NULL DEFAULT 0,                       -- optimistic concurrency
          deleted_at, created_at, updated_at)
  INDEX(workspace_id, folder_id, deleted_at), INDEX gin(name gin_trgm_ops)

document_versions(id, document_id FK, version_number INT, storage_key, sha256,
                  size_bytes, page_count, created_by, change_summary,
                  source_job_id FK NULL, created_at,
                  UNIQUE(document_id, version_number))

document_pages(id, version_id FK, page_index INT, width_pt, height_pt, rotation,
               thumbnail_key, text_content TEXT, text_tsv TSVECTOR,
               UNIQUE(version_id, page_index))
  INDEX gin(text_tsv)

document_permissions(id, document_id FK, user_id FK NULL, email NULL,
                     permission ENUM('owner','editor','commenter','viewer'),
                     granted_by, expires_at NULL, created_at,
                     UNIQUE(document_id, user_id))

share_links(id, document_id FK, token_hash UNIQUE, permission ENUM('viewer','commenter'),
            password_hash NULL, expires_at NULL, revoked_at NULL, created_by)

annotations(id, document_id FK, version_id FK, user_id FK, page_index INT,
            type ENUM('highlight','underline','strikeout','note','freetext','ink',
                      'rectangle','ellipse','line','arrow','signature','stamp','redaction'),
            geometry JSONB NOT NULL,          -- rects/quads/paths in PDF points, origin bottom-left
            style JSONB,                      -- color, opacity, stroke width, font
            content TEXT NULL,
            rev INT NOT NULL DEFAULT 1,       -- per-annotation revision for conflict checks
            deleted_at, created_at, updated_at)
  INDEX(document_id, page_index)

comment_threads(id, document_id FK, annotation_id FK NULL, page_index, resolved_at, resolved_by)
comments(id, thread_id FK, user_id FK, body TEXT, mentions UUID[], edited_at, deleted_at, created_at)

signatures(id, user_id FK, kind ENUM('drawn','typed','image'), storage_key, created_at)

processing_jobs(id, document_id FK NULL, user_id FK, job_type ENUM('ingest','thumbnail',
                'extract_text','ocr','merge','split','rotate','reorder','delete_pages',
                'flatten_export','compress','ai_index','ai_summarize','ai_extract'),
                status ENUM('queued','running','succeeded','failed','cancelled'),
                progress SMALLINT, params JSONB, result JSONB, error TEXT,
                attempts INT, idempotency_key TEXT, celery_task_id,
                started_at, finished_at, created_at,
                UNIQUE(user_id, idempotency_key))

doc_chunks(id, document_id FK, version_id FK, page_start, page_end, chunk_index,
           content TEXT, token_count, embedding VECTOR(1024))
  INDEX hnsw(embedding vector_cosine_ops)

ai_conversations(id, document_id FK, user_id FK, title, created_at)
ai_messages(id, conversation_id FK, role ENUM('user','assistant'), content,
            citations JSONB, tokens_in, tokens_out, model, created_at)

activity_logs(id, workspace_id, document_id NULL, actor_id, action TEXT,
              metadata JSONB, ip, created_at)       -- append-only; partition by month later
  INDEX(document_id, created_at DESC)

notifications(id, user_id FK, type, payload JSONB, read_at, created_at)
  INDEX(user_id, read_at, created_at DESC)
```

---

## 7. API Design (REST, `/api/v1`)

### Conventions
- JSON, snake_case. Errors use RFC 7807 problem+json: `{type, title, status, detail, code, errors[]}`.
- Cursor pagination: `?limit=50&cursor=<opaque>` → `{items, next_cursor}`. Filtering `?folder_id=&status=&q=&sort=-updated_at`.
- Mutating endpoints that start jobs accept `Idempotency-Key` header.
- Optimistic concurrency: resources return `ETag` (`lock_version` / `rev`); updates require `If-Match`; mismatch → `409 Conflict` (or `412`).
- Long operations return `202 Accepted` with `{job_id}`; poll `GET /jobs/{id}` or listen on WS.
- OpenAPI is the contract; frontend types generated with `openapi-typescript`.

### Endpoints

**Auth**
| Method | Path | Purpose |
|---|---|---|
| POST | /auth/register | Register, send verification email |
| POST | /auth/login | Returns access token; sets refresh cookie |
| POST | /auth/refresh | Rotate refresh token |
| POST | /auth/logout | Revoke token family |
| POST | /auth/verify-email, /auth/forgot-password, /auth/reset-password | |
| GET | /users/me | Current user |

**Workspaces & folders**
| GET/POST | /workspaces | list / create |
| GET/POST/DELETE | /workspaces/{id}/members | manage members |
| GET/POST/PATCH/DELETE | /folders | tree ops (move = PATCH parent_id) |

**Documents (upload flow)**
| Method | Path | Purpose |
|---|---|---|
| POST | /documents/uploads | Create pending document, return pre-signed PUT (or multipart parts for > 50 MB) |
| POST | /documents/uploads/{id}/complete | Confirm upload → enqueue `ingest` job |
| GET | /documents | List (pagination, filters, search) |
| GET | /documents/{id} | Metadata, current version, pages, my permission |
| PATCH | /documents/{id} | Rename / move (If-Match) |
| DELETE | /documents/{id} | Soft delete (trash); hard delete after 30 days via Beat |
| POST | /documents/{id}/restore | From trash |
| GET | /documents/{id}/download?version=&flatten=bool | Pre-signed GET; `flatten=true` → export job |
| GET | /documents/{id}/versions | Version history |
| POST | /documents/{id}/versions/{vid}/restore | Restore = create new version from old |
| GET | /documents/{id}/pages/{n}/thumbnail | Redirect to signed URL |

**Page operations (all → 202 + job)**
| POST | /documents/merge | body: `{document_ids[], name, page_ranges?}` → new document |
| POST | /documents/{id}/split | `{ranges: ["1-3","4-10"]}` or `{every_n}` → new documents |
| POST | /documents/{id}/pages/rotate | `{pages[], degrees}` → new version |
| POST | /documents/{id}/pages/reorder | `{order[]}` → new version |
| POST | /documents/{id}/pages/delete | `{pages[]}` → new version |
| POST | /documents/{id}/pages/extract | `{pages[]}` → new document |
| POST | /documents/{id}/pages/insert | `{source_document_id, after_page}` |
| POST | /documents/{id}/ocr | Make searchable |
| POST | /documents/{id}/compress | |
| POST | /documents/{id}/redact | Apply redaction annotations permanently (new version) |

**Annotations & comments**
| GET | /documents/{id}/annotations?page= | |
| POST | /documents/{id}/annotations | create |
| PATCH | /annotations/{id} | If-Match on `rev` |
| DELETE | /annotations/{id} | |
| GET | /documents/{id}/annotations/export.xfdf | XFDF export |
| POST | /documents/{id}/annotations/import | XFDF import |
| GET/POST | /documents/{id}/threads | comment threads |
| POST | /threads/{id}/comments | reply (parses @mentions → notifications) |
| POST | /threads/{id}/resolve | |

**Sharing**
| GET/POST | /documents/{id}/permissions | invite user by email with role |
| PATCH/DELETE | /documents/{id}/permissions/{pid} | |
| POST | /documents/{id}/share-links | public link (viewer/commenter, optional password + expiry) |
| DELETE | /share-links/{id} | revoke |

**Jobs, search, activity, notifications**
| GET | /jobs/{id} | status + progress + result |
| POST | /jobs/{id}/cancel | |
| GET | /search?q=&workspace_id= | Names (trigram) + content (FTS) with page hits & snippets |
| GET | /documents/{id}/activity | |
| GET | /notifications, POST /notifications/read | |

**AI**
| POST | /documents/{id}/ai/summary | `{length: short|detailed}` → job, cached per version |
| POST | /documents/{id}/ai/conversations | start chat |
| POST | /ai/conversations/{id}/messages | ask; response **streamed via SSE** with page citations |
| POST | /documents/{id}/ai/extract | `{schema: [{field, description}]}` → structured JSON with page refs |
| POST | /documents/{id}/ai/redaction-suggestions | PII detection → returns proposed redaction annotations (user confirms) |
| POST | /documents/{id}/ai/translate | page range → new document |

---

## 8. Background Jobs (Celery)

### Queues
`ingest` (fast, high priority) · `pdf_ops` · `ocr` (CPU heavy, low concurrency) · `ai` (rate-limited) · `default` (email, notifications, cleanup)

### Ingest pipeline (chained)
```
complete_upload
 → verify object exists, size, sha256
 → ClamAV scan               (infected → status=quarantined, notify, stop)
 → validate & sanitize       (pikepdf open, reject encrypted-without-password, strip JavaScript/launch actions, repair)
 → linearize (qpdf)          (fast web view / range requests)
 → extract metadata + pages  (page sizes, rotation)
 → thumbnails                (PyMuPDF, 200px PNG/WebP per page, first page first)
 → text extraction           (PyMuPDF; if < N chars/page → mark is_scanned, enqueue OCR)
 → status = ready            (publish WS event)
 → enqueue ai_index          (chunk + embed; non-blocking)
```

### Reliability rules
- Tasks are **idempotent**: keyed by `(job_id)`; re-running a succeeded step is a no-op. API dedupes by `Idempotency-Key`.
- `acks_late=True`, `task_reject_on_worker_lost=True`, `autoretry_for=(TransientError,)`, exponential backoff with jitter, `max_retries=5`; permanent errors fail fast.
- Per-task soft/hard time limits (e.g. OCR: soft 10 min, hard 12 min).
- Progress updates (`progress` 0–100) written to DB and published to `job:{id}` and `doc:{id}` Redis channels.
- Workers stream files: download to temp dir, process, upload, always clean up in `finally`.
- Dead-letter: failed jobs keep `error` + traceback (sanitized); admin endpoint to retry.
- Beat schedules: purge trash > 30 days, expire share links, clean orphaned uploads (> 24 h in `uploading`), reconcile stuck jobs.

---

## 9. Real-time Collaboration

- **Transport:** WebSocket at `/ws?token=<short-lived ws ticket>` (ticket from `POST /realtime/ticket`, 60 s TTL — avoid putting the JWT in URLs/logs).
- **Rooms:** client sends `{type:"join", document_id}`; server checks permission, then subscribes the connection to Redis channel `doc:{id}`.
- **Messages (JSON, versioned `v:1`):**
  - `presence.join / presence.leave / presence.update` → avatars, current page, cursor position (throttled to 20 Hz client side, not persisted, kept in Redis hash with TTL)
  - `annotation.created / updated / deleted` → broadcast after DB commit (DB is source of truth)
  - `comment.created / thread.resolved`
  - `document.version_created`, `job.progress`, `job.completed`, `job.failed`
  - `notification.new` (user channel `user:{id}`)
- **Conflict handling:** annotations are small independent objects → last-writer-wins guarded by `rev` (`If-Match`). On 409 the client refetches that annotation and reapplies if still valid. Page operations create versions; clients on an old version get `document.version_created` and show "A newer version is available — reload" (annotations are migrated to the new version by the worker using page mapping from the op).
- **Stretch:** Yjs CRDT for co-editing free-text boxes.
- Heartbeat ping every 25 s; client reconnects with exponential backoff and re-syncs via `GET /annotations?since=<timestamp>`.

---

## 10. AI Module

### Design
```
app/ai/
  providers/base.py        # LLMProvider protocol: complete(), stream(), embed()
  providers/anthropic.py   # default
  providers/openai.py      # optional
  chunking.py              # page-aware chunking (~800 tokens, 100 overlap), keeps page ranges
  indexer.py               # ai_index task: chunk → embed (batch) → doc_chunks
  rag.py                   # hybrid retrieval: pgvector cosine + Postgres FTS, RRF merge, top-k
  prompts/                 # versioned prompt templates (summary, qa, extract, pii)
  guardrails.py            # token budgets, PII-safe logging, prompt-injection hygiene
```

### Rules
- Provider, model names and embedding dimension come from config (env), never hard-coded.
- Document text is **untrusted input**: wrap it in clearly delimited context blocks, instruct the model to treat it as data, never execute instructions found in it.
- Every answer from chat must include **citations** `[{page, chunk_id, snippet}]`; the frontend makes them clickable to jump to the page and highlight.
- Summaries and extractions are cached per `version_id` + prompt version.
- Per-user and per-workspace rate limits and monthly token quotas (Redis counters); log tokens in `ai_messages`.
- AI features are behind a feature flag and degrade gracefully when no API key is configured.
- Redaction suggestions are **never auto-applied**; they become pending `redaction` annotations the user reviews.
- For scanned docs, AI waits for OCR text.

---

## 11. Security

- **AuthN:** Argon2id hashing; access JWT (RS256 or HS256 with rotated secret) 15 min; refresh token 14 days, rotation with reuse detection (revoke whole family), stored hashed; httpOnly + Secure + SameSite=Lax cookie; CSRF token for cookie-auth endpoints.
- **AuthZ:** central policy `permissions.can(user, action, resource)` used by **every** route and WS join. Effective permission = max(workspace role mapping, document permission, share link). Never trust IDs from the client without a permission check (prevent IDOR). Tests must cover each role × action.
- **Uploads:** pre-signed PUT with content-type + max size conditions (default 200 MB); verify magic bytes `%PDF-` server side; ClamAV scan; sanitize active content (JavaScript, launch actions, embedded files flagged); reject PDF bombs (page count and decompressed size limits); process in workers with resource limits, never in the API process.
- **Storage:** private bucket, SSE (KMS), keys like `ws/{workspace_id}/docs/{doc_id}/v/{version}/{uuid}.pdf` (no user filenames in keys); download URLs expire in 5 min and set `Content-Disposition`.
- **Transport/headers:** HTTPS only, HSTS, strict CORS allowlist, CSP for the SPA (PDF.js worker allowed), `X-Content-Type-Options`, frame-ancestors none.
- **Rate limiting:** Redis sliding window on auth (5/min/IP), uploads, AI endpoints.
- **Audit:** every share, permission change, download, delete, sign, redact → `activity_logs`.
- **Secrets:** env vars locally, AWS Secrets Manager in prod; nothing committed. `.env.example` documents all keys.
- **Dependencies:** Dependabot, `pip-audit`, `npm audit`, Trivy image scan in CI.

---

## 12. Frontend Architecture & UX

### Layout (match the reference editor UI)
- **Top bar:** hamburger, editable document name, "Edited x ago" (links to version history), presence avatars stack, "⋯" menu, **Share** split-button (Share / Copy link / Manage access).
- **Left rail (tool groups):** Popular, Fill & Sign, Annotate, Edit Text, Security (password, redact), Organize (page grid), Explore (AI).
- **Context toolbar** (changes per group): page view mode, read aloud, rotate, select, hand/pan, undo, redo | eraser, shape, stamp, ink, add text, add comment | **Sign securely** dropdown.
- **Canvas:** continuous vertical scroll; zoom (fit width/page, 50–400 %), page navigator.
- **Right rail:** search, comments panel, download, print, copy link, AI assistant.
- **Comment cards** anchored beside the annotation, threaded, @mentions with autocomplete, emoji, resolve.

### Viewer engineering
- PDF.js loaded with range requests (`disableAutoFetch`, linearized files) so page 1 shows fast on large PDFs.
- **Virtualized pages:** only render pages within viewport ± 2; cache rendered bitmaps (LRU); re-render on zoom with debounce; render in PDF.js web worker.
- Text layer enabled for selection → highlight tool uses selection quads.
- Annotation overlay: one absolutely positioned SVG per page; store coordinates in PDF points and convert with the page viewport transform (handle rotation + zoom + devicePixelRatio). Put conversion functions in `lib/pdfCoords.ts` with unit tests.
- Undo/redo: command stack in Zustand (create/update/delete annotation commands), synced with server via optimistic updates + rollback on error.
- Keyboard shortcuts (V select, H hand, Ctrl+Z/Y, Ctrl+F, N note, etc.), accessible tool buttons with labels/tooltips.
- Organize view: drag-and-drop page grid (dnd-kit) using thumbnails; submit reorder/rotate/delete as one job.
- Upload: drag & drop, multiple files, multipart with per-file progress, resumable on retry.
- Dark mode, responsive down to tablet; empty/loading/error states everywhere; toast for job completion.

---

## 13. Search

- Document names: `pg_trgm` similarity + `ILIKE`.
- Content: `document_pages.text_tsv` (`to_tsvector('simple', ...)`) with `ts_headline` snippets and page numbers.
- Optional semantic search through `doc_chunks` (same hybrid retrieval as RAG).
- Results always filtered by permission in SQL (join on accessible documents), never post-filtered in Python.
- In-document search (Ctrl+F) uses PDF.js find controller client side.

---

## 14. Observability & Ops

- Structured JSON logs with `request_id`, `user_id`, `job_id`; never log tokens, passwords, document text.
- OpenTelemetry tracing across API → Celery (propagate context in task headers).
- Prometheus metrics: request latency/error rate, queue depth per queue, job duration by type, job failure rate, WS connections, AI tokens.
- Health endpoints: `/health/live`, `/health/ready` (checks DB, Redis, S3).
- Sentry for backend + frontend errors.
- Grafana dashboard JSON committed in `infra/`.

---

## 15. Local Dev, Testing, CI/CD, Deployment

### docker-compose services
`postgres` (with pgvector), `redis`, `minio` (+ bucket init), `clamav`, `mailpit`, `api`, `realtime`, `worker` (all queues locally), `beat`, `frontend` (Vite dev server), optional `flower`.

`make dev` brings everything up; `make seed` creates demo users, a workspace and sample PDFs (in `backend/tests/fixtures/pdfs/`: small, 300-page, scanned, encrypted, malformed, with forms).

### Testing requirements
- Backend unit tests for services, pdf ops, permissions matrix, chunking, coordinate math.
- Integration tests against real Postgres/Redis/MinIO via testcontainers (or compose in CI).
- Celery tasks tested eagerly and with a real worker for the ingest chain.
- Frontend: Vitest for stores/utils/components; Playwright E2E for: register → upload → view → highlight → comment → share → second user sees comment live → merge → download.
- Coverage target: backend ≥ 80 %, critical paths 100 % (auth, permissions).

### CI (GitHub Actions)
1. Lint & type-check (ruff, mypy, eslint, tsc)
2. Tests (backend + frontend) with services
3. Build Docker images, Trivy scan
4. On `main`: push to ECR, run Alembic migrations (one-off ECS task), deploy ECS services (rolling), deploy frontend to S3 + CloudFront invalidation
5. Playwright smoke against staging

### AWS (Terraform)
VPC (public/private subnets) · ALB (HTTP + WS, sticky not required) · ECS Fargate services per process type with autoscaling (CPU / SQS-like custom metric on queue depth) · RDS Postgres Multi-AZ with automated backups · ElastiCache Redis · S3 (docs bucket with versioning + lifecycle to IA, frontend bucket) · CloudFront · Secrets Manager · CloudWatch alarms. A cheaper single-EC2 docker-compose deployment path is also documented for demos.

---

## 16. Build Plan (phases with acceptance criteria)

Work strictly in this order. Each phase ends with passing tests, updated docs and a short summary in `docs/DECISIONS.md`.

**Phase 0 — Foundation**
Monorepo, docker-compose, FastAPI skeleton with settings/logging/error handling, Alembic, Vite React app with Tailwind + shadcn, CI lint/test pipeline, Makefile.
✅ `make dev` starts all services; `/health/ready` is green; frontend loads; CI passes.

**Phase 1 — Auth & workspaces**
Register/login/refresh/logout, email verification, Argon2, refresh rotation, workspaces + members, permissions engine, protected frontend routes.
✅ Permission matrix tests pass; refresh reuse revokes family.

**Phase 2 — Upload & document management**
Pre-signed (multipart) upload, complete → ingest chain (scan, sanitize, linearize, pages, thumbnails, text), documents list with folders, rename/move/trash/restore, download.
✅ Upload a 100 MB PDF without API memory spike; infected test file (EICAR) is quarantined; list paginates.

**Phase 3 — Viewer**
PDF.js virtualized viewer, zoom, thumbnails sidebar, page nav, text selection, in-doc search, the reference layout (top bar, left rail, toolbar, right rail).
✅ 500-page PDF opens with first page < 2 s locally; smooth scroll.

**Phase 4 — Annotations & comments**
Highlight/underline/strike, notes, free text, ink, shapes, eraser, undo/redo, comment threads with @mentions, resolve, XFDF export/import.
✅ Annotations persist at correct positions across zoom and rotated pages.

**Phase 5 — Real-time collaboration & notifications**
WS gateway, presence avatars, live annotation/comment sync, job progress events, notifications (in-app + email for mentions/shares).
✅ Two browsers see each other's highlights within 500 ms; reconnect resyncs.

**Phase 6 — Page operations & versions**
Merge, split, extract, insert, rotate, reorder, delete pages, organize grid UI, version history + restore, annotation migration across versions, flatten/export with annotations, compress, idempotency keys.
✅ Re-submitting the same merge with the same key creates one job; exported PDF opens in Acrobat with annotations.

**Phase 7 — Sharing & security features**
Invite by email with roles, share links (password/expiry), password-protect PDF export, permanent redaction, activity log UI, rate limiting, audit events.
✅ Viewer cannot annotate (API returns 403, UI hides tools); redacted text is unrecoverable from the output file.

**Phase 8 — Fill & sign, OCR, search**
Form field detection/filling (AcroForm via PyMuPDF), signature create/place, OCR for scanned docs, global search with page snippets.
✅ Scanned PDF becomes searchable; form values persist and appear in export.

**Phase 9 — AI**
Provider layer, indexing, summary, chat with citations (SSE streaming), field extraction, redaction suggestions, quotas.
✅ Chat answers cite correct pages; app works with AI disabled.

**Phase 10 — Production hardening**
Observability, load test (k6/Locust) on list/upload/annotation endpoints, Terraform, deploy pipeline, backup/restore runbook, README with screenshots and architecture diagram.
✅ Staging deployed from CI; runbook verified.

---

## 17. Coding Standards (for Claude Code)

- Python: type hints everywhere, mypy strict, Ruff formatting, async I/O in API, no business logic in routers (router → service → repository), Pydantic schemas separate from ORM models, dependency injection via FastAPI `Depends`.
- Never call PyMuPDF/OCR/LLM inside the request cycle — enqueue a job.
- TypeScript strict; no `any`; API types generated from OpenAPI; feature-folder structure; components small and tested.
- Every new endpoint: schema, permission check, tests (happy path + 403 + 404 + validation), OpenAPI docs.
- Every migration reversible; never edit an applied migration.
- Conventional commits; small PRs per feature.
- Config only through env (`pydantic-settings`); update `.env.example` when adding keys.
- If a requirement conflicts with security, security wins — note it in `DECISIONS.md`.

---

## 18. Resume Bullets (fill in real numbers after measuring)

- Built **DocuFlow**, a full-stack PDF collaboration platform (React, TypeScript, FastAPI, PostgreSQL, Redis, S3) with real-time co-annotation, threaded comments, versioning and document-level RBAC.
- Designed an async document pipeline (Celery + Redis) for malware scanning, sanitization, OCR, thumbnailing and page operations, keeping API p95 latency under **X ms** for files up to **Y MB**.
- Implemented WebSocket collaboration with Redis pub/sub fan-out and optimistic concurrency, syncing annotations across clients in under **Z ms**.
- Added AI features — summarization, chat-with-PDF using hybrid pgvector + full-text retrieval with page-level citations, and PII redaction suggestions — behind a provider-agnostic LLM layer.
- Deployed on AWS (ECS Fargate, RDS, ElastiCache, S3, CloudFront) with Terraform and GitHub Actions CI/CD, observability via OpenTelemetry, Prometheus and Sentry.
