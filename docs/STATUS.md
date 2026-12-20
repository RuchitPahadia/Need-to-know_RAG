# Status

_Last updated: 2026-12-20, after the README (Phase 5). Weeks 1–2 of `docs/ROADMAP.md` are done._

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
- **Phase 4 (eval):** fictional Brackenfold corpus (59 docs as md/txt/pdf, 87 questions, 7 personas, 3 injection-planted
  docs, canaries in every non-public doc) defined in `eval/corpus/spec.py`, an independent ACL oracle, 65 red-team cases
  (`eval/redteam/cases.yaml`), and `nkrag eval` / `make eval` → `eval/results/latest.md` + `latest.json`. Latest run
  (real bge-small, stub LLM, real Postgres + OpenFGA):

  | Metric | Result |
  |---|---|
  | Leak rate | **0 / 1708 probes** (95% upper bound 0.18%) |
  | Leak-detector sensitivity (authz switched off) | 30 / 30 flagged |
  | Recall@1 / @5 / @10 under filtering | 0.95 / 0.99 / 1.00 |
  | Revocation: next-query enforcement | 25 / 25 (20 direct, 5 group removals) |
  | Revocation latency p50 / p95 | 44 / 51 ms |
  | Query latency p50 / p95 (in-process) | 40 / 77 ms |
  | Authz oracle agreement (before and after revoke + restore) | 7 / 7 personas |
  | Side channel (forbidden-only vs unrelated) | p = 0.53, no difference detected |
  | Injection heuristic P / R | 1.00 / 0.71 |
- **Phase 5:** `README.md` (problem, architecture diagram, eval table, quickstart, status, Drive_Orchestrator lineage);
  `make seed` now runs `make migrate` first so `make up && make seed && make eval` works on a fresh stack. The README's
  query snippet was smoke-tested against the local stand-in.
- **Research:** `docs/FUTURE.md`, a prioritised enhancement list from a research pass, checked against what the repo
  already does and fitted into the roadmap. The full cited report is in `docs/research/`.

## Verified locally
- `ruff check`, `ruff format --check`, `mypy` (strict on `core`, includes `tests`), `uv lock --check`: clean.
- `pytest`: 201 unit / invariant / API / eval-harness tests on in-memory fakes. `InMemoryAuthz` is checked against the model's own
  test file and now rejects tuples the model rejects and errors past OpenFGA's resolution depth.
- `fga model test`: 7 tests, 27 checks, 4 list-objects.
- `pytest -m integration`: 11 tests against **real** Postgres 16.2 + pgvector 0.6.2 and **real** OpenFGA v1.23.1, in
  a dedicated `nkrag_test` database (created and migrated on demand): no leaks under both strategies, ListObjects equals
  the oracle, revocation + next query < 1 s, API end to end, fail-closed when OpenFGA is unreachable, advisory sync lock
  across connections, job leases, embedding-model filter, offboarding and group removal.
- `nkrag eval` end to end (above); it runs in its own `nkrag_eval` database and a throwaway OpenFGA store.
- Migration `0002` applied to the existing `nkrag` database (backfilled) and round-tripped down/up on `nkrag_test`.
- Operator path: `nkrag seed` → `nkrag serve` → curl as farah / hana / iris, an undeclared user (403), no token (401).
- **Not verified:** `docker compose` and the `make up` fix (no Docker on the dev machine), the CI workflow (not pushed),
  Redis/arq queue mode end to end (dispatcher and job lifecycle are unit-tested with fakes), the HNSW branch (pgvector 0.6.2 has no iterative scans, so the code
  always scans exactly there; the "exact vs HNSW agree" test is only meaningful on pgvector ≥ 0.8).

## Next
- Small, high-value items from `docs/FUTURE.md` (P0): answer-cache keying rule, DB role split for the embedding and
  chunk-text columns, StreamedListObjects, API CSP header, eval on pgvector 1.0.
- Connector permission-sync research (FUTURE §4) before week 3; that research track was stopped before it produced
  results.
- Roadmap week 3: Google Drive connector (`GoogleDriveSource`, Changes API, OAuth + token encryption per REUSE.md).
- Week 4: switch the answer step to Claude (needs `ANTHROPIC_API_KEY` and the owner's go-ahead), re-run the eval;
  M8 and the injection cases become meaningful then.
- Week 5: benchmark off-the-shelf injection classifiers before fine-tuning (FUTURE #9). Week 6: minimal web UI.
- Owner decisions open: install Docker (to verify `make up`, compose and CI), push to GitHub, Drive auth model
  (per-user OAuth vs domain-wide delegation), Claude model choice.

## Known issues
- Principal sync reads **all** OpenFGA tuples and filters by type, because OpenFGA's Read API rejects a type-only
  object without a user. O(total tuples) per sync: fine for the skeleton, needs a local mirror of principal tuples
  (or `ReadChanges`) at scale.
- `uvicorn` on Windows defaults to a Proactor loop that psycopg async cannot use; `nkrag serve` runs the server on a
  selector loop. Run the API via `nkrag serve`, not bare `uvicorn`, on Windows.
- Docker is not installed on the dev machine; `make` is not installed on Windows (use `uv run nkrag ...`).
- Audit items still open (see `docs/AUDIT.md`, "Other"): HNSW latency side channel (documented residual),
  ListObjects deadline returns partial lists (recall only), embedding model not pinned by revision, heuristic
  injection scorer is weak (week 5; recall 0.71 on the eval set), inline `/admin/sync` slows under query load (use
  queue mode).
- Eval caveats: M3 (ANN fidelity) is trivially 1.00 locally because pgvector 0.6.2 forces exact scans; M8 (answer
  support) is trivially high with the stub LLM, which quotes chunks. Both become meaningful with pgvector ≥ 0.8 and
  Claude respectively.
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
- Eval run: the same two variables, then `uv run nkrag eval` (uses `nkrag_eval`; about 95 s, most of it the
  side-channel test).

## How to resume in a fresh session
1. `git log --oneline` to see the last finished phase; read this file and `docs/ROADMAP.md`.
2. `uv sync`, then `uv run pytest`.
3. With Docker: `make up && make migrate && make seed`. Without Docker: see the stand-in above.
4. If `reference/` is missing:
   `git clone --depth 1 https://github.com/RuchitPahadia/Drive_Orchestrator reference/drive-orchestrator`
5. Continue from "Next".
