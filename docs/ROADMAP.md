# Roadmap (6 weeks)

| | |
|---|---|
| Last updated | 2026-12-22 |
| Current position | Weeks 1–2 done. Week 3 is blocked on connector research. Weeks 4 and 5 were delivered in a changed, local-only form ([plan](plans/free-local-stack.md)). Week 6 is not started |

Each week is meant to end with a tagged commit, a green CI run and an updated `docs/STATUS.md`. CI first ran
on GitHub on 2026-12-23, after the work of weeks 1, 2, 4 and 5, so no week was closed with a green run at the time. "Exit criteria" are checked by tests or eval numbers, not by inspection.

## Week 1: Foundation and walking skeleton (ingest side)
**Milestone:** documents from a local folder are parsed, chunked, embedded, stored, and their ACLs mirrored into OpenFGA.
- Docs: PRD, architecture, threat model, eval plan, ADRs (done in Phase 1).
- Repo scaffold: `uv` project, ruff/mypy/pytest, pre-commit, GitHub Actions CI.
- `infra/docker-compose.yml`: Postgres 17 + pgvector, Redis, OpenFGA (Postgres datastore) with health checks.
- Alembic migration: `documents`, `chunks` (HNSW), `ingestion_jobs`, `query_audit`, `acl_events`, `acl_overrides`.
- `authz/model.fga` + `model.fga.yaml` tests (CLI).
- `LocalFolderSource`, parsers (md/txt/pdf), chunker, `Embedder` (bge-small), ingest pipeline with revoke-first ordering, arq worker.

**Exit:** `make up && make migrate && make seed` indexes `sample_data/`; unit + integration tests green; `fga model test` green.

## Week 2: Query path, revocation, evaluation harness
**Milestone:** `make eval` reports leak rate 0 with real recall and revocation numbers.
- `POST /query` with pre-filter retrieval + gate-2 BatchCheck, stub LLM, server-side citations, audit row.
- Post-filter retriever (fallback + comparison arm).
- `POST /admin/acl/revoke` + `nkrag revoke` CLI, `acl_overrides`, `still_has_access`.
- Invariant test suite (THREAT_MODEL T1–T12).
- Brackenfold corpus generator (~52 docs, 7 personas), red-team cases, injection-planted docs, heuristic injection baseline.
- `make eval` → `eval/results/latest.md`; README with generated numbers; STATUS.md.

**Exit:** leak rate 0 over ≥ 900 probes; revocation next-query enforcement 100%; recall@5 ≥ 0.90; CI green.

## Week 3: Google Drive connector
**Status: blocked** on the connector permission-sync research ([FUTURE §4](FUTURE.md#4-open-research-connector-permission-sync)).

**Milestone:** a real (test) Google Drive folder is indexed with its sharing permissions, and permission changes propagate.
- Decide and record: per-user OAuth vs Workspace service account with domain-wide delegation (PRD Q1).
- Port from Drive_Orchestrator: OAuth connect/callback with `state` CSRF protection, AES-256-GCM token storage
  (with key id + AAD), proactive token refresh (REUSE §2.1–2.3).
- `GoogleDriveSource`: `files.list` + export Google Docs to text, `permissions.list` → tuples
  (user, group, domain/anyone → `user:*`, folder parents), Directory API for group membership.
- Incremental sync via the Changes API (`startPageToken`), 60 s poll; source-originated revocation path.
- Recorded HTTP fixtures (VCR-style) so CI does not need Google credentials.

**Exit:** NFR-3 (freshness p95 ≤ 3 min) and NFR-5 (source revocation p95 ≤ 2 min) measured on a test Drive; crypto tests ported.

## Week 4: LLM answer step (local model)
**Status: done for a local model**, instead of the planned Claude adapter work. No paid API was called.

**Milestone:** grounded answers from a local model with validated citations, measured for accuracy and latency.
- `openai_compat` provider for Ollama / llama-server (loopback only), JSON-schema output, server-validated handles,
  fail-closed 503 ([ADR-0013](adr/0013-local-first-free-llm-stack.md)). `ClaudeLLM` stays optional, off by default and
  never called.
- LLM-pass eval: key-fact answer support with control arms, refusal, citations, injection compliance, latency,
  determinism, and HHEM groundedness (indicative) in place of an LLM-as-judge. A guarded Gemini judge is deferred.
- Model: Qwen3-4B-Instruct-2507, 4-bit. One model was measured, so this is not a comparison.

**Exit:** the old targets (M8 ≥ 0.80 and NFR-2) are retired by [ADR-0015](adr/0015-rebaselined-eval-targets.md), which
reports the measured numbers and proposes floors that are not enforced. Accepted by delegation, owner review
outstanding. Measured: 0 / 261 leaks; key facts present in 28 / 30 answers with retrieval
([report](../eval/results/llm-qwen3-4b-instruct-2507.md)). Still outstanding: an owner-labelled answer set and a human
read of the unanswerable-question answers.

## Week 5: Prompt-injection classifier
**Status: done in a smaller form; the recall target was not met.**

**Milestone:** a small classifier flags injected chunks at ingest, with reported precision/recall.
- Shipped: TF-IDF + logistic regression with windowed scoring, optional (`INJECTION_MODEL_PATH`); the regex heuristic
  is the default. No transformer was fine-tuned (torch is not installed).
- Benchmarked and **not adopted**: ProtectAI `deberta-v3-base-prompt-injection-v2` (ONNX, opt-in,
  [results](../classifier/RESULTS-onnx.md)). The clearer finding is that it flagged fewer injections on their own:
  26 / 60 against 47 / 60 for the regex + TF-IDF stack (post-hoc). It also flagged 231 / 500 benign chunks, but that
  comes from one benign paragraph repeated by the chunk resampling and is not an estimate for other text.
- Not run: Prompt Guard 2, PIGuard and NotInject.

**Exit (targets: precision ≥ 0.95, recall ≥ 0.90):** precision 0.956, recall 0.833 on 78 held-out injections and 95
clean texts ([results](../classifier/RESULTS.md)). It beats the regex (F1 0.890 against 0.323). The ingest throughput
target (≥ 50 chunks/s) has no committed measurement. There is no model card file yet; data and limits are in `classifier/RESULTS.md`.

## Week 6: Minimal web UI and polish
**Milestone:** a demo-able product with production hygiene.
- **Done (2026-12-22):** minimal web UI: persona switcher (dev tokens), ask box, answer + citations, admin revoke button with a live "next query" demo. Built as a local demo page (`nkrag demo`, [spec](plans/demo-ui.md)) that asks all of a company's people at once in place of a switcher.
- **Done (2026-12-23):** several companies in the demo, one folder each, checked before they are loaded ([plan](plans/companies.md), [ADR-0016](adr/0016-one-database-and-store-per-company.md)).
- Redis-backed rate limiting (ported from Drive_Orchestrator), `/metrics` (Prometheus), request tracing.
- Scale test: 50k chunks / 2k docs; NFR-1 latency; ListObjects behaviour at 5k viewable docs; tune `ef_search`.
- Containerise API + worker; image digest pinning; dependency audit.
- Design note for the permission-aware index (ARCHITECTURE §6.4) for > 5k viewable docs.
- Final README pass, architecture diagram check, 3-minute demo recording.

**Exit:** all PRD success metrics reported in README; CI green; STATUS.md lists known issues honestly.

## Later / stretch
- Permission-aware materialised index fed by OpenFGA `ReadChanges`.
- Multi-turn chat with per-turn re-authorization (THREAT_MODEL T9).
- Hybrid retrieval (BM25 + vectors) and a reranker, evaluated under filtering.
- SharePoint / Confluence sources.
- Multi-tenant isolation in the product. The local demo uses one database and one OpenFGA store per company
  ([ADR-0016](adr/0016-one-database-and-store-per-company.md), which says when to move to a shared one).
