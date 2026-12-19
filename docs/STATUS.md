# Status

_Last updated: 2026-12-20, end of Phase 2 (scaffold)._

## Done
- **Phase 0:** reference repos cloned read-only under `reference/` (git-ignored). `docs/REUSE.md` maps what to port.
- **Phase 1:** PRD, ARCHITECTURE, THREAT_MODEL, EVALUATION, ROADMAP, ADR 0001–0010. Owner approved ADR-0006
  (fastembed runtime) and ADR-0010 (identity from a signed token).
- **Phase 2:** uv project (Python 3.12 pinned, ≥ 3.11 supported), package layout (`api/ core/ worker/ cli/ eval/
  classifier/ authz/ infra/ migrations/ tests/`), `infra/docker-compose.yml` (pgvector 1.0.0-pg17, redis 8.8.6,
  OpenFGA v1.23.1 with a Postgres datastore, health checks), Alembic migration `0001` (documents, chunks with
  HNSW, ingestion_jobs, query_audit, acl_events, acl_overrides), Makefile, `.env.example`, pre-commit
  (ruff, gitleaks), GitHub Actions (lint+typecheck, unit, authz-model, integration).

## Verified locally
- ruff, mypy, pytest green. Migration upgrade → downgrade → upgrade on PostgreSQL 16.2 + pgvector 0.6.2.
- **Not verified locally:** `docker compose` (Docker not installed on the dev machine) and the CI workflow (not pushed).

## Next
- Phase 3: walking skeleton: LocalFolderSource, parse/chunk/embed/store, OpenFGA tuples, `POST /query`, revocation, invariant tests.

## Known issues
- Docker is not installed on the dev machine. Local verification uses a native stand-in (see below); compose is untested.
- `make` is not installed on Windows. Every Makefile target is a `uv run ...` command you can run directly.

## Local verification without Docker (dev machine stand-in)
Not part of the repo. In the session scratchpad:
- Postgres 16.2 + pgvector 0.6.2 via the `pgserver` pip package (no iterative HNSW scans in this version).
- OpenFGA v1.23.1 and the `fga` CLI v0.9.0, Windows binaries from the official GitHub releases (checksums verified).
- No Redis: ingestion runs with `INGEST_MODE=inline`.

## How to resume in a fresh session
1. `git log --oneline` to see the last finished phase; read this file and `docs/ROADMAP.md`.
2. `uv sync`, then `uv run pytest`.
3. With Docker: `make up && make migrate`. Without Docker: see the stand-in above.
4. If `reference/` is missing:
   `git clone --depth 1 https://github.com/RuchitPahadia/Drive_Orchestrator reference/drive-orchestrator`
5. Continue from "Next". The original brief's phases: 2 scaffold → 3 walking skeleton → 4 eval harness → 5 README/handoff.
