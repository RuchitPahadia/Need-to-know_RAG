# Full-system audit (2026-12-20)

After the Phase 3 walking skeleton, a multi-agent audit reviewed the whole repository against the core invariant:
*a user can never receive an answer, a citation or a chunk derived from a document they don't have access to.*

## Method

- 17 dimensions (authorization model, ingest and sync, leak paths in retrieval, injection and LLM, API and auth,
  privacy side channels, sources and parsing, Postgres store, concurrency, worker lifecycle, identity lifecycle,
  configuration, infra/CI, docs vs code, test quality, and others), one finder agent each, run against the code,
  with real Postgres + pgvector and a real OpenFGA server available.
- Every finding then went to an independent verifier told to *refute* it, by reading the code or running a
  reproduction. 35 agents in total; 149 findings: 144 confirmed, 5 plausible, 0 refuted. Severities were adjusted
  by the verifiers.
- The test-quality dimension ran **mutation testing**: it removed individual security checks and reported every
  mutant the suite did not catch.

## Results

| Severity | Findings | Fixed or corrected | Other |
|---|---|---|---|
| critical | 8 | 8 | 0 |
| high | 22 | 21 | 1 |
| medium | 43 | 42 | 1 |
| low | 64 | 49 | 15 |
| info | 12 | 11 | 1 |
| **total** | **149** | **131** | **18** |

"Fixed" means changed in code with a regression test, unless the finding was about documentation. "Other" is
residual (accepted and documented in THREAT_MODEL §5), deferred to a later week, or open.

## What the critical and high findings had in common

Almost all of them came from one design decision: **ingestion handled a document as one unit of work** (compute,
then revoke, write content, grant), and a sync wrote principal grants before any document's revocations. The
consequences:

1. A parse or embed failure blocked that document's revocation: old viewers kept access indefinitely.
2. A user added to a group in the same edit that took a document away from that group could read it in between.
3. Job rows stayed `queued` forever after a cancellation, a dispatch failure or a lost Redis job, and every later
   sync skipped them. arq also silently dropped a re-dispatch because the arq job id was reused.
4. An admin revoke racing an ingest was undone, because the ingest had read the overrides before the revoke.
5. One typo in `acl.yaml` aborted the whole sync, so it blocked every other revocation ("fail-stale").

None of these was a leak through the query path; the query-time gates held throughout. They were windows in which
OpenFGA itself was more permissive than the source. Under the invariant, that is still a leak.

## The redesign (ARCHITECTURE §5)

- A sync reads one validated **snapshot** and runs in phases: *all revocations first, needing no content*
  (principal deletes, removals, per-document tuple deletes), then principal grants, then content and document grants.
- Bad manifest entries are **dropped with a warning** (a dropped grant only narrows); only a structurally broken
  manifest or a missing document root aborts, before anything changes.
- **Locks:** one sync per source; one writer per document. Content jobs read the source *after* taking the lock
  and re-check it after embedding.
- **Jobs:** lease-based rows, every exit path finishes the row, fresh arq ids, dispatch failure marks the row failed.
  Deletions never go through the queue.
- **Overrides:** revoke writes the override *before* deleting the tuple; every grant write re-checks the overrides
  afterwards. Whichever finishes last, the revocation wins.
- **Offboarding:** the source's user list becomes `active` tuples, and the API refuses inactive users (403). Before
  this, a removed user kept access to company-wide documents for as long as their token was valid.

## Other notable fixes

- `APP_ENV` defaulted to `dev`, which mounted the token-minting route: anyone could become anyone. It now defaults to
  `prod`.
- The output sanitiser was bypassable (protocol-relative and reference-style images, entities, full-width
  characters). It now removes every URL form and HTML-escapes the rest, with linear regexes, 13 bypass regression
  cases and a fuzz test.
- An outermost ASGI guard: the body limit now applies to chunked requests, `no-store` is set on every response,
  and no traceback reaches the server log.
- Folder ids were not injective (`a/b` and `a.b` merged two folders' ACLs).
- Symlinks and junctions inside `docs/` re-exposed restricted files under a public path.
- Vectors from different embedding models could be compared (migration 0002 adds `documents.embedding_model`).
- The query audit recorded only cited documents, not everything sent to the LLM.
- 28 of the 29 tests named in THREAT_MODEL.md did not exist. Every test it names now exists (76), and two mutation
  survivors (group-member removal in the source, ACL-only narrowing) are now caught.

## Verification

- Unit, invariant and API suites: 193 tests (was 101).
- Integration suite against real Postgres 16 + pgvector 0.6.2 and OpenFGA v1.23.1: 11 tests (was 7). It now runs
  in its own `nkrag_test` database, created and migrated on demand.
- `fga model test`: 7 tests, 27 checks, 4 list-objects assertions.
- Operator smoke test: `nkrag seed` → `nkrag serve` → curl as each persona; the folder-id change was migrated by the
  sync's revoke-then-grant phases, and a pre-existing admin override survived.

## All findings

Area is `dimension#index` in the audit's raw output.

| # | Sev | Area | Finding | Disposition |
|---|---|---|---|---|
| 1 | critical | authz-model#0 | An ACL narrowing is never applied when the document's new content fails to parse or embed | Fixed |
| 2 | critical | docs-vs-code#0 | Queue mode: an ACL or delete that returns to an earlier state within an hour is silently dropped and the job is stuck forever (source revocation ne... | Fixed |
| 3 | critical | ingest-sync#0 | Interrupted or lost jobs stay 'queued' forever, so later syncs silently skip the document and never apply a source revocation | Fixed |
| 4 | critical | leak-retrieval#0 | Sync applies principal (group/folder) grants before document ACL narrowing, so a user can read a document the source never allowed them to see; in... | Fixed |
| 5 | critical | postgres-store#0 | Re-queued job reuses its row id, so arq drops the enqueue and an ACL that flips back is never applied (queue mode, no failure needed) | Fixed |
| 6 | critical | postgres-store#1 | A 'queued' job row left by a failed enqueue or a crash blocks that ACL change or delete forever; the reconciler ADR-0003 describes does not exist | Fixed |
| 7 | critical | robustness-concurrency#0 | Interrupted ingest leaves its ingestion_jobs row 'queued' forever, so later syncs silently skip the change, including a source-side revocation | Fixed |
| 8 | critical | sources-parsing#0 | Content parse failure blocks ACL revocation: a restricted doc stays readable with its old grants, indefinitely | Fixed |
| 9 | high | api-auth#0 | APP_ENV defaults to "dev", so leaving it unset mounts the unauthenticated /dev/token route: anyone can mint a token for any user, admins included | Fixed |
| 10 | high | authz-model#1 | Principal (group/folder) grants are written before document revocations, so mid-sync states are more permissive than both the old and the new sourc... | Fixed |
| 11 | high | authz-model#2 | An admin revocation made while a document is being ingested is silently undone (the override is read before the slow embed step) | Fixed |
| 12 | high | docs-vs-code#1 | A job row left 'queued' (enqueue failure or crash) blocks that document from every later sync; the reconciler ADR-0003 promises does not exist | Fixed |
| 13 | high | docs-vs-code#2 | An admin revoke that lands while the same document is being re-ingested is undone; the next query still returns the document | Fixed |
| 14 | high | infra-ci#0 | When the ListObjects deadline is hit, OpenFGA returns a partial list with HTTP 200, which the app treats as complete instead of returning 503 (T12/... | Docs corrected: recall loss, not a leak; residual risk |
| 15 | high | ingest-sync#1 | Compute-before-write lets a parse or embed failure block the revocation, so old viewers keep access | Fixed |
| 16 | high | ingest-sync#2 | Principal-level grants are written before document-level revocations and deletes, creating access that no source version granted | Fixed |
| 17 | high | ingest-sync#3 | ACL fast path trusts the stored acl_sha256, so a crash between grants and set_acl_hash leaves extra grants in place permanently | Fixed |
| 18 | high | ingest-sync#4 | An admin revoke racing an in-flight ingest or principal sync is silently re-granted, while the revoke API reports still_has_access=false | Fixed |
| 19 | high | injection-llm#0 | sanitize() blocklist is bypassable: image/link and raw-HTML exfiltration channels survive in answer and snippets | Fixed |
| 20 | high | leak-retrieval#1 | A failed document ingest leaves the old, broader ACL in place indefinitely (revocations are blocked behind parse/embed) | Fixed |
| 21 | high | privacy-sidechannels#0 | Default prefilter path leaks the existence of forbidden documents through latency when the HNSW plan falls back to an exact scan | Residual: documented (THREAT_MODEL §5); Server-Timing removed |
| 22 | high | robustness-concurrency#1 | Admin revocation is silently undone by a sync that is running at the same time (re-grant race through stale overrides) | Fixed |
| 23 | high | robustness-concurrency#2 | Two overlapping syncs with different source snapshots: the older, more permissive one finishes last and re-grants what the newer one revoked | Fixed |
| 24 | high | robustness-concurrency#3 | Queue mode: a reset job keeps the same arq _job_id, and arq drops the re-enqueue while the old result is kept (keep_result=3600) | Fixed |
| 25 | high | sources-parsing#1 | Folder object ids are not injective: 'a/b' vs 'a.b' and 'HR' vs 'hr' merge into one OpenFGA folder and union their grants | Fixed |
| 26 | high | sources-parsing#2 | Any manifest validation error aborts the whole sync, including revocations (fail-stale): offboarding a user can leave all their access in place | Fixed |
| 27 | high | tests-quality#0 | A mutant that skips revoking group memberships during source sync survives the whole suite (no test removes a group member in acl.yaml and re-syncs) | Fixed |
| 28 | high | tests-quality#1 | A mutant that skips revoking a document viewer on an ACL-only change survives (no test narrows a document ACL without also changing its content) | Fixed |
| 29 | high | worker-lifecycle-direct#0 | Worker job timeout (arq default 300 s) cancels a slow ingest; CancelledError skips every `except Exception`, so the job row stays 'queued', is neve... | Fixed |
| 30 | high | worker-lifecycle-direct#1 | arq can finalise a job without the worker code ever running (24 h job-key expiry, or a shutdown that cancels the last try), so the row never reache... | Fixed |
| 31 | medium | api-auth#1 | The 16 KB body limit only checks Content-Length; a chunked request with no Content-Length bypasses it completely (50 MB accepted) | Fixed |
| 32 | medium | api-auth#2 | Unhandled exceptions are re-raised after the generic 500/503 handler, so uvicorn logs the full message and traceback (T7 'type only' does not hold) | Fixed |
| 33 | medium | authz-model#3 | Different folder paths map to the same OpenFGA folder object, which merges their ACLs | Fixed |
| 34 | medium | authz-model#4 | Sync never reconciles document tuples with OpenFGA: it compares only the DB acl hash, so drift (extra grants or a fresh store) persists | Fixed |
| 35 | medium | config-misconfiguration-sweep#0 | The env files are found relative to the working directory, so starting from another directory silently drops APP_ENV and every other .env/.env.loca... | Fixed |
| 36 | medium | config-misconfiguration-sweep#1 | chunk_target_tokens <= chunk_overlap_tokens is accepted at startup, then fails every content ingest, which blocks every 'edit and restrict' revocation | Fixed |
| 37 | medium | docs-vs-code#3 | An unknown principal aborts the whole sync, which keeps older and possibly broader grants for every document (fail-stale, not fail-closed) | Fixed |
| 38 | medium | docs-vs-code#4 | T7: uvicorn logs the full exception message and traceback, even though the API handler logs only the exception type | Fixed |
| 39 | medium | docs-vs-code#5 | `nkrag worker` cannot start on Windows: arq creates a Proactor loop, which psycopg async rejects | Fixed |
| 40 | medium | docs-vs-code#7 | Group removal reports still_has_access=false while the user keeps document access through other paths | Fixed |
| 41 | medium | identity-lifecycle-and-admin-audit#0 | `user:*` (company-wide) means any validly signed token with any syntactically valid sub, so undeclared or offboarded users keep company-wide docume... | Fixed |
| 42 | medium | identity-lifecycle-and-admin-audit#1 | T14 'every admin action goes to acl_events' does not hold: /admin/sync, CLI sync/seed, admin grants made by sync, cleared overrides, denied admin c... | Fixed |
| 43 | medium | identity-lifecycle-and-admin-audit#2 | Admin offboarding is fail-stale: the natural edit (remove sam from users:/admins:) aborts the sync with an opaque 500, the system:global admin tupl... | Fixed |
| 44 | medium | identity-lifecycle-and-admin-audit#3 | Document-level overrides are never auto-cleared when the source drops the grant without a content change (ARCHITECTURE §7 claim), so a later legiti... | Fixed |
| 45 | medium | infra-ci#1 | `nkrag seed` / `make seed` fails with an AuthzUnavailable traceback when .env.local holds stale OpenFGA ids (for example after `make reset`) | Fixed |
| 46 | medium | infra-ci#2 | Integration tests TRUNCATE whatever DATABASE_URL points at, and the default is the developer's working `nkrag` database | Fixed |
| 47 | medium | infra-ci#3 | `nkrag worker` cannot start on Windows: arq creates a Proactor loop, which psycopg async rejects | Fixed |
| 48 | medium | ingest-sync#5 | Folder objects collide: 'hr.archive' and 'hr/archive' (and case variants) map to the same OpenFGA folder, merging their grants | Fixed |
| 49 | medium | ingest-sync#6 | Concurrent upsert jobs for the same document are not serialized, so a job holding an older ACL can finish last and re-grant revoked access | Fixed |
| 50 | medium | ingest-sync#7 | An invalid acl.yaml aborts the whole sync, including deletes and every revocation | Fixed |
| 51 | medium | ingest-sync#8 | Deletes are not crash-safe: one failing delete aborts the rest, and a half-done delete is never retried, leaving text and tuples behind | Fixed |
| 52 | medium | injection-llm#4 | The T3 tests named in the threat model do not exist, and sanitize() is barely tested | Fixed |
| 53 | medium | leak-retrieval#2 | Removed or moved source files stay searchable for the whole sync (inline) or until the worker runs (queue mode), contrary to THREAT_MODEL T11 | Fixed |
| 54 | medium | leak-retrieval#3 | Folder object ids collide ('a.b' vs 'a/b', and case-folding), merging two folders' ACLs | Fixed |
| 55 | medium | leak-retrieval#4 | Output sanitiser misses reference-style markdown images, protocol-relative URLs and several HTML tags (zero-click exfiltration channel, T3) | Fixed |
| 56 | medium | postgres-store#2 | Text containing NUL bytes cannot be stored in Postgres (DataError), and every sync after that fails the same way; MemoryStore accepts it, so tests... | Fixed |
| 57 | medium | privacy-sidechannels#1 | POST /admin/sync returns paths (which can double as titles) of documents the admin cannot view | Fixed |
| 58 | medium | robustness-concurrency#4 | Sync blocks the event loop: acl.yaml is re-parsed for every document (quadratic), and parse/chunk/score run synchronously inside async code | Fixed |
| 59 | medium | robustness-concurrency#5 | Post-filter deepening loop never ends when postfilter_initial_multiplier <= 1 | Fixed |
| 60 | medium | robustness-concurrency#6 | A failed delete is never retried: tuples and chunks of deleted documents stay for good, and one delete failure aborts the rest of the sync | Fixed |
| 61 | medium | robustness-concurrency#7 | A ListObjects deadline hit returns a partial (even empty) list that is treated as complete, not failed closed as T16 states | Docs corrected (see infra-ci#0) |
| 62 | medium | robustness-concurrency#8 | The request body limit only checks the Content-Length header; a chunked request body is read in full | Fixed |
| 63 | medium | sources-parsing#3 | Symlinks, NTFS junctions and hard links inside docs/ re-index restricted content under a world-readable path; junction loops duplicate docs | Fixed |
| 64 | medium | sources-parsing#4 | No size, page or time limits on PDF parsing, and parsing runs synchronously on the event loop: a 13 KB PDF blocks ingest (and the API in inline mod... | Fixed |
| 65 | medium | tests-quality#2 | The status='deleted' filters (T11) are untested: removing every status check survives both suites, and that check is the only thing hiding a doc af... | Fixed |
| 66 | medium | tests-quality#3 | A delete whose untuple step fails is never retried: OpenFGA tuples and chunk text stay indefinitely, hidden only by the status flag | Fixed |
| 67 | medium | tests-quality#4 | Gate 1 (pre-filter) is never verified on its own: replacing the filtered search with an unfiltered one survives | Fixed |
| 68 | medium | tests-quality#5 | OpenFGAAuthz's fail-closed handling of per-item BatchCheck errors has no test; making errored items count as allowed survives the integration suite | Fixed |
| 69 | medium | tests-quality#6 | The ANN-vs-exact integration test is vacuous: k=5 is at least every user's allowed chunk count, and pgvector 0.6.2 falls back to exact | Partly fixed 2026-12-23: CI runs the HNSW query on pgvector 1.0, and the test now compares scores (it failed on ties). Open: 13 chunks are too few to show that the planner uses the index |
| 70 | medium | tests-quality#7 | The sample corpus is 8 single-chunk docs, which makes several invariant and retrieval tests weak or vacuous | Fixed |
| 71 | medium | tests-quality#8 | T10 auth tests are missing (wrong audience, wrong issuer, missing exp), and the 'wrong key' case is also a wrong-audience token | Fixed |
| 72 | medium | tests-quality#9 | T7 log and error leakage tests cover only the query and revoke paths; content in ingest logs, stored job errors or 500 bodies survives | Fixed |
| 73 | medium | tests-quality#11 | Revocation of an owner tuple is untested: a revoke that deletes only viewer tuples survives | Fixed |
| 74 | low | api-auth#3 | Cache-Control: no-store and nosniff missing on 413, 500 and DB-503 responses (T8 says 'every API response') | Fixed |
| 75 | low | api-auth#4 | /readyz and every DB-backed request hang ~30 s when Postgres is down (no deadline on pool checkout) | Fixed |
| 76 | low | api-auth#5 | Threat-model tests for T10/T14/T16 are missing or too weak to detect the failures they name | Fixed |
| 77 | low | api-auth#6 | Startup does not fail without a signing key (contrary to docs); /dev/token then returns 500 | Fixed |
| 78 | low | api-auth#7 | Server-Timing header exposes exact server-side latency, sharpening the T6 latency side channel | Fixed |
| 79 | low | api-auth#8 | Config knobs max_question_chars and max_k are not used; limits are hard-coded in schemas | Fixed |
| 80 | low | authz-model#5 | A revocation applied in OpenFGA is not audited (and returns 503) if the follow-up check fails | Fixed |
| 81 | low | authz-model#6 | InMemoryAuthz diverges from real OpenFGA (no resolution depth limit, accepts tuples the model forbids), and the conformance test cannot catch either | Fixed |
| 82 | low | authz-model#7 | A ListObjects deadline yields partial results that are not detected as truncated; THREAT_MODEL T16 says it fails closed | Docs corrected (see infra-ci#0) |
| 83 | low | concurrent-query-isolation#0 | `nkrag serve` on Windows dies for good when about 512 sockets are open at once (select() limit): a trivial DoS that leaves a hung process still lis... | Residual: Windows dev only, documented |
| 84 | low | concurrent-query-isolation#1 | Under concurrent query load an inline /admin/sync takes about 30 times longer (2 s to 60 s), stretching the known over-permissive and stale mid-syn... | Open: use INGEST_MODE=queue under load |
| 85 | low | concurrent-query-isolation#2 | The HNSW vs exact plan is decided by each pooled connection's cached plan (psycopg auto-prepare), and the ANN query has no tie-breaker, so identica... | Fixed |
| 86 | low | config-misconfiguration-sweep#2 | openfga_timeout_s below 1 ms (including 0) becomes a 5-minute-per-attempt timeout; negative or over-600 s values are accepted and make every authz... | Fixed |
| 87 | low | config-misconfiguration-sweep#3 | With LOG_LEVEL=DEBUG the root logger is set to DEBUG; with LLM_PROVIDER=claude the anthropic SDK's 'Request options' debug log would write the ques... | Fixed |
| 88 | low | config-misconfiguration-sweep#4 | A startup ValidationError prints the last ~22 characters of a secret (signing key or Anthropic key) in plain text | Fixed |
| 89 | low | config-misconfiguration-sweep#5 | An optional LLM failing to build (LLM_PROVIDER=claude without the anthropic extra) blocks the revocation CLI, CLI sync and the worker, none of whic... | Fixed |
| 90 | low | config-misconfiguration-sweep#6 | postfilter_max_candidates is not a hard cap: the first post-filter round fetches and BatchChecks k*multiplier candidates whatever the cap | Fixed |
| 91 | low | docs-vs-code#6 | STATUS 'exact scan and HNSW agree' is vacuous: the HNSW index is never used on the 8-chunk sample corpus | Open: STATUS reworded; see tests-quality#6 |
| 92 | low | docs-vs-code#8 | T16 request-body limit is bypassed by chunked transfer encoding | Fixed |
| 93 | low | docs-vs-code#9 | Ingestion and sync flow differs from ARCHITECTURE §5 / ADR-0003 / FR-16 (inline sync in the API request, no sync jobs, no cron, readyz skips Redis) | Fixed |
| 94 | low | docs-vs-code#10 | Admin-facing sync output and logs expose source paths of documents the admin cannot view | Fixed |
| 95 | low | docs-vs-code#11 | Dead or misleading configuration: MAX_K and MAX_QUESTION_CHARS do nothing; .env.example's empty AUTH_DEV_SIGNING_KEY breaks APP_ENV=prod | Fixed |
| 96 | low | docs-vs-code#12 | Commands and features named in docs that do not exist (make eval / nkrag eval, clearing overrides, admin-only CLI revoke) | Partly fixed (`nkrag overrides list|clear`); `make eval` in Phase 4 |
| 97 | low | docs-vs-code#13 | Stale interface and format descriptions in ARCHITECTURE §5/§6.6/§8/§9, PRD US-5 and THREAT_MODEL T12 | Fixed |
| 98 | low | docs-vs-code#14 | THREAT_MODEL names many tests that do not exist; several listed mitigations have no test | Fixed |
| 99 | low | identity-lifecycle-and-admin-audit#4 | Admin revoke/remove-member writes permanent overrides for users with no grant, not-yet-existing users or non-members, which pre-emptively and silen... | Open: overrides for non-grants are harmless (narrowing) but accumulate |
| 100 | low | infra-ci#4 | Copying .env.example verbatim breaks every command: `AUTH_DEV_SIGNING_KEY=` is read as a set empty key | Fixed |
| 101 | low | infra-ci#5 | `make eval` (documented entry point in EVALUATION/PRD/ROADMAP) calls a CLI command that does not exist | Phase 4 (eval harness adds `nkrag eval`) |
| 102 | low | infra-ci#6 | THREAT_MODEL T17 says the embedding model is pinned by revision, but no revision is pinned | Open: docs corrected (no revision pin in fastembed); residual risk |
| 103 | low | infra-ci#7 | ListObjects truncation detection relies on a hand-kept match between the app setting and the server limit (server default 1000) | Residual: documented; mismatch only costs recall |
| 104 | low | infra-ci#8 | CLI only works from the repo root, and `nkrag migrate` fails elsewhere; Python 3.11 is declared supported but the Windows CLI path needs 3.12 | Fixed |
| 105 | low | ingest-sync#9 | A delete job racing a re-add upsert for the same path leaves an 'active' document with no chunks and no tuples, which the fast path then treats as... | Fixed |
| 106 | low | injection-llm#1 | Heuristic injection scorer misses most realistic injections and every markup-based exfil payload, and flags common benign text | Deferred: classifier work (ROADMAP week 5) |
| 107 | low | injection-llm#2 | sanitize() regexes backtrack quadratically on long bracket runs, synchronously on the event loop | Fixed |
| 108 | low | injection-llm#3 | ClaudeLLM: max_tokens=4096 with thinking always on and no handling of stop_reason 'max_tokens' can return an empty or truncated answer as a success | Fixed |
| 109 | low | leak-retrieval#5 | query_audit records only cited documents: with ClaudeLLM, content used without a citation (or sent then refused) is not audited | Fixed |
| 110 | low | leak-retrieval#6 | Prefilter HNSW branch: search work depends on forbidden content near the question (exact-scan fallback), contradicting the 'no latency side channel... | Residual: same HNSW timing channel, documented |
| 111 | low | leak-retrieval#7 | postfilter_initial_multiplier <= 1 makes the post-filter loop forever (unvalidated setting) | Fixed |
| 112 | low | leak-retrieval#8 | THREAT_MODEL T12/T16 claim a ListObjects deadline 'fails closed'; OpenFGA returns partial results instead (recall loss, not a leak) | Docs corrected (see infra-ci#0) |
| 113 | low | openfga-prod-datastore-caches#0 | Nothing tests that HIGHER_CONSISTENCY is sent, and under the compose/CI OpenFGA config no test could notice if it were dropped | Fixed (unit test); a cache-visible integration test needs Docker |
| 114 | low | postgres-store#3 | query_audit.returned_doc_ids records only cited documents, not every document whose text was returned or sent to the LLM | Fixed |
| 115 | low | postgres-store#4 | `nkrag worker` cannot open the Postgres pool on Windows (arq creates a Proactor loop); STATUS only documents this for uvicorn | Fixed |
| 116 | low | postgres-store#5 | Postfilter's last round always falls back to a full-corpus exact scan on pgvector < 0.8 (ef_search cap 1000 < N_max 2000), and there is no statemen... | Open: pgvector < 0.8 limitation (compose image is 0.8) |
| 117 | low | postgres-store#6 | On pgvector >= 0.8 (the compose image), filtered ANN can silently return fewer than n rows, despite the docstring and ARCHITECTURE claims | Fixed |
| 118 | low | postgres-store#7 | chunks.embedding_model is written but never read; changing EMBEDDER/EMBEDDING_MODEL on an existing database mixes vector spaces without any error | Fixed |
| 119 | low | privacy-sidechannels#2 | Server-Timing header gives clients exact server-side latency, sharpening every T6 timing channel | Fixed |
| 120 | low | privacy-sidechannels#3 | Post-filter strategy also leaks via result count (fewer than k citations), not only latency | Residual: post-filter only (> 5k docs), documented |
| 121 | low | privacy-sidechannels#4 | Unhandled exceptions are logged with full message and traceback by uvicorn, bypassing the 'type only' and redaction policy | Fixed |
| 122 | low | privacy-sidechannels#5 | CLI never configures logging: no redaction, and dev-format log lines corrupt the JSON output of `nkrag sync` / `nkrag revoke`; redaction matches ex... | Fixed |
| 123 | low | robustness-concurrency#9 | Fail-closed latency is about 4x openfga_timeout_s, because the SDK retries timeouts and network errors (ListObjects is re-issued to an overloaded s... | Fixed |
| 124 | low | robustness-concurrency#10 | Revocation is not atomic: tuple delete, override insert and audit event are separate steps, so a failure after the delete leaves the system half-re... | Fixed |
| 125 | low | robustness-concurrency#11 | A NUL byte in a text document fails ingestion forever on Postgres (the in-memory store accepts it, so tests cannot see it) | Fixed |
| 126 | low | robustness-concurrency#12 | A question containing a lone surrogate (JSON \ud800) passes validation and makes the real embedder raise, so the request returns 500 | Fixed |
| 127 | low | robustness-concurrency#13 | Resource cleanup gaps: the arq Redis pool is never closed, and the Postgres pool leaks if a later startup step fails | Partly fixed: dispatcher closed; pool still leaks if the OpenFGA client constructor fails |
| 128 | low | sources-parsing#5 | Chunks are unbounded for text without ASCII whitespace or sentence punctuation (CJK, long URLs, punctuation runs) | Fixed |
| 129 | low | sources-parsing#6 | acl.yaml is not strictly validated: duplicate keys silently last-wins, typos and unknown keys are ignored, malformed specs crash with AttributeErro... | Fixed |
| 130 | low | sources-parsing#7 | valid_id accepts a trailing newline ('$' instead of '\Z'/fullmatch) | Fixed |
| 131 | low | sources-parsing#8 | NUL bytes in text make the document fail only on Postgres (fake store accepts them); UTF-8 BOM is kept in the text and defeats title detection | Fixed |
| 132 | low | sources-parsing#9 | A missing or unreadable docs/ directory silently purges the whole index | Fixed |
| 133 | low | tests-quality#10 | 28 of the 29 tests named in THREAT_MODEL.md do not exist under those names, and several mitigations have no equivalent test | Fixed |
| 134 | low | tests-quality#12 | Output sanitiser checks are partly vacuous: the snippet exfil assertion can never fail and HTML stripping is untested | Fixed |
| 135 | low | tests-quality#13 | The T6 constant 'no access' test only exercises the empty-ListObjects early return; its first assertions are trivially true | Open |
| 136 | low | tests-quality#14 | The in-memory fakes can drift from real behaviour unnoticed: the conformance test bypasses InMemoryAuthz.list_viewable_documents, and the fake acce... | Partly fixed: fake validates tuples and depth; conformance still uses check() |
| 137 | low | worker-lifecycle-direct#2 | arq's timeout cannot pre-empt the synchronous parse on the worker loop; a long parse stalls the whole worker, and if it outlasts in_progress_timeou... | Fixed |
| 138 | info | api-auth#9 | 422 validation bodies echo the full rejected input, and JSON-decode 422s are returned before authentication | Fixed |
| 139 | info | api-auth#10 | Token verification enforces no maximum lifetime; tokens with exp decades out are accepted | Fixed |
| 140 | info | api-auth#11 | Queue-mode ArqDispatcher is opened in the lifespan but never closed | Fixed |
| 141 | info | authz-model#8 | Threat-model test names for the authz and revocation mitigations do not exist | Fixed |
| 142 | info | config-misconfiguration-sweep#7 | arq logs every job's arguments (source paths) at INFO through stdlib, outside structlog, and logs sync_source failures with a full traceback | Fixed |
| 143 | info | config-misconfiguration-sweep#8 | LOG_LEVEL is an unvalidated string: lowercase 'debug', or numeric '10', crashes API and worker startup | Fixed |
| 144 | info | docs-vs-code#15 | T16 says ListObjects hitting its deadline fails closed; OpenFGA returns partial results instead (silent recall loss) | Docs corrected (see infra-ci#0) |
| 145 | info | identity-lifecycle-and-admin-audit#5 | Nested-group removal: still_has_access is accurate, but an admin cannot cut a nested membership edge, so containment needs collateral removal from... | Open: documented; nested membership edges are cut in the source |
| 146 | info | infra-ci#9 | `docker compose up -d --wait` with the one-shot openfga-migrate service may make `make up` and the CI integration job fail (unverified) | Fixed, untested here (no Docker on this machine) |
| 147 | info | privacy-sidechannels#6 | Threat-model tests for T6/T7 named in THREAT_MODEL.md do not exist | Fixed |
| 148 | info | sources-parsing#10 | fetch() reloads and re-validates acl.yaml for every document (O(N) re-parse, and a TOCTOU between principal sync and document ACLs) | Fixed |
| 149 | info | sources-parsing#11 | GoogleDriveSource design maps inherited permissions only through `parents`, which over-grants under Drive limited-access folders; `domain`/`anyone`... | Fixed |
