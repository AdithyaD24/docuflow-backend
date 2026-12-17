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

---

## Phase 1 — Auth & workspaces (2026-12-11)

### D-010 Session model: access JWT in memory, refresh token in an httpOnly cookie
The access token (15 min, HS256) is returned in the response body and kept in memory by the SPA;
it's sent as `Authorization: Bearer`. The refresh token is an opaque 256-bit random string stored
only as SHA-256, set in an `httpOnly; SameSite=Lax` cookie scoped to `/api/v1/auth` (`Secure` in
staging/prod). Only `/auth/refresh` and `/auth/logout` read the cookie, and both require a
double-submit CSRF token (`docuflow_csrf` cookie echoed in `X-CSRF-Token`). Bearer-authenticated
endpoints aren't CSRF-able, so they need no token.

### D-011 Strict refresh rotation; reuse kills the family
Each refresh revokes the presented token and issues a new one in the same `family_id`. Presenting
an already-revoked token revokes every token in that family (other devices' families are
untouched). The revocation is committed *before* the 401 is returned, otherwise the request's
rollback would undo it. There is deliberately no grace window: the frontend must single-flight
refreshes across tabs (e.g. a BroadcastChannel lock), or concurrent tabs will trip reuse detection.

### D-012 JWT algorithm pinned to HS256
The spec allows RS256 or HS256. Only HS256 is implemented (one service verifies its own tokens),
and decoding pins the algorithm list, so `alg: none`/algorithm-confusion tokens are rejected.
Staging and production refuse to start with the default or a short (< 32 chars) `JWT_SECRET`.
RS256 can be added if a separate service ever needs to verify tokens.

### D-013 Stateless email-verification and password-reset tokens
No table exists for these in §6, so they are purpose-bound JWTs (`typ` claim; a verification
token cannot be used as a reset token). The verification token carries the email, so it dies if the
address changes. The reset token carries a fingerprint of the current password hash, so it is
single-use and dies after any password change. A reset also revokes all refresh tokens and marks
the email verified. Links put the token in the URL **fragment** so it never reaches server logs.

### D-014 Anti-enumeration where cheap
Login returns one message for unknown email and wrong password, and runs Argon2 against a dummy
hash when the user doesn't exist (equal timing). Forgot-password always returns 202.
`/auth/register` does return 409 for a taken email; hiding it would need an email-only signup
flow. That's accepted, and the endpoint is rate-limited.

### D-015 Rate limiting
Redis sliding window (sorted set), 5/min/IP shared across register, login, forgot-password and
reset-password, with `Retry-After` on 429. It **fails open** if Redis is unreachable (logged), so a
Redis outage doesn't lock everyone out. Client IP is `request.client.host`; deployed servers must run
with `--proxy-headers` and `--forwarded-allow-ips` set to the ALB.

### D-016 Permission policy details
The ladder is viewer < commenter < editor < owner (plus admin for workspace administration).
Choices the spec leaves open:
- **Commenters may annotate** (highlights, notes), like comment-mode in Acrobat/Lumin. Viewers may not.
- Workspace **admins have owner-level rights on every document** in the workspace; editors are
  editors, viewers are viewers.
- **Only document owners (and workspace owner/admins) may share or delete**; editors may edit
  pages, sign and redact.
- **404 vs 403:** a subject with no access at all gets 404 so existence never leaks (IDOR); a
  subject who can see the resource but lacks the action gets 403.
- Workspaces have exactly one owner. Only the owner may add or remove admins, the owner can't be
  removed or leave, and members can leave on their own. Ownership transfer is out of scope for Phase 1.
- Adding a workspace member requires an existing account. Email invitations to people without an
  account arrive with document sharing in Phase 7.

### D-017 Every user gets a personal workspace
Registration creates "<name>'s workspace" owned by the new user, so uploads always have a home.

### D-018 Emails are lower-cased on write
`users.email` is CITEXT (case-insensitive lookups), and services also normalize to lower case so
stored values and outgoing mail are consistent.

### D-019 Testing without a database
Services depend on repository protocols (`app/repositories/interfaces.py`). Unit tests run the real
routers and services against in-memory fakes (`tests/fakes.py`), so every auth and permission rule
is exercised on every run. `tests/integration/` runs the SQL repositories, the grant resolver and
the full auth flow on real Postgres (CI, or `make test-integration`). Services commit explicitly
at the end of each mutation instead of relying on the request dependency's teardown.

### D-020 SMTP without TLS/auth for now
`send_email` uses plain SMTP (Mailpit locally). STARTTLS and credentials for SES are added with the
notification work in Phase 5.

---

## Phase 2 — Upload & document management (2026-12-11)

### D-021 Upload protocol
`POST /documents/uploads` creates the document in `uploading` and returns either one presigned
PUT (≤ 50 MB) or a multipart plan (part size ≥ 16 MB, within S3's 5 MB minimum and 10 000-part
cap). The client declares the exact size up front; `complete` checks the stored object's size
matches (else 400, object deleted, document failed), and the worker checks it again against
`UPLOAD_MAX_BYTES` before downloading. Presigned PUT can't enforce a size cap by itself, so these
two checks are the enforcement. The landing key is deterministic
(`ws/{ws}/uploads/{doc}/original.pdf`), so `complete` needs no stored state. Upload URLs live for
1 h (slow links); download URLs for 5 min (spec §11).
**Bucket CORS** (S3 in prod) must allow PUT from the SPA origin and **expose the `ETag` header**:
the browser needs it to complete multipart uploads.

### D-022 Ingest is one task with checkpoints, not a Celery chain
The spec sketches a chain. A single `ingest_document(job_id)` task running the steps in order with
progress checkpoints is simpler to make idempotent, cancel and report on: one job row, one retry
policy, no partial chain states. The file-level work (`pipelines/processing.py`) is pure;
orchestration (`pipelines/ingest.py`) writes version 1, pages and "ready" in **one transaction**,
and object keys are pinned to the job id, so a retry overwrites its own partial uploads. Transient
errors (S3 5xx, DB failover, clamd down) retry with exponential backoff up to 5 times; anything
else fails the job with a user-facing code.

### D-023 Scan before parsing, whatever the file type
ClamAV runs on the raw bytes **before** the `%PDF-` magic check and before any PDF library
touches them. A renamed executable is quarantined as malware rather than merely rejected as "not
a PDF", and the spec's EICAR acceptance test exercises the scanner. A unit test caught the
original ordering. `CLAMAV_ENABLED=false` is allowed only in local/test (startup refuses it
otherwise).

### D-024 Sanitization specifics
- Rejected: user-password-encrypted PDFs (`encrypted`), non-PDFs (`not_a_pdf`), unrepairable
  files (`corrupt`), more than `PDF_MAX_PAGES` (5 000) pages or `PDF_MAX_OBJECTS` objects (bomb guard).
- Removed: open actions, document/page/annotation `/AA`, JavaScript name tree, any action of type
  JavaScript/Launch/ImportData/RichMediaExecute/Rendition/GoToE (including `/Next` chains), and
  XFA. AcroForm fields are kept for Phase 8.
- Kept but flagged in the job result: embedded files and file attachments.
- Owner-password restrictions are dropped; qpdf repairs what it can (reported as `repaired`).
- Output is optimized for PDF.js range requests (originally linearized; see D-039).

### D-025 Thumbnails are 200 px PNG
PyMuPDF writes PNG natively; WebP would add Pillow to the worker image for a modest size win.
Rendered at the displayed (rotated) orientation, page 1 first.

### D-026 Quarantined uploads
The raw object stays under `uploads/` (never served: there's no version to download) for forensic
review, and the owner gets a `document.quarantined` notification. Trashing the document then
purges it with everything else.

### D-027 Downloads return JSON; thumbnails redirect
The SPA authenticates with a Bearer header, which browsers don't send on redirects to S3, so
`GET /documents/{id}/download` returns `{url, file_name, expires_in}`. Every download is written to
`activity_logs`. Document detail embeds a presigned thumbnail URL per page, so the page sidebar
needs no extra round trips; `GET …/pages/{n}/thumbnail` (307) exists for single images.
`flatten=true` returns 501 until the export job in Phase 6.

### D-028 Page numbering
URLs use 1-based page numbers (`/pages/{n}`), matching how users and range strings ("1-3") count.
Payloads use 0-based `page_index`, matching the database and PDF.js.

### D-029 Optimistic concurrency
`PATCH /documents/{id}` requires `If-Match` with the ETag (`"<lock_version>"`): missing → **428**,
stale → **412**. `lock_version` is SQLAlchemy's version column, so a concurrent write the check
didn't see still fails at the database.

### D-030 Folder rules
Names are unique among live siblings (case-sensitive). Moves are checked for cycles with a
recursive CTE. A folder must be empty to delete (409 `folder_not_empty`), which avoids a recursive
trash with unclear restore semantics. Restoring a document whose folder is gone puts it at the
workspace root.

### D-031 Realtime events are best-effort
Workers publish `job.progress`, `job.completed`, `job.failed`, `document.ready` and
`notification.new` to `job:{id}`, `doc:{id}` and `user:{id}`. Publishing never fails a job; the
database stays the source of truth and clients resync on reconnect (Phase 5 gateway).

### D-032 Workers only for PDF libraries
The API enqueues tasks by name (`send_task`), so the API process never imports PyMuPDF/pikepdf. A
test imports `app.main` in a fresh interpreter and asserts neither library is loaded.

### D-033 OCR is deferred to Phase 8
Ingest marks `is_scanned` when the average extractable text is under 25 characters per page.
The OCR job that makes such documents searchable belongs to Phase 8.

### D-034 Licensing note
PyMuPDF is AGPL-3.0 (or commercial). That's fine for a portfolio or open-source project; a closed
commercial deployment needs an Artifex licence or a swap to pdfium/pypdfium2 for rendering.

### D-035 RustFS replaces MinIO for local dev and CI
MinIO stopped publishing community container images in 2025 (`minio/minio` is gone from Docker
Hub), which broke the first Phase 2 CI run. RustFS (`rustfs/rustfs`, pinned) is an
S3-compatible drop-in on the same port. Nothing in the app is vendor-specific: it speaks plain S3
via boto3, and production uses AWS S3. Bucket creation moved from the `minio/mc` image to
`python -m app.storage.bootstrap`, run by the compose `migrate` service and in CI. It also sets
bucket CORS (exposing `ETag`) where the server supports it.

### D-036 Timestamps are set in Python (plus database defaults)
A server-side `onupdate=now()` expires `updated_at` after every UPDATE. Reading it afterwards
(e.g. to serialize the response) then triggers a lazy load, which raises `MissingGreenlet`
under asyncio. CI caught this on rename and restore. `created_at`/`updated_at` now use Python
`default`/`onupdate` (UTC), so the ORM always knows them; the `server_default now()` columns stay
for raw SQL, so the schema is unchanged. A unit test guards the convention.

### D-037 Image scan: patch OS packages, report findings as annotations
The `python:3.12-slim-bookworm` base image lags behind Debian security updates, so the CI Trivy
scan (CRITICAL/HIGH, fixable only) failed. The runtime stage now runs `apt-get upgrade`. Trivy
writes JSON, and `scripts/trivy_annotations.py` turns findings into check annotations and still
fails the job, so findings can be read without log access. The scan stays blocking.

### D-038 Viewer source URL (`GET /documents/{id}/view`)
The viewer needs the PDF bytes with HTTP Range support (spec §12, linearized files). It gets a
presigned *inline* URL for the current version from `GET /documents/{id}/view`. That URL needs
only `document.read`, is not written to the activity log (§11 audits downloads, not reads), and
has the same 5-minute TTL as downloads. PDF.js streams through a custom range transport in the
SPA, which asks for a fresh URL and retries when S3 answers 403 because the URL expired. That
keeps the short TTL without breaking long viewing sessions. Bucket CORS now exposes
`Content-Range`, `Accept-Ranges` and `Content-Length`.

### D-039 Viewer copies use object streams, not linearization (measured)
Spec §12 asks for linearized files so page 1 shows fast. Measured with the frontend's viewer E2E
(500 pages, 5.3 MB, modeled 20 MB/s with 40 ms latency and 6 connections):

| Stored file | Time to first page | Bytes loaded before page 1 |
|---|---|---|
| qpdf linearized | 910 ms | 5.29 MB (the whole file) |
| linearized + object streams | 846 ms | 5.28 MB (the whole file) |
| object streams, not linearized | 423 ms | 0.29 MB |

The cause is in PDF.js. A document resolves only after `checkLastPage`, which looks up the last
page's dictionary in the page tree, which reads every page dictionary. Linearization puts each
page's dictionary in that page's section, so they are spread across the whole file. Object
streams pack them together near the start. Ingest therefore saves with
`object_stream_mode=generate` and without linearization. The goal (page 1 fast via range
requests) wins over the stated means. Tests assert that page dictionaries live in object
streams.

## Phase 4 — Annotations & comments

### D-040 Who may change which annotation
Reading annotations and threads needs `document.read`. Creating one, and changing or deleting
your own, needs `document.annotate` (commenter and up). Changing or deleting **someone else's**
also needs `document.edit` (editor and up), so a commenter can't erase a colleague's markup.
Redaction marks also need `document.redact` and signatures `document.sign` (both editor), since
both lead to permanent changes later. Comment edits are author-only; deleting someone else's
comment needs `document.edit`. Anyone who can comment can resolve or reopen a thread. People
without any access get 404 (never 403) for annotations, threads and comments, like documents.

### D-041 Geometry contract
Geometry is stored in PDF user space, in points, unrotated, origin bottom-left: the page's own
coordinate system, the same one PDF annotation dictionaries and XFDF use. That is what makes
positions independent of zoom and page rotation (the Phase 4 acceptance test): the viewer
applies both when it draws. Each type has exactly one shape (`rects`, `rect`, `paths`,
`start`/`end`), validated with `extra="forbid"` and normalized (x0 < x1, y0 < y1). Coordinates
must be finite and within ±100 000 pt. They are not checked against the page box, because only
the CropBox size is stored, not its origin, and user space may be offset. Size limits: 500
rects, 200 ink strokes, 20 000 points, 20 000 characters of content. Style is a whitelist
(colors `#rrggbb`, opacity, stroke width, font size, icon name) so no CSS or markup reaches
other users' browsers.

### D-042 Concurrency, undo and retries
- Every write bumps `rev`. `PATCH` requires `If-Match: "<rev>"`; a mismatch is **412**
  `etag_mismatch`, as for documents (D-029), rather than the 409 that spec §9 also allows.
  `DELETE` takes `If-Match` optionally.
- Deletes are soft so that undo can bring the same annotation back (`POST
  /annotations/{id}/restore`, same id, threads still attached) and so resyncs can carry
  tombstones.
- `POST .../annotations` accepts a client-generated `id`. Retrying the same create returns the
  original with 200; the same id from someone else, or on another document, is 409. The SPA uses
  this for optimistic drawing and safe retries.
- The list filter is `?page_index=` (0-based, like the field), not the spec's `?page=`, so it
  can't be mistaken for the 1-based page numbers used by the thumbnail route.

### D-043 Resync with `?since=`
`GET /documents/{id}/annotations` returns `synced_at`, the server time before the query ran.
Passing it back as `since` returns everything changed after it, tombstones included. Writes
commit in a different order than their timestamps, so the server reads 5 s further back. The
client merges by `id`/`rev`, so overlap costs only a few duplicates. A new
`(document_id, updated_at)` index (migration 0002) serves this query.

### D-044 Mentions and threads
- A mention is the token `@[Name](user:<uuid>)`, inserted by the SPA's picker, so renames never
  break it.
- The server keeps only mentioned people who can read the document. Others are dropped
  silently, so mentions can't be used to probe who exists. A mention can't target yourself, and
  a comment can mention at most 20 people.
- Each kept mention creates a `comment.mention` notification and a `notification.new` event on
  `user:{id}`. Email for mentions is Phase 5. Editing a comment notifies only people newly
  mentioned.
- Replying to a resolved thread reopens it.
- `GET /documents/{id}/mentionable?q=` (not in the spec) feeds the picker. It lists workspace
  members and people the document is shared with, and needs `document.comment`.

### D-045 XFDF
- **Export** (`document.download`, audited as `annotations.exported`) writes the standard
  elements (`highlight`, `underline`, `strikeout`, `redact`, `text`, `freetext`, `ink`,
  `square`, `circle`, `line`, `stamp`). Quads are in Acrobat order. Comments on an annotation
  become `text` replies with `inreplyto`. Signatures export as a `Signature` stamp until Phase 8
  stores their images. Page-level threads have no position and are not exported.
- **Import** (`document.annotate`) parses with `defusedxml`, which rejects DTDs and entities
  (XXE, entity expansion). Bodies are capped at 2 MB and 5 000 annotations, so parsing happens
  in the request (plain XML, no PDF libraries).
- Every imported annotation gets a new id and the importer as author. Re-importing therefore
  duplicates rather than overwriting someone's work.
- Replies, popups and unsupported types are skipped and reported. So are entries the importer's
  role doesn't allow (e.g. a commenter importing redactions).
- Import publishes a single `annotations.imported` event (clients refetch) instead of thousands
  of `annotation.created`.

## Phase 5 — Real-time collaboration & notifications

### D-046 WebSocket auth with one-time tickets
`POST /realtime/ticket` swaps the access token for a random 256-bit ticket. Redis stores only
its SHA-256, for 60 s, and the gateway consumes it with `GETDEL`, so a ticket that leaks from a
log can't be replayed. The spec writes `/ws?token=`; the parameter is named `ticket` so nobody
mistakes it for the JWT. An unknown, expired or reused ticket, or an inactive user, is accepted
and then closed with 4401: browsers can't read HTTP status codes from a failed handshake, but
they can read close codes. CORS doesn't apply to WebSockets, so the gateway checks `Origin`
against the CORS allowlist itself (cross-site WebSocket hijacking) before it spends the ticket.
Clients without an `Origin` header (not browsers) are allowed; they still need a ticket.

### D-047 Gateway design
- One Redis pub/sub connection per gateway process, multiplexed across its sockets. A channel
  is subscribed while at least one local socket needs it. Redis messages are already the wire
  format, so they are forwarded without re-encoding.
- Each socket has a bounded send queue (512). A client that falls behind is closed with 1013
  instead of buffered without limit. It reconnects and resyncs, which costs less than unbounded
  gateway memory.
- If the pub/sub connection breaks, events published meanwhile are lost. When it recovers, the
  gateway resubscribes and sends `resync` to every socket, and clients refetch with `?since=`
  (D-043). The database stays the source of truth.
- Limits per socket: messages of at most 4 KB (1009), 40 messages/s with a burst of 60 (4429),
  20 rooms, 50 watched jobs. Malformed messages get an `error` reply and the socket stays open.
- Every join checks `document.read` through the same `permissions.can` policy as REST. "No
  access" and "doesn't exist" give the same `document_not_found`. Access is re-checked on every
  heartbeat (25 s), so someone removed from a document stops receiving its events within one
  heartbeat (`left {reason: "forbidden"}`).
- Sockets live for hours and DB sessions must not, so each check opens its own short session.
- The server pings every 25 s and closes a socket it hasn't heard from in 65 s (4408).
- Events are not filtered per sender: a client ignores its own presence by `connection_id`, and
  ignores annotation events whose `rev` it already has.

### D-048 Presence
Presence lives in one Redis hash per document, `presence:doc:{id}`, with one field per
connection (not per user, so two tabs are two cursors). Each entry holds the page and a cursor
in PDF points, so cursors land correctly at any zoom or rotation. Entries are refreshed on every
heartbeat and pruned on read once older than 75 s. That clears entries a crashed gateway left
behind without a sweeper. The key has a 120 s TTL. Clients throttle cursor updates to 20 Hz; the
server drops anything faster than 25 Hz to allow for jitter. Presence is never written to
Postgres (spec §9).

### D-049 Job progress
Workers already publish `job.*` to `job:{id}` and `doc:{id}`. People in a document's room get
them through the room. `job.watch {job_id}` (owner, or anyone who can read the job's document,
the same rule as `GET /jobs/{id}`) streams a job without joining its document, for example
upload progress in the library. Polling `GET /jobs/{id}` remains the fallback.

### D-050 Notifications and email
- `GET /notifications?unread=&limit=&cursor=` returns the newest first, keyset-paged by UUIDv7
  id, plus `unread_count`. `POST /notifications/read` takes either `{ids: [...≤100]}` or
  `{all: true}`. Ids that belong to someone else are ignored rather than rejected: the update
  is scoped to the caller, so it reveals nothing.
- Services create notification rows in their own transaction. After the commit, `Notifier`
  publishes `notification.new` and queues the email on Celery's `default` queue. Delivery is
  best effort: a broker or Redis failure is logged and never fails a request that has already
  committed.
- Only mentions (`comment.mention`) and being added to a workspace
  (`workspace.member_added`) are emailed. Processing failures stay in the app. Inactive users
  get no email.
- "Email for shares": document-level sharing by email arrives in Phase 7 and will reuse
  `Notifier`. In Phase 5, the share that exists, being added to a workspace, notifies and
  emails.
- Subjects are reduced to one line and capped at 150 characters (no header injection). Ids in
  links are URL-encoded. Bodies are plain text.
- There are no notification preferences yet (they aren't in the spec). Adding them is a
  per-type check in `Notifier`.


## Phase 6 — Page operations & versions (2026-12-14)

### D-051 One worker pipeline, two libraries
Page operations (`app/pdf/ops.py`) use pikepdf: copying page objects keeps fonts, forms and
structure intact and is fast. Export and compress use PyMuPDF, which can write annotation
appearance streams and resample images. Every op's output goes through the same
`sanitize_and_extract` step as an upload before it becomes a version, so a version is always
sanitized, viewer-optimized and has page rows, text and thumbnails. Range parsing lives in
`app/pdf/ranges.py` (no PDF libraries) so the API can validate requests without importing
worker code.

### D-052 Versions, base-version pinning and one op at a time
- Rotate, reorder, delete, organize, insert, compress and restore each produce version N+1.
  The API records the version the request was made against (`base_version_id`). The worker
  commits only if the document still points at it; otherwise the job fails with
  `version_conflict` rather than discarding someone else's change.
- Only one version-producing job may be queued or running per document. The check runs under
  the document row lock, and a second request gets 409 `operation_in_progress`. Exports,
  merges, splits and extracts don't change the source and are not limited.
- The organize grid sends the final page list (`[{page, rotate}]`) to
  `POST /pages/organize`, which is one job and one version (spec §12). Rotate, reorder and
  delete are expressed as organize plans but keep their own job types for history.
- Restore copies the old file into a new version: history is append-only and a restore can
  itself be undone.

### D-053 Annotations follow their pages
Each op returns a page map (old index → new index, or none if the page is gone). In the commit
transaction, the base version's annotations move to the new version, and their `rev` and
`updated_at` are bumped. Annotations whose page was deleted are tombstoned, so `?since=` resync
reports them as deleted. Page-level comment threads move the same way; a thread whose page is
gone becomes document-level. Geometry needs no transform: it is stored in unrotated PDF space
(D-041), and rotation and insertion don't change page boxes. Restore and compress keep each
annotation on the same index if that page still exists.

Race: an annotation created while the op commits could land on the old version. Creating an
annotation now reads the current version under a shared row lock
(`lock_current_version`, `FOR SHARE`). That waits for the worker's `FOR UPDATE` and then sees
the new version. Annotation updates are already serialized by their own row lock.

### D-054 Idempotency keys
Every job-starting endpoint accepts `Idempotency-Key`, scoped per user (the existing
`UNIQUE(user_id, idempotency_key)`). The job stores a hash of the operation, its target and its
body:
- Same key and same request: the original job, with no new job and no new dispatch, even if it
  already finished.
- Same key and a different request: 409 `idempotency_key_reused`.
- Two concurrent first requests: the unique constraint picks one, and the loser answers with
  the winner's job.

Documents created by merge, split and extract get their ids when the job is created
(`params.outputs`). A retried worker therefore reuses its object keys and finds the documents
it already made instead of duplicating them.

### D-055 Export with annotations
`POST /documents/{id}/export {flatten, version}` (and the spec's
`GET /download?flatten=true`, which now answers 202 with a job) writes our annotations as
standard PDF annotation objects: Highlight, Underline, StrikeOut, Text, FreeText, Ink, Square,
Circle, Line (with arrow ends) and Redact. The author is the annotation's title, and its comment
thread goes into the popup text, so Acrobat lists them in its Comments pane. `flatten=true`
bakes them into the page content. Redactions are exported as redaction *marks*; applying them
permanently is Phase 7.

The file goes to `exports/` under a key derived from the job id. `GET /jobs/{id}/download`
gives the job's creator a presigned URL after re-checking document access, and is audited as a
download. Job responses drop internal `*_key` fields.

### D-056 New documents from merge, split and extract
New documents go into the source's workspace: the first document's, for a merge. Split and
extract also use the source's folder; merge takes an optional `folder_id`. They require
`workspace.create_content` there, plus `document.download` on every source, because their
content is copied. Merge takes at most 20 documents and a split at most 100 outputs.


## Phase 7 — Sharing & security (2026-12-15)

### D-057 Redaction is permanent and takes history with it
`POST /documents/{id}/redact` turns the current version's redaction marks into a new version.
MuPDF's `apply_redactions` deletes the glyphs under each area from the content stream, blanks
image pixels and drops vector art that touches it. The file is then saved with `garbage=4`, so
the old streams are gone and are not just hidden under a box. Metadata and existing PDF
annotations are dropped, because they can quote the removed text. The tests decompress every
stream of the output and look for the text.

Older versions and previous exports still contain the content, so by default
(`purge_history=true`) they are deleted: their rows go in one transaction, and their objects
are removed from storage afterwards. Purging is as destructive as deleting the document, so it
needs `document.delete` (owner). An editor can redact with `purge_history=false`, which keeps
history restorable. *Security over convenience:* after a purge, restore can't bring the content
back, by design. The redaction marks are consumed (tombstoned); all other annotations stay
where they are.

### D-058 Password-protected export without storing the password
`POST /export {password}` encrypts the result with AES-256 (PDF 2.0, R6). The owner password is
random, so nobody can lift restrictions with the open password. The password never touches
Postgres:
- It isn't in the job params or the idempotency hash, only a `protected` flag.
- It is kept in Redis under the job id with a TTL (`EXPORT_PASSWORD_TTL_SECONDS`), and the
  worker deletes it when the job settles.
- A job that runs after the TTL fails with `password_expired`.

There's no `cryptography` dependency and no key management, and a database dump never contains
the password.

### D-059 Sharing: invitations, links and guests
- **Who manages access:** `document.share` (the owner, and workspace owners/admins).
  `owner` can't be granted. Changing a role by hand detaches the grant from any link.
- **Invitations by email:** an existing account gets a grant, an in-app notification and an
  email. Any other address gets a pending grant (`email` set, `user_id` null) and an invitation
  email. Pending grants are claimed when that address is *verified*, never at sign-up, so
  registering with someone else's address gains nothing.
- **Share links:**
  - The token is 256-bit, returned once and stored as SHA-256. The password is hashed with
    Argon2id. Links can have an expiry and can be revoked.
  - The token travels in request bodies (`POST /share/info`, `/share/open`), never in a URL
    path. The app's URL is `/s#<token>`, and fragments aren't sent to servers, so it stays out
    of access logs.
  - Opening a link is limited to `SHARE_LINK_RATE_LIMIT_PER_MINUTE` per IP, against password
    guessing. Failed passwords are audited.
- **Signed in:** opening a link grants its role to that person, tied to the link
  (`document_permissions.share_link_id`, cascade). Revoking or expiring the link ends that
  access. A higher existing grant is never lowered.
- **Guests:** a guest gets a short-lived share token (JWT purpose `share`, at most
  `SHARE_SESSION_TTL_SECONDS` and never beyond the link's expiry). It is valid only on
  `/share/session/*` (document, view URL, annotations, threads), and each request re-checks that
  the link is live. Guests are read-only even with a commenter link: commenting needs an account,
  so every comment has an author.

### D-060 Activity feeds
- `GET /documents/{id}/activity` is for editors and above. It shows whitelisted metadata only,
  with no IPs or internal keys.
- `GET /workspaces/{id}/activity` is the audit trail for workspace owners/admins, including IPs.
- Both use keyset pagination on `(created_at, id)`.
- New audit events: `document.shared`, `document.invited`, `document.permission_changed`,
  `document.unshared`, `document.left`, `share_link.created`, `share_link.opened`,
  `share_link.password_failed`, `share_link.revoked`, `document.history_purged` and
  `job.redact`.

### D-061 Rate limits per user, not only per IP
Auth stays per IP (spec §11). Every request that starts a job (page ops, exports, redaction) is
limited per user (`JOB_RATE_LIMIT_PER_MINUTE`, default 30). Annotation, comment and invitation
writes are limited per user too (`WRITE_RATE_LIMIT_PER_MINUTE`, default 600, far above
interactive use). This way one account can't starve the workers, and a NAT doesn't punish a
whole office. Over the limit, requests get 429 with `Retry-After`.

### D-062 Forms: fields per version, values per document
- **Detection:** the worker reads AcroForm widgets with PyMuPDF whenever it stores a version,
  at ingest and in every page operation, and keeps them in `form_fields` with rects in PDF
  user space (the same coordinates as annotations, D-041). The API never opens the PDF.
- **Values:** values go in `form_values`, keyed by `(document_id, field name)` and not by
  version. They survive page operations and OCR as long as the names stay the same.
- **Writing:** values are written into the file only on export, and baked into the page when
  flattening. The stored versions stay exactly as uploaded.
- **Validation:** `PUT /documents/{id}/form` merges values by name, and `null` clears a value.
  Each value is checked against the field: the type, the choice options, `max_length`, and
  read-only status. Every problem comes back in one 422.
- **Permissions:** filling needs `document.sign` (editor and up), the same permission as the
  "Fill & Sign" tools. Reading the form needs `document.read`.
- **Older documents:** documents ingested before Phase 8 have no field rows until their next
  version. We chose that over a backfill job.
- **Tables:** `form_fields` and `form_values` aren't in spec §6. The model test lists them
  explicitly.

### D-063 OCR as a versioned job, automatic for scans
- **Tool:** `ocrmypdf` with Tesseract, in `mode="skip"`, so only pages without text get a text
  layer. The output is a plain PDF, not PDF/A, because PDF/A conversion can change how a page
  looks.
- **Pipeline:** the result goes through the same version pipeline as page operations. It's
  sanitized again, text is extracted into `document_pages` and so into the generated
  `text_tsv`, annotations carry over page for page, and `is_scanned` is recomputed. It runs on
  the `ocr` queue with a 10/12-minute limit.
- **Automatic OCR:** when ingest finds a scan (fewer than 25 characters per page), it queues
  an OCR job owned by the document owner. That job is created in the same transaction that
  marks the document ready. Turn this off with `OCR_AUTO_ON_INGEST`.
- **Manual OCR:** editors can also run `POST /documents/{id}/ocr` with a validated Tesseract
  language code. A strict regex keeps the code safe before it reaches a subprocess.
- **Tesseract missing:** the job fails with `ocr_unavailable` instead of hanging. CI installs
  Tesseract, so the end-to-end check, "a scanned PDF becomes searchable", runs there.

### D-064 Signatures are vector data; image upload deferred
- **Saved signatures:** drawn strokes (points in 0..1 of the box, so a signature can be
  resized) or a typed name. They are small JSON in `signatures.data`, so `storage_key` is now
  nullable, and there's a limit of 20 per person.
- **Placing:** a placed signature is a `signature` annotation that copies the strokes or the
  name. Deleting a saved signature never changes signed documents.
- **Export:** signatures are always burned into the page content (drawn paths, or Times-Italic
  text). An editable "signature" annotation would mean nothing.
- **Image upload (deferred, security over the requirement):** a stamped image would need its
  own pipeline before it enters PDFs: a malware scan, re-encoding to strip metadata and
  polyglots, and size limits. Until that pipeline exists, people draw or type.
- **Legal status:** these are visual signatures with an audit trail (spec §1 non-goals).
  PAdES is out of scope.

### D-065 Global search
- **Names:** `word_similarity` (pg_trgm), so a typo in one word still matches, together with
  an escaped `ILIKE` substring match.
- **Page text:** `websearch_to_tsquery('simple', q)` against `document_pages.text_tsv` of each
  document's current version, ranked with `ts_rank_cd`. Any input is valid syntax, so a query
  never causes an error.
- **Snippets:** `ts_headline` runs only on the top N rows. It marks matches with control
  characters, which the API turns into `highlights` offsets over plain text. No HTML travels
  in results, so the client can't render an injected tag.
- **Permissions:** results are filtered by `accessible_documents()` inside the SQL (spec §13).
  Scoping the search to a workspace requires membership; anything else gets 404.

### D-066 AI indexing is lazy; chunks never span pages
- **When:** an index (`doc_chunks`) is built the first time an AI feature touches a version,
  inside that job. It is not built at ingest. Most documents are never sent to AI, and nothing
  is spent while AI is off. Every new version, including after OCR, simply indexes on first
  use. A transaction-scoped advisory lock per version stops two jobs from chunking the same
  version at once.
- **Chunks:** about 800 tokens with 100 tokens of overlap, estimated at 4 characters per
  token. A chunk always stays within one page, so a citation to a chunk is a citation to
  exactly one page, the one the viewer jumps to. Spec §10 allows page ranges; single pages
  make citations exact.
- **Embeddings:** Voyage (`voyage-3.5`, 1024 dimensions, matching the pgvector column) when
  `VOYAGE_API_KEY` is set. Without a key, retrieval uses full-text ranking only. Chunks that
  were stored without vectors get embedded later, once a key exists.
- **Retrieval:** a document that fits `AI_CONTEXT_TOKEN_BUDGET` (150k by default) goes to the
  model whole, with nothing left out. A larger document is ranked two ways: by Postgres FTS
  (an OR of the question's words, through the GIN expression index from migration 0006) and
  by pgvector cosine similarity. The two rankings are merged with Reciprocal Rank Fusion
  (k = 60), and the top 8 chunks are sent in reading order. Extraction and PII detection walk
  a large document in budget-sized windows. A summary uses the first window and marks the
  result `truncated`.

### D-067 Providers: Anthropic Claude by default, OpenAI slot not implemented
- **Model:** the default is `claude-opus-5-5`, with `AI_EFFORT=medium`. Model and effort come
  from env (spec §10). Every call streams and reads the final message, so long documents
  never hit HTTP timeouts.
- **Citations:** these are Claude's own. Sources go in as a custom-content `document` block
  (one text block per chunk, with citations enabled), and the answer cites
  `content_block_location` indexes. The worker maps those indexes to chunk and page. The model
  never types a page number, so a page number can't be made up.
- **Structured output:** extraction and PII detection use `output_config.format` with a
  strict JSON schema. That can't be combined with citations, so those prompts label each
  block with its page instead. The model's output is still checked: pages outside the
  document are dropped, only the requested fields are kept, and PII must actually be found
  on its page.
- **Prompt caching:** the document block comes first and is marked cacheable, so follow-up
  chat questions about a whole document read it from the cache.
- **Refusals:** `stop_reason: refusal` is reported, never raised. The server-side fallback
  (`AI_REFUSAL_FALLBACK=default`) is on by default and can be turned off.
- **OpenAI:** spec §10 lists it as optional. `AI_PROVIDER=openai` fails with a clear error
  rather than being half-built. The provider protocol in `app/ai/providers/base.py` is what
  an implementation must satisfy.
- **Fake provider:** `AI_PROVIDER=fake` answers from the document text deterministically.
  It drives the tests and local demos without a key, and config refuses it in staging and
  production.

### D-068 Chat streams worker → Redis Stream → SSE
- **Conflict:** CLAUDE.md says "never call LLMs in the request path", and spec §7 wants chat
  answers streamed over SSE.
- **Resolution:** the POST stores the question, queues `answer_question` on the `ai` queue,
  and returns a `text/event-stream`. The worker appends `status`, `delta`, `done` and `error`
  events to the Redis Stream `ai:chat:<question id>`, which expires after 10 minutes. The API
  only relays that stream, reading it from the beginning, so it doesn't matter which side
  starts first. The API sends `: ping` keep-alives and gives up after 5 minutes.
- **Durability:** the answer is stored in `ai_messages` whatever happens to the connection.
  Its citations are `[{page, chunk_id, snippet, spans}]`, where `spans` are the answer's
  character ranges each citation supports. A client that loses the stream lists the
  messages.
- **Retries:** chat tasks don't retry, because a person is waiting. The task is not
  `acks_late`, so a worker crash never answers the same question twice. A question left
  unanswered blocks a new question for at most 5 minutes.

### D-069 AI caching, quotas and permissions
- **Caching:** summary, extraction and suggestion jobs are cached by a hash of version id,
  prompt version and request. An identical request reuses the queued, running or finished
  job (`cached: true`) and spends no tokens. Any reader of the document may reuse it, since
  the result only restates the document.
- **Quotas:** monthly Redis counters per user (2M tokens) and per workspace (20M). The API
  checks them before queuing work, and the worker adds the real usage. A request may finish
  slightly over the limit. Exact counts per message are in `ai_messages`. Quotas fail open
  when Redis is down, the same as rate limits.
- **Rate limit:** 20 AI requests per user per minute, and the `ai` queue is rate-limited
  per worker.
- **Permissions:** summary, extraction and chat need read access. Redaction suggestions need
  the redact permission (editor or above), because they lead to redactions. Chats are
  private to their author and disappear when access to the document is lost.
- **Scanned documents:** a scan gets 409 `document_needs_ocr` until OCR has given it text
  (spec §10).
- **Suggestions:** redaction suggestions come back as page rectangles for review. Nothing is
  annotated or redacted automatically (spec §10).
- **Activity:** AI jobs appear in the document's activity feed. Chat questions don't, so
  collaborators never see what someone asked.

## Phase 10 — Production hardening (2026-12-15)

### D-070 `/metrics` is closed by default
- **Access:** Prometheus metrics show route names, traffic volume and queue backlogs.
  `/metrics` (API and realtime) answers 404 unless `METRICS_TOKEN` is set. When it is set,
  the scrape needs `Authorization: Bearer <token>`, compared in constant time. A wrong or
  missing token also gets 404, so the endpoint's existence isn't revealed.
- **Public ALB:** it also returns 404 for `/metrics`, so scraping happens inside the VPC.
  Security wins over scrape convenience.
- **Labels:** HTTP metrics use the route *template*. FastAPI 0.167 reports routes of included
  routers without their prefix, so the middleware recovers the prefix from the request path.
  Raw ids never become label values, which keeps cardinality bounded and avoids leaking ids.

### D-071 Worker metrics go through Redis; blank S3 settings mean "real AWS"
- **Worker metrics:** Celery tasks run in other processes and on other hosts. The
  `task_prerun` / `task_postrun` signals add counts, total seconds and histogram buckets to
  small Redis hashes. The API's collector turns them into a counter and a histogram when
  scraped, and reads queue depth live with `LLEN` on the broker. This needs no push gateway
  and no worker HTTP port. A Redis outage shows up as `docuflow_metrics_redis_up 0`, not as
  a failed scrape.
- **API processes:** gunicorn workers are aggregated with prometheus_client's multiprocess
  mode (`infra/docker/gunicorn.conf.py`). The config sets `PROMETHEUS_MULTIPROC_DIR` before
  anything imports prometheus_client, because the library chooses its value store at import
  time. CI's metrics check caught a version that imported it first.
- **S3 settings:** in AWS the tasks use their IAM role and real S3. Empty
  `S3_ENDPOINT_URL` / `S3_ACCESS_KEY_ID` / … values now mean "unset", where before they
  stayed as empty strings and boto failed.

### D-072 Tracing is opt-in and joins API → Celery
- **Turning it on:** OpenTelemetry starts only when `OTEL_EXPORTER_OTLP_ENDPOINT` is set, and
  the SDK is imported lazily.
- **What's instrumented:** FastAPI is instrumented, with health and metrics probes excluded.
  The Celery instrumentation runs in both the API (the producer) and the workers, so the
  trace context travels in task headers and one trace covers the request and the job it
  queued.
- **Sampling:** parent-based, with a ratio (`OTEL_SAMPLE_RATIO`).
- **Logs:** every log line gets `trace_id`.

### D-073 The load test and the backup drill run in CI
- **Why CI:** there is no staging account yet (see D-075), so the Phase 10 checks that can run
  without one run on every push, against a real stack: Postgres, Redis, S3 (RustFS), the API
  under gunicorn exactly as in the image, and a Celery worker.
- **k6 (`loadtest/api.js`):**
  - Covers document list, annotation list and create, and a full presigned upload.
  - Thresholds: p95 under 300–500 ms per endpoint, under 1 % errors, and every ingest
    finishing.
  - Abuse rate limits are raised for this job only, because it measures capacity; the
    limiters have their own unit tests.
  - The `staging` profile ramps to 150 virtual users for a real environment.
- **Metrics check:** after the run, CI checks that `/metrics` reports the annotation route
  and successful jobs, and that it answers 404 without the token.
- **Backup drill:** the database the load test filled is backed up with `scripts/backup.sh`,
  restored into an empty database with `scripts/restore.sh` (checksum, empty-target guard,
  Alembic head check), and compared table by table.
- **Dependency audit:** `pip-audit` is now blocking (it was advisory until Phase 10).

### D-074 Terraform: one stack module, two environments
- **Layout:** `infra/terraform/modules/stack` composes the network, data, app, frontend and
  alarms modules. `envs/staging` and `envs/production` differ only in inputs:
  - production gets Multi-AZ RDS and Redis, one NAT per AZ, and deletion protection;
  - staging gets a single NAT and smaller instances.
- **Choices:**
  - The SPA and API share one CloudFront origin (`/api/*`, `/ws` → ALB). Cookies stay
    first-party, and the SPA's CSP needs no third-party origins.
  - ClamAV runs as a sidecar of the PDF workers.
  - RDS generates and rotates its own master password.
  - App secrets are a single Secrets Manager JSON secret that an operator fills, never
    Terraform state.
  - S3 documents are versioned, KMS-encrypted, TLS-only, and move to IA after 30 days.
  - ECR tags are immutable.
- **Deploying:** GitHub Actions deploys through an OIDC role limited to `main` or the GitHub
  environment, with no stored AWS keys.
- **Checked on every push:** CI runs `terraform fmt` and `terraform validate` for both
  environments.

### D-075 Staging deploy is wired but waits for an AWS account
- **What's wired:** the `Deploy` workflow builds an immutable SHA-tagged image, runs
  migrations as a one-off task (a failure stops the rollout), updates every service with the
  circuit breaker on, and smoke-tests `/health/ready`.
- **Why it's waiting:** it needs an AWS account, certificates and DNS. No credentials exist
  for this project, and creating cloud resources costs money, so that is the owner's call.
- **Until then:** while `AWS_DEPLOY_ROLE_ARN` is unset, the job skips with a notice instead of
  failing.
- **Status:** the Phase 10 acceptance item "staging deployed from CI" stays open until the
  steps in `docs/runbooks/deploy.md` are done. Everything else in Phase 10 is verified in CI.

### D-076 Single-server production stack; SMTP with TLS and login
- **Why:** AWS (D-074) costs money. `docker-compose.prod.yml` runs the whole app on one
  server: Postgres, Redis, RustFS, ClamAV, the migrations, the API under gunicorn, realtime,
  one worker for every queue, beat, the frontend's nginx image, and Caddy. Only Caddy
  publishes ports. It gets Let's Encrypt certificates for the app's domain and for a second
  storage domain, because presigned URLs are signed for the host the browser calls, so
  storage needs its own public name.
- **Same image as AWS:** the stack runs with `ENVIRONMENT=production`, so the same safety
  checks apply: a real JWT secret, ClamAV on, no fake AI.
- **Proven in CI on every push:** a job builds both images, starts the stack with `localhost`
  names (Caddy's local CA), and checks the SPA's CSP, register and login over HTTPS, and the
  storage CORS preflight from the app's origin.
- **Email:** the mailer previously spoke only plain SMTP, which works with Mailpit but not
  with hosted providers. `SMTP_SECURITY` (`none` / `starttls` / `ssl`), `SMTP_USERNAME` and
  `SMTP_PASSWORD` add TLS (always certificate-verified) and login.


## D-077: Free hosting on Oracle Cloud with continuous deployment (Phase 10 follow-up)
- **Why:** the user wants a free production deployment. One Oracle Cloud Always Free Ampere
  A1 VM (4 OCPU / 24 GB, ARM64) runs `docker-compose.prod.yml` (D-076). Runbook:
  `docs/runbooks/oracle.md`.
- **Pipeline:** `Deploy (Oracle)` runs in each repository after CI passes on `main`, or by
  hand with a `ref` (which is how you roll back).
  - It builds an ARM64 image on GitHub's native `ubuntu-24.04-arm` runner, which avoids slow
    QEMU emulation.
  - It pushes the image to GHCR, tagged with the commit SHA.
  - It runs `scripts/deploy_server.sh` on the VM over SSH, then a public smoke test.
- **Credentials:** the VM pulls with the job's own short-lived `GITHUB_TOKEN`, piped over SSH
  and logged out afterwards. No long-lived registry credential lives on the server. The SSH
  key and the pinned host key are repository secrets.
- **Rollback:** `deploy_server.sh` records the running images in `.deploy.env`. A release
  that isn't healthy within the timeout is replaced by the previous image, and for the
  backend also the previous commit, so compose and Caddy changes roll back too. The run then
  fails. CI proves this on every push: it deploys a deliberately broken image and checks the
  API is healthy afterwards.
- **ARM:** `clamav/clamav` is amd64-only, so both compose files use the multi-arch
  `clamav/clamav-debian` image.
- **Public health:** the frontend nginx proxies `/health/` to the API, so uptime checks and
  smoke tests can see readiness from the public origin. The endpoint reports only ok/failed
  per dependency.
- **AWS stays:** the Terraform/ECS pipeline (D-074) is still there, renamed `Deploy (AWS)`.
  Both skip themselves until they are configured.

## D-078: Rebuild the OS-package layer daily
- **Why:** the image scan failed on CVE-2026-150246 (shadow: `passwd`, `login`). Debian had
  already shipped the fix in bookworm-security (DLA-4990-1), and the Dockerfile runs
  `apt-get upgrade` (D-037). But the GitHub Actions build cache kept reusing an older layer,
  so the fix never reached the image.
- **How:** the runtime stage takes `ARG APT_REFRESH`, and every image build (CI, Deploy
  (Oracle), Deploy (AWS)) passes the current UTC date. The apt layer is rebuilt at most once a
  day; the rest of the cache is unaffected.
