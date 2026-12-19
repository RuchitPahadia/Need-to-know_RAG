# Status

_Last updated: 2026-12-20, end of Phase 3 (walking skeleton)._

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

## Verified locally
- `ruff check`, `ruff format --check`, `mypy` (strict on `core`): clean.
- `pytest`: 101 unit / invariant / API tests on in-memory fakes. `InMemoryAuthz` is checked against the model's own
  test file, so the fake cannot drift from `model.fga` unnoticed.
- `pytest -m integration`: 7 tests against **real** Postgres 16.2 + pgvector 0.6.2 and **real** OpenFGA v1.23.1:
  no leaks for any user under both strategies, ListObjects equals the hand-written oracle, exact scan and HNSW
  agree, revocation + next query < 1 s, API end to end, fail-closed when OpenFGA is unreachable.
- Operator path: `nkrag seed` → `nkrag revoke` → `nkrag serve` → curl as farah / hana / iris (correct per user).
- **Not verified:** `docker compose` (no Docker on the dev machine), the CI workflow (not pushed), Redis/arq queue mode,
  fastembed model download (tests use the deterministic `HashEmbedder`).

## Next
- Full-system audit (multi-agent), fix what it confirms.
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

## Local verification without Docker (dev machine stand-in)
Not part of the repo. In the session scratchpad:
- Postgres 16.2 + pgvector 0.6.2 via the `pgserver` pip package (no iterative HNSW scans in this version).
- OpenFGA v1.23.1 (`openfga run --datastore-engine memory --listObjects-max-results 5000`) and `fga` CLI v0.9.0,
  Windows binaries from the official GitHub releases (checksums verified).
- No Redis: `INGEST_MODE=inline`.
- Integration run: `DATABASE_URL=postgresql://postgres@127.0.0.1:51337/nkrag OPENFGA_API_URL=http://127.0.0.1:8080 uv run pytest -m integration`.

## How to resume in a fresh session
1. `git log --oneline` to see the last finished phase; read this file and `docs/ROADMAP.md`.
2. `uv sync`, then `uv run pytest`.
3. With Docker: `make up && make migrate && make seed`. Without Docker: see the stand-in above.
4. If `reference/` is missing:
   `git clone --depth 1 https://github.com/RuchitPahadia/Drive_Orchestrator reference/drive-orchestrator`
5. Continue from "Next".
