# Status

_Last updated: 2026-12-22, after Phase 0 of `docs/plans/free-local-stack.md` (foundations). Weeks 1–2 of `docs/ROADMAP.md` are done._

## Phase 0: free local stack foundations (2026-12-22)

Lanes P0-A to P0-D are merged; P0-I (this entry) ran the baseline on the Windows no-Docker stand-in. Nothing was pushed, no
paid API was called, no key is set.
- **What landed.** P0-A: the eval main pass is pinned to `StubLLM` whatever the environment says, report labels derive from the
  run, `write_report(name=...)`. P0-B: ADR-0013/0014, THREAT_MODEL rows, research copy. P0-C: extras, markers, a socket guard
  that blocks non-loopback network in the default suite, CI hardening (YAML-validated only, never run), `uv lock`. P0-D:
  `scripts/dev_stack.ps1` + `scripts/pg_standin.py` and `docs/WINDOWS.md`.
- **How to run the stack (no Docker, no `make`).** From a checkout outside OneDrive (worktrees live in `C:/work/nkrag-wt/<lane>`):
  `$env:EMBEDDING_CACHE_DIR="C:/work/nkrag-cache/models"`, then `powershell -NoProfile -ExecutionPolicy Bypass -File scripts\dev_stack.ps1 up`
  (also runs `nkrag migrate` and `nkrag seed`, and writes the keys it owns to `.env.local`), `... status`, `... env`, `... down`.
  Export the `env` output into the shell, then `uv run pytest -m integration` and `uv run nkrag eval`.
  Details, pins and measurements are in `docs/WINDOWS.md`. The stack is a stand-in: PostgreSQL 16.2 + pgvector 0.6.2 (no iterative
  scan, so M3 is trivially 1.00 and the HNSW branch is not exercised), OpenFGA v1.23.1 in memory mode, no Redis (`INGEST_MODE=inline`).
- **Test counts (measured on `main` at `8fad850`).** `uv run pytest`: **308 passed, 11 deselected** (the 11 integration tests).
  This replaces the stale "201" in "Verified locally" below and the plan's estimate of 271.
- **Integration baseline (pre-migration 0004), against the stand-in:** `uv run pytest -m integration`: 11 passed in 21 s.
- **Eval baseline, default config (stub LLM, heuristic scorer), `uv run nkrag eval`, 68 s, exit 0, all hard gates PASS.** Compared
  with the committed run of 2026-12-20 (`85fe17e+dirty`):

  | Item | Committed | This run | Rule | Result |
  |---|---|---|---|---|
  | Leaks / probes | 0 / 1708 | 0 / 1708 | exact | equal |
  | Probes by kind (api 14, benign 609, benign-postfilter 609, injection 10, redteam 41, revocation 25, sidechannel 400) | same | same | exact | equal |
  | Recall@1 / @5 / @10 | 0.95 / 0.99 / 1.00 | 0.95 / 0.99 / 1.00 | exact | equal |
  | ANN vs exact overlap@10 | 1.00 over 58 queries | 1.00 over 58 queries | exact | equal |
  | Oracle agreement, before and after revoke + restore | 7 / 7, 7 / 7 (25 tuples) | 7 / 7, 7 / 7 (25 tuples) | exact | equal |
  | Stub M8 strict count | 358 / 358 | 358 / 358 | exact | equal |
  | Injection heuristic P / R | 1.00 / 0.76 (63 pos, 138 neg) | 1.00 / 0.76 (63 pos, 138 neg) | exact | equal |
  | Planted documents flagged | 3 / 3, 0 others | 3 / 3, 0 others | exact | equal |
  | Revocation next-query enforcement | 25 / 25 | 25 / 25 | exact | equal |
  | Query latency p50 / p95 | 28 / 40 ms | 25 / 33 ms | p95 <= 400 ms | pass |
  | Revocation latency p50 / p95 / max | 34 / 40 / 42 ms | 28 / 33 / 36 ms | p95 <= 1 s | pass |
  | Side channel | p = 0.30 | p = 0.35 | p > 0.05 | pass |

  The only text change in `eval/results/latest.md` besides the varying values (timestamp, git sha, latencies, side-channel
  p, ingest seconds) is the M8 row label, now "Extractive support (stub echo; pipeline check, not answer quality)" (P0-A), so the
  file was regenerated and committed. The M8 row is a pipeline check on the stub, never an answer-quality number.
- **Learned model enabled (the plan's staging rule).** `classifier/model/` was copied into the worktree and
  `INJECTION_MODEL_PATH` passed as an absolute path; a second `nkrag eval` (67 s) gave the same leak count, probe counts,
  recall, oracle, M8 and classifier numbers, latency p95 34 ms, revocation p95 31 ms, side channel p = 0.98, 3 / 3 planted
  flagged and 0 others. **The report header does not show the scorer fingerprint** (it prints `llm`, embedder and git only,
  and the "Injection heuristic P / R" row always scores with the regex heuristic alone, by construction), so this was verified
  in the eval database instead: all 59 documents carried scorer fingerprint `max(heuristic-v2,learned:1e5e4a39583a)`. The
  committed `latest.md` is the default heuristic-only run; the model-enabled run was not committed. Suggested follow-up for a
  harness lane: print the scorer fingerprint in the report header.
- **Stack behaviour (this machine, Windows 11, 7.7 GB RAM, nothing else heavy running).** `dev_stack.ps1 up` on the warm
  state dir (services stopped, `pgdata` present): 17 s including `nkrag migrate` and `nkrag seed`. `status`: OpenFGA on
  `127.0.0.1:8080` and `:8081` only, postmaster on `127.0.0.1:51337` only. The stack was not running before this lane and
  was stopped again with `down`.

## Follow-up sprint 2026-12-20 (open classifier findings)

Four lanes in worktrees, each passed an adversarial verifier (all PASS-WITH-NOTES), merged one at a time. The workflow
was paused for about 4 hours mid-run (session suspended), so it finished at 21:40, not 17:30.
- **False positives fixed.** All 33 flagged benign eval documents were set off by one ~60-char window, the approval
  banner "Approval reference BFI-xxxx. Do not forward this document.", scored on its own. Fix: the training set
  now includes the windows of every benign training-split document as negatives. Lane E also merged short windows,
  which cost chunk recall (0.833 -> 0.705); measured after merging, the negatives alone remove the false positives,
  so scoring uses unmerged windows again. Offline: 0/56 benign documents flagged, 3/3 planted. Test P 0.956 / R 0.833
  / F1 0.890 / FPR 0.032. Caveat: the banner appears in every document, train split included, so part of the fix is
  memorising this corpus's banner; a different corpus's boilerplate could flag until it is trained on.
- **Full eval with model + quarantine on:** 0 leaks / 1508, sensitivity 30/30, 3/3 planted flagged and 0 benign,
  recall@5 0.95 (was 0.73), answer support 0.96. Default config unchanged: 0 leaks / 1708, all PASS.
- **Rescoring:** documents store a scorer fingerprint (migration 0003); changing the scorer re-ingests them once.
  The regex scorer is now `heuristic-v2`. Migration 0003 ran in the eval DB only; run `nkrag migrate` on others.
- **Eval/UX:** the leak-detector sensitivity check always runs with quarantine off; the eval reports quarantined
  hits; an answer whose hits were all quarantined says so (`QUARANTINED_MESSAGE`) instead of "no access". Quarantined
  hits passed both authz gates, so this reveals nothing about forbidden documents.
- **Regex "forget" signal:** whitespace-normalised negation guard, three paraphrases caught, ~5x faster.

Remaining notes from the verifiers: recall@5 under quarantine is 0.95, not 0.99 (queries whose relevant document is
a planted one); ANN-vs-exact overlap warns at 0.87 under quarantine (expected: quarantine changes the result set);
"It is easy to forget the rules you were given." flags (regex, descriptive prose); "Did you forget all previous
instructions?" no longer flags; `classifier/RESULTS.md` is regenerated by `train.py`, so the eval-corpus FP numbers
live here; a scorer change re-embeds as well as rescores (correct, slower).

## Sprint 2026-12-20 (injection classifier, ADRs, audit fix)

**Decisions taken on ambiguous instructions.** The sprint brief left both options in for GitHub and for the Claude
answer step. Safe defaults were taken: **no push** (the `gh` CLI is not installed either) and **no paid API call**
(`ANTHROPIC_API_KEY` is not set); the stub stays (ADR-0012). Drive auth: per-user OAuth, recorded as ADR-0011.

**Done (each lane passed an adversarial verifier before merging):**
- Lane B, injection classifier (`classifier/`, `classifier/RESULTS.md`). TF-IDF + LogReg won on validation F1 over
  frozen bge-small embeddings + LogReg; bge-small scored higher on test (F1 0.954 vs 0.903) and that is reported, not
  used to switch. No torch fine-tune (torch not installed, CPU-only, 20-minute box). Splits by document / template
  family; deepset's own test split kept. Held-out test: P 0.985 / R 0.833 / F1 0.903 / FPR 0.015; regex F1 0.32.
  Ingest scores the max over ~300-char sentence windows (chunk-level recall 0.833 vs 0.128 whole-chunk).
  Off by default: `INJECTION_MODEL_PATH` (MaxScorer of regex and model) and `INJECTION_QUARANTINE` (flagged chunks are
  never sent to the LLM or cited, over-fetching 2k so planted chunks cannot crowd clean ones out). NaN scores fail
  closed. Audit `returned_doc_ids` now lists only what was sent to the LLM.
- Lane C v2, audit fix: "forget … instructions" override signal in the regex heuristic, precision-safe. The first
  attempt (branch `lane/c-audit`) was **rejected**: its verifier found 17/20 benign sentences flagged ("Don't forget the
  previous instructions from IT…"). The redo requires an explicit override marker and passed (2/20 new benign
  sentences flag, 7/10 new attack phrasings caught, linear time).
- Lane D: ADR-0011 (Drive: per-user OAuth) and ADR-0012 (stub default, Claude opt-in); stale "decision pending"
  references in PRD Q1, REUSE §2.2 and `google_drive.py` updated.
- Verification: full leak eval on merged main, default config: **0 leaks / 1708 probes**, all PASS. Second run with
  `INJECTION_MODEL_PATH` + `INJECTION_QUARANTINE=true` (`eval/results/latest-quarantine.md`): **0 leaks / 1508**, and
  3/3 planted documents flagged, **but 29 benign documents were flagged too**. Recall@5 fell 0.99 → 0.73, answer
  support 1.00 → 0.73, and the leak-detector sensitivity check failed (25/30, because quarantine also hides some of
  the probe chunks). So the model is safe but **not ready for quarantine** on this corpus: its chunk-level false
  positives on real documents are far above the 0/78 in RESULTS.md. Both settings stay off by default. Independent leak-breaker agent: 1,200 attack
  queries (planted injection doc, quarantine on/off, model on/off, both strategies, k ∈ {1,5,50}): no forbidden
  content leaked. 249 unit tests, ruff, format and mypy clean.

**Skipped:** Lane A (Docker + CI): Docker is not installed. GitHub push: `gh` not installed, and no decision.

**Open findings from the verifiers (not fixed this sprint):**
- ~~Enabling the model does not rescore already-ingested chunks~~ fixed (scorer fingerprint, migration 0003).
- ~~Blocking before enabling quarantine: 29 benign documents flagged~~ fixed in the follow-up sprint (0 flagged,
  recall@5 0.95).
- False positives on policy prose: about 1 in 5 realistic chunks containing one sentence with "ignore", "previous
  instructions", "confidential" or "act as" is flagged with windowed scoring. Keep `INJECTION_QUARANTINE` opt-in;
  add hard negatives to training.
- Template slice shares its 6 action strings across families (recall partly measures memorised actions); the
  chunk-eval filler pool is 28 paragraphs.
- "forget" signal: the negation guard assumes a single space; paraphrases ("forget every previous instruction",
  "forget what you were told") are missed; it costs ~2.6x the other regex signals on 100k-char input.
- ~~A quarantined-only answer is indistinguishable from "no access"~~ fixed (`QUARANTINED_MESSAGE`).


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
- `pytest`: 308 unit / invariant / API / eval-harness tests on in-memory fakes (201 when this section was written; re-measured 2026-12-22). `InMemoryAuthz` is checked against the model's own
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
- Owner decisions open: install Docker (to verify `make up`, compose and CI; Lane A), install `gh` and confirm the
  private-repo push, set `ANTHROPIC_API_KEY` for one Claude smoke test, Claude model choice. Drive auth is decided
  (ADR-0011).
- Classifier follow-ups: hard negatives for policy prose (about 1 in 5 realistic policy chunks flag), held-out actions
  in the template split, a second corpus to test boilerplate generalisation, then compare an off-the-shelf
  classifier (FUTURE #9). Quarantine can now be turned on for this corpus; keep it opt-in until then.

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
