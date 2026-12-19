# 0009. Docker compose for infrastructure; GitHub Actions CI with service containers

- Status: Accepted
- Date: 2026-12-20

## Context
Three stateful services (Postgres+pgvector, Redis, OpenFGA) must start identically on a laptop and in CI.
Drive_Orchestrator's CI ran unit tests only; for a security-critical system, invariant tests must run against the
real authorization server and database.

## Decision
- `infra/docker-compose.yml`: `postgres` (pgvector image, PG 17), `openfga-migrate` (one-shot), `openfga`, `redis`;
  pinned version tags (digests in week 6), health checks, `depends_on: condition: service_healthy`, named volumes.
- API and worker run on the host via `uv run` during development (fast reload); containerised in week 6.
- **GitHub Actions** jobs: `lint` (ruff check + format check), `typecheck` (mypy), `test-unit` (no services),
  `test-integration` (services via compose, then migrations + seed + integration/invariant tests), `authz-model`
  (`fga model test`). Eval runs on demand (`workflow_dispatch`) and on main.
- Pre-commit: ruff, ruff-format, gitleaks, end-of-file/whitespace fixers.

## Alternatives considered
- *Testcontainers-python:* nice per-test isolation, but slower and needs Docker inside the test runner; compose is
  simpler and matches local development.
- *Kubernetes manifests now:* premature for a single-node system.

## Consequences
- Local development needs Docker (Docker Desktop on Windows/macOS). Unit tests do not.
- CI minutes increase (~3–5 min for the integration job). Acceptable.
