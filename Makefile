.DEFAULT_GOAL := help
SHELL := /bin/bash
COMPOSE := docker compose
UV := uv run

.PHONY: help install dev dev-all prod prod-logs down logs ps migrate revision downgrade test test-unit test-integration \
        cov lint fmt typecheck check seed fixtures worker shell clean

help: ## Show targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*?## "}{printf "  \033[36m%-18s\033[0m %s\n",$$1,$$2}'

install: ## Install deps + pre-commit hooks
	uv sync
	$(UV) pre-commit install

dev: ## Start the full backend stack (postgres, redis, s3, clamav, mailpit, api, realtime, worker, beat)
	@test -f .env || cp .env.example .env
	$(COMPOSE) up -d --build
	@echo "API      http://localhost:8000/docs"
	@echo "Ready    http://localhost:8000/health/ready"
	@echo "S3 console http://localhost:9001   Mailpit http://localhost:8025"

dev-all: ## Backend stack + the frontend dev server (needs ../docuflow-frontend)
	@test -d ../docuflow-frontend || (echo "clone docuflow-frontend next to this repo first" && exit 1)
	@test -f .env || cp .env.example .env
	$(COMPOSE) --profile frontend up -d --build
	@echo "App      http://localhost:5173   (make seed for demo data)"

prod: ## Single-server production stack (needs .env.production; see docs/runbooks/deploy.md)
	$(COMPOSE) -f docker-compose.prod.yml --env-file .env.production up -d --build

prod-logs: ## Tail the production stack's logs
	$(COMPOSE) -f docker-compose.prod.yml --env-file .env.production logs -f --tail=100

down: ## Stop the stack
	$(COMPOSE) down

logs: ## Tail logs
	$(COMPOSE) logs -f --tail=100

ps: ## Service status
	$(COMPOSE) ps

migrate: ## Apply migrations (against DATABASE_URL)
	$(UV) alembic upgrade head

revision: ## New migration: make revision m="add foo"
	$(UV) alembic revision --autogenerate -m "$(m)"

downgrade: ## Roll back one migration
	$(UV) alembic downgrade -1

test: ## All tests (integration tests run when TEST_DATABASE_URL is set)
	$(UV) pytest

test-unit: ## Unit tests only
	$(UV) pytest tests/unit

test-integration: ## Integration tests against the compose Postgres
	TEST_DATABASE_URL=postgresql+psycopg://docuflow:docuflow@localhost:5432/docuflow_test $(UV) pytest tests/integration

cov: ## Tests with coverage report
	$(UV) pytest --cov --cov-report=term-missing

lint: ## Ruff lint + format check
	$(UV) ruff check .
	$(UV) ruff format --check .

fmt: ## Auto-format and fix
	$(UV) ruff format .
	$(UV) ruff check . --fix

typecheck: ## mypy (strict)
	$(UV) mypy app tests scripts

check: lint typecheck test ## Everything CI runs

seed: ## Demo users, a shared workspace and the sample PDFs (after `make dev`)
	$(UV) python scripts/seed.py

fixtures: ## Regenerate tests/fixtures/pdfs
	$(UV) python scripts/make_fixtures.py

worker: ## Run a worker on the host for all queues
	$(UV) celery -A app.worker worker -Q ingest,pdf_ops,ocr,ai,default --loglevel INFO

shell: ## Python shell with app on path
	$(UV) python

clean: ## Remove caches
	rm -rf .pytest_cache .mypy_cache .ruff_cache htmlcov .coverage coverage.xml
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
