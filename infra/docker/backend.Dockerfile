# syntax=docker/dockerfile:1.7
# One image, many processes (api, realtime, worker-*, beat): the command differs per service.

ARG PYTHON_VERSION=3.12

FROM python:${PYTHON_VERSION}-slim-bookworm AS builder
COPY --from=ghcr.io/astral-sh/uv:0.5 /uv /uvx /bin/
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /srv
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-install-project --no-dev
COPY app ./app
COPY alembic ./alembic
COPY alembic.ini README.md ./
COPY infra/docker/gunicorn.conf.py ./infra/docker/gunicorn.conf.py
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev

FROM python:${PYTHON_VERSION}-slim-bookworm AS runtime
# pikepdf (bundles qpdf), PyMuPDF and psycopg[binary] ship their native libraries in their
# wheels. `apt-get upgrade` pulls Debian security fixes newer than the base image (D-037).
# curl is only for the HEALTHCHECK. Tesseract + Ghostscript serve ocrmypdf on the `ocr` queue
# (Phase 8); more languages: add tesseract-ocr-<code> packages.
# APT_REFRESH (CI passes today's date) invalidates this layer's build cache daily, otherwise a
# cached layer would keep shipping packages that Debian has since fixed.
ARG APT_REFRESH=0
RUN echo "apt refresh: ${APT_REFRESH}" && apt-get update \
    && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends curl tesseract-ocr tesseract-ocr-eng ghostscript \
    && rm -rf /var/lib/apt/lists/*
RUN groupadd --system app && useradd --system --gid app --home /srv app
WORKDIR /srv
COPY --from=builder --chown=app:app /srv /srv
ENV PATH="/srv/.venv/bin:$PATH" PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER app
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
    CMD curl -fsS http://localhost:8000/health/live || exit 1
CMD ["gunicorn", "-c", "infra/docker/gunicorn.conf.py", "app.main:app"]
