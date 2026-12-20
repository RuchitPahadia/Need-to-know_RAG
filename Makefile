# Every target wraps a `uv run ...` command; on Windows without make, run those commands directly.
COMPOSE := docker compose -f infra/docker-compose.yml

.PHONY: help up down reset migrate seed test test-integration authz-test eval lint fmt typecheck check

help:  ## list targets
	@grep -E '^[a-z-]+:.*##' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-18s %s\n", $$1, $$2}'

up:  ## start Postgres+pgvector, Redis, OpenFGA and wait until healthy
	$(COMPOSE) up -d --wait postgres redis openfga  # not the one-shot openfga-migrate: --wait fails on an exited container

down:  ## stop services (keeps data volumes)
	$(COMPOSE) down

reset:  ## stop services and delete data volumes
	$(COMPOSE) down -v

migrate:  ## apply database migrations
	uv run nkrag migrate

seed: migrate  ## migrate, create the OpenFGA store/model, then ingest sample_data/ (inline)
	uv run nkrag seed

test:  ## unit + invariant tests (no services needed)
	uv run pytest

test-integration:  ## tests against real Postgres/OpenFGA/Redis (needs `make up`)
	uv run pytest -m integration

authz-test:  ## OpenFGA model tests (needs the `fga` CLI)
	fga model test --tests authz/model.fga.yaml

eval:  ## generate the Brackenfold corpus, ingest it, run every eval case, write eval/results/latest.md
	uv run nkrag eval

lint:  ## ruff lint + format check
	uv run ruff check .
	uv run ruff format --check .

fmt:  ## auto-format
	uv run ruff format .
	uv run ruff check --fix .

typecheck:  ## mypy
	uv run mypy api core worker cli eval classifier tests

check: lint typecheck test  ## everything CI runs without services
