# Observability

## Logs

- **Format:** JSON lines on stdout (structlog). In AWS they go to CloudWatch Logs
  `/ecs/docuflow-<env>/<service>`.
- **Fields on every line:**
  - `request_id`, which is also the `X-Request-ID` response header;
  - `user_id` and `job_id` where known;
  - `trace_id` when tracing is on.
- **Never logged:** tokens, passwords and document text. `redact_sensitive` scrubs these keys
  as a safety net.

## Metrics (Prometheus)

| Metric | Type | Labels | Source |
| --- | --- | --- | --- |
| `docuflow_http_requests_total` | counter | method, route (template), status | API middleware |
| `docuflow_http_request_duration_seconds` | histogram | method, route | API middleware (time to first byte) |
| `docuflow_jobs_total` | counter | task, state (SUCCESS/FAILURE/RETRY) | Celery signals → Redis |
| `docuflow_job_duration_seconds` | histogram | task | Celery signals → Redis |
| `docuflow_queue_depth` | gauge | queue | broker `LLEN` at scrape time |
| `docuflow_ai_tokens_total` | counter | | AI workers → Redis |
| `docuflow_ws_connections` | gauge | | realtime process |
| `docuflow_metrics_redis_up` | gauge | | 0 when worker stats can't be read |

- **Where to scrape:**
  - `GET /metrics` on the API, port 8000, for everything except WebSockets;
  - `GET /metrics` on the realtime gateway, port 8001, for WebSocket connections.
- **Access:** both need `Authorization: Bearer $METRICS_TOKEN` and answer 404 otherwise. The
  public ALB also blocks `/metrics`, so scrape from inside the VPC (Prometheus, or the ADOT
  collector to Amazon Managed Prometheus).
- **Multiple processes:** under gunicorn, the API aggregates all worker processes through
  `PROMETHEUS_MULTIPROC_DIR`, set up by `infra/docker/gunicorn.conf.py`.
- **Dashboard and alerts:** import `infra/grafana/docuflow-dashboard.json`. Load
  `infra/grafana/alerts.yml` as Prometheus rules.

## Traces (OpenTelemetry)

- **Turning it on:** set `OTEL_EXPORTER_OTLP_ENDPOINT`, for example
  `http://otel-collector:4318`, and optionally `OTEL_SAMPLE_RATIO`.
- **What's instrumented:** FastAPI requests and Celery tasks. The trace context travels in
  Celery task headers, so an upload request and the ingest job it queued show up as one
  trace.
- **Not traced:** health and metrics probes.

## Errors

Sentry reports errors when `SENTRY_DSN` is set, for the API, realtime and workers. No PII is
sent.

## Where to look first

| Symptom | Look at |
| --- | --- |
| Slow pages | Dashboard "Request latency by route" → trace of a slow request |
| Uploads stuck "processing" | `docuflow_queue_depth{queue="ingest"}`, worker-pdf logs, `docuflow_jobs_total{state="FAILURE"}` |
| Realtime not updating | `docuflow_ws_connections`, realtime logs, Redis health |
| AI errors / cost | `docuflow_ai_tokens_total`, worker-ai logs (`ai_*` events, no content) |
