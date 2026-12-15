"""Gunicorn settings for the API image (`gunicorn -c infra/docker/gunicorn.conf.py app.main:app`).

Prometheus multiprocess mode: every worker process writes its metrics to files in
PROMETHEUS_MULTIPROC_DIR and `/metrics` aggregates them, whichever worker answers the scrape.
The directory is emptied when the master starts, as the client library requires.
"""

import os
import shutil

# Must be set before anything imports prometheus_client: the library picks its
# single- or multi-process value store once, at import time.
_dir = os.environ.setdefault("PROMETHEUS_MULTIPROC_DIR", "/tmp/prometheus")  # noqa: S108
shutil.rmtree(_dir, ignore_errors=True)
os.makedirs(_dir, exist_ok=True)

bind = os.environ.get("GUNICORN_BIND", "0.0.0.0:8000")
workers = int(os.environ.get("GUNICORN_WORKERS", "2"))
worker_class = "uvicorn.workers.UvicornWorker"
graceful_timeout = 30
# SSE answers (AI chat) are long-lived; the AI relay caps itself at 300 s.
timeout = 330
accesslog = "-"


def child_exit(_server: object, worker: object) -> None:
    from prometheus_client import multiprocess  # noqa: PLC0415 — after the env var is set

    multiprocess.mark_process_dead(worker.pid)  # type: ignore[attr-defined]
