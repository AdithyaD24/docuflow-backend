# DocuFlow Backend — notes for Claude Code

**Read `docs/PROJECT_SPEC.md` first. It is the single source of truth.** Log every judgment call
in `docs/DECISIONS.md`. Build phases strictly in order (spec §16); a phase is done only when its
acceptance criteria pass.

This repo is the **backend only** (API, realtime gateway, Celery workers). The React SPA lives in
the separate `docuflow-frontend` repository and consumes `/api/v1/openapi.json`.

## Commands
- `make check`: ruff + mypy strict + pytest (what CI runs)
- `make dev`: full docker-compose stack; `make migrate`, `make revision m="..."`
- `make test-integration`: tests against the compose Postgres (needs `TEST_DATABASE_URL`)

## Rules (spec §17, enforced by tests/unit/test_architecture.py where possible)
- router → service → repository. `services/` and `repositories/` never import FastAPI/Starlette;
  services raise `app.core.errors.AppError` subclasses, which render as RFC 7807 problem+json.
- Never call PyMuPDF / OCR / LLMs in the request path. Enqueue a Celery task on the right queue
  (`app/worker/tasks/<queue>.py`) and return 202 + `{job_id}`.
- File bytes never pass through the API: presigned URLs only (`app/storage/s3.py`); object keys
  come from `app/storage/keys.py` and never contain user filenames.
- Every route and WS join goes through `app.permissions.can(...)` (from Phase 1).
- Every new endpoint needs a schema, a permission check, tests (happy, 403, 404, 422) and OpenAPI docs.
- Migrations must be reversible; never edit an applied one. Every FK has an explicit `ondelete` and an
  index (checked by tests/unit/test_models.py).
- Config only via env (`app/core/config.py`); add new keys to `.env.example`.
- mypy strict, no `Any` leaks in public signatures; Ruff clean.
- When security and a requirement conflict, security wins. Note it in DECISIONS.md.
