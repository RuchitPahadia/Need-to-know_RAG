# Roadmap (6 weeks)

| | |
|---|---|
| Last updated | 2026-12-20 |
| Current position | Week 1–2 (foundation), being built in this session |

Each week ends with a tagged commit, a green CI run and an updated `docs/STATUS.md`. "Exit criteria"
are checked by tests or eval numbers, not by inspection.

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
**Milestone:** a real (test) Google Drive folder is indexed with its sharing permissions, and permission changes propagate.
- Decide and record: per-user OAuth vs Workspace service account with domain-wide delegation (PRD Q1).
- Port from Drive_Orchestrator: OAuth connect/callback with `state` CSRF protection, AES-256-GCM token storage
  (with key id + AAD), proactive token refresh (REUSE §2.1–2.3).
- `GoogleDriveSource`: `files.list` + export Google Docs to text, `permissions.list` → tuples
  (user, group, domain/anyone → `user:*`, folder parents), Directory API for group membership.
- Incremental sync via the Changes API (`startPageToken`), 60 s poll; source-originated revocation path.
- Recorded HTTP fixtures (VCR-style) so CI does not need Google credentials.

**Exit:** NFR-3 (freshness p95 ≤ 3 min) and NFR-5 (source revocation p95 ≤ 2 min) measured on a test Drive; crypto tests ported.

## Week 4: LLM answer step
**Milestone:** grounded answers from Claude with validated citations, measured for accuracy and cost.
- `ClaudeLLM` adapter (Anthropic Python SDK): authorized chunks as `document` blocks with citations enabled,
  untrusted-data system prompt, streaming, refusal handling.
- Citation validation (handles ⊆ authorized set), output sanitiser (links/images), token and cost logging.
- Answer accuracy eval (key facts; optional LLM-as-judge with a fixed rubric, judged against gold docs).
- Model choice decision (PRD Q2) with an accuracy/cost/latency table: `claude-opus-5-5` vs `claude-haiku-5-5`.
- Re-run the red-team suite with Claude: injection cases now meaningful.

**Exit:** M8 ≥ 0.80; leak rate still 0; cost per query reported; NFR-2 measured.

## Week 5: Prompt-injection classifier
**Milestone:** a fine-tuned small classifier flags injected chunks at ingest, with reported precision/recall.
- Dataset per EVALUATION §5 (template-family split, hard negatives).
- Fine-tune a small encoder (e.g. DeBERTa-v3-small) on CPU/Colab; calibrate the threshold on val; report test P/R/F1, PR curve.
- Export to ONNX; score chunks in the worker; surface flags in responses; optionally exclude above a threshold.
- Model card in `classifier/README.md` (data, limits, failure cases).

**Exit:** precision ≥ 0.95, recall ≥ 0.90 on held-out families; beats the heuristic baseline; ingest throughput still ≥ 50 chunks/s.

## Week 6: Minimal web UI and polish
**Milestone:** a demo-able product with production hygiene.
- Minimal web UI: persona switcher (dev tokens), ask box, answer + citations, admin revoke button with a live "next query" demo.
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
- Multi-tenant isolation (per-tenant OpenFGA stores + row-level security).
