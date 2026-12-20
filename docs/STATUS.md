# Status

_Last updated: 2026-12-20, after the full-system audit and its fixes (Phase 3.5)._

## Done
- **Phase 0:** reference repos cloned read-only under `reference/` (git-ignored). `docs/REUSE.md` maps what to port.
- **Phase 1:** PRD, ARCHITECTURE, THREAT_MODEL, EVALUATION, ROADMAP, ADR 0001–0010 (0006 and 0010 accepted by the owner).
- **Phase 2:** uv project, layout, docker compose, Alembic `0001`, Makefile, `.env.example`, pre-commit, GitHub Actions.
- **Phase 3 (walking skeleton):**
  - `authz/model.fga` + `model.fga.yaml` (19 checks, 4 list-objects; `fga model test` passes) + generated `model.json`.
  - `LocalFolderSource` (`sample_data/docs` + `acl.yaml`, fail-closed validation); `GoogleDriveSource` designed and stubbed.
  - Ingestion (`core/ingest.py`): parse txt/md/PDF → chunk with overlap → embed → store; OpenFGA tuples written
    revoke-first / content / grant-last; ACL-only changes skip re-embedding; deletes hide → untuple → purge.
  - Retrieval (`core/retrieval.py`): pre-filter via ListObjects + gate-2 BatchCheck; post-filter with iterative
    deepening as the fallback when ListObjects is truncated; candidate-then-load so text is read only after checks.
  - `POST /query`, `GET /documents/{id}` (404 for forbidden = missing), admin revoke / remove-member / sync,
    dev-only `POST /dev/token`, `/healthz`, `/readyz`; `no-store`, body limit, fail-closed 503 on authz/DB errors.
  - Revocation (API + `nkrag revoke`): effective on the next query; `acl_overrides` stop sync re-granting it.
  - Heuristic prompt-injection scorer (baseline for the week-5 classifier); output sanitiser; StubLLM default;
    `ClaudeLLM` written (citations API, server-side refusal fallbacks) but **never called** (no key, not asked).
  - arq worker + dispatcher (`INGEST_MODE=queue`), CLI: `migrate init-authz seed sync token revoke serve worker`.
- **Phase 3.5 (audit):** 35-agent audit, 149 findings (8 critical, 22 high), 131 fixed or corrected; report and
  per-finding dispositions in `docs/AUDIT.md`. Main change: ingestion redesigned so *all* revocations run first and need
  no content (ARCHITECTURE §5), with sync/document locks, leased job rows, override-first revocation, offboarding via
  `system:global#active`, `APP_ENV` defaulting to `prod`, a rewritten output sanitiser, an outer ASGI guard, migration
  `0002` (embedding model per document) and `nkrag overrides list|clear`. THREAT_MODEL now names only tests that exist.

## Verified locally
- `ruff check`, `ruff format --check`, `mypy` (strict on `core`, includes `tests`), `uv lock --check`: clean.
- `pytest`: 193 unit / invariant / API tests on in-memory fakes. `InMemoryAuthz` is checked against the model's own
  test file and now rejects tuples the model rejects and errors past OpenFGA's resolution depth.
- `fga model test`: 7 tests, 27 checks, 4 list-objects.
- `pytest -m integration`: 11 tests against **real** Postgres 16.2 + pgvector 0.6.2 and **real** OpenFGA v1.23.1, in
  a dedicated `nkrag_test` database (created and migrated on demand): no leaks under both strategies, ListObjects equals
  the oracle, revocation + next query < 1 s, API end to end, fail-closed when OpenFGA is unreachable, advisory sync lock
  across connections, job leases, embedding-model filter, offboarding and group removal.
- Migration `0002` applied to the existing `nkrag` database (backfilled) and round-tripped down/up on `nkrag_test`.
- Operator path: `nkrag seed` → `nkrag serve` → curl as farah / hana / iris, an undeclared user (403), no token (401).
- **Not verified:** `docker compose` and the `make up` fix (no Docker on the dev machine), the CI workflow (not pushed),
  Redis/arq queue mode end to end (dispatcher and job lifecycle are unit-tested with fakes), fastembed model download
  (tests use the deterministic `HashEmbedder`), the HNSW branch (pgvector 0.6.2 has no iterative scans, so the code
  always scans exactly there; the "exact vs HNSW agree" test is only meaningful on pgvector ≥ 0.8).

## Next
- Phase 4: Brackenfold eval corpus (~50 docs), personas, red-team set, `nkrag eval` → `eval/results/latest.md`
  (leak rate, recall@k under filtering, revocation latency), using the real bge-small embedder.
- Phase 5: README + final STATUS.

## Known issues
- Principal sync reads **all** OpenFGA tuples and filters by type, because OpenFGA's Read API rejects a type-only
  object without a user. O(total tuples) per sync: fine for the skeleton, needs a local mirror of principal tuples
  (or `ReadChanges`) at scale.
- `uvicorn` on Windows defaults to a Proactor loop that psycopg async cannot use; `nkrag serve` runs the server on a
  selector loop. Run the API via `nkrag serve`, not bare `uvicorn`, on Windows.
- Docker is not installed on the dev machine; `make` is not installed on Windows (use `uv run nkrag ...`).
- Audit items still open (see `docs/AUDIT.md`, "Other"): HNSW latency side channel (documented residual),
  ListObjects deadline returns partial lists (recall only), embedding model not pinned by revision, heuristic
  injection scorer is weak (week 5), inline `/admin/sync` slows under query load (use queue mode).
- After pulling these changes: run `nkrag migrate` (0002) and `nkrag seed` (uploads the model with the new `active`
  relation). Folder object ids changed format; the next sync migrates them (revoke old, grant new).

## Local verification without Docker (dev machine stand-in)
Not part of the repo. In the session scratchpad:
- Postgres 16.2 + pgvector 0.6.2 via the `pgserver` pip package (no iterative HNSW scans in this version).
- OpenFGA v1.23.1 (`openfga run --datastore-engine memory --listObjects-max-results 5000`) and `fga` CLI v0.9.0,
  Windows binaries from the official GitHub releases (checksums verified).
- No Redis: `INGEST_MODE=inline`.
- Integration run: `DATABASE_URL=postgresql://postgres@127.0.0.1:51337/nkrag OPENFGA_API_URL=http://127.0.0.1:8080 uv run pytest -m integration`
  (uses `nkrag_test` next to it; never touches `nkrag`).

## How to resume in a fresh session
1. `git log --oneline` to see the last finished phase; read this file and `docs/ROADMAP.md`.
2. `uv sync`, then `uv run pytest`.
3. With Docker: `make up && make migrate && make seed`. Without Docker: see the stand-in above.
4. If `reference/` is missing:
   `git clone --depth 1 https://github.com/RuchitPahadia/Drive_Orchestrator reference/drive-orchestrator`
5. Continue from "Next".
