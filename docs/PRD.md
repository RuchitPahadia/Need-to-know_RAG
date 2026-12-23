# Product Requirements: Need-to-Know RAG

| | |
|---|---|
| Status | Draft v1 (Phase 1) |
| Last updated | 2026-12-22 |
| Related | [ARCHITECTURE](ARCHITECTURE.md) · [THREAT_MODEL](THREAT_MODEL.md) · [EVALUATION](EVALUATION.md) · [ROADMAP](ROADMAP.md) |

## 1. Problem

Companies want to ask questions of their own documents ("What is our parental-leave policy?",
"Which vendors did we renew last quarter?"). Retrieval-augmented generation (RAG) does this well,
but a naive RAG index is a **flattened copy of every document the indexer could read**. Once a
salary spreadsheet is embedded, any employee whose question lands near it in vector space can get
its contents back, as answer text, a citation or a snippet. Document-level permissions that the
source system (Google Drive, SharePoint, a file share) enforces are lost the moment content
becomes vectors.

Need-to-Know RAG is a question-answering service over company documents in which **every answer,
citation and retrieved chunk is derived only from documents the asking user is allowed to see,
at the moment they ask.**

### The invariant

> For every user *u* and every response *r* returned to *u*: every chunk, citation, snippet, title
> and generated sentence in *r* is derived only from documents *d* such that `viewer(u, d)` holds
> in the authorization system at the time the request is served.

Everything else in this document is secondary to that invariant. When a feature conflicts with it
(caching, latency, recall), the invariant wins and the conflict is recorded.

## 2. Target users and personas

The product's buyer is an IT/security owner at a 50–2,000-person company; the users are employees.
Personas are reused verbatim in the evaluation corpus (EVALUATION §3).

| Persona | Role | Can see | Must never see | What they need |
|---|---|---|---|---|
| **Iris**, intern (engineering) | 3-month intern | All-staff docs, engineering onboarding, intern program docs | Salary bands, performance reviews, financials, legal matters, full-time-only engineering docs | Fast answers to "how do I…" questions without pinging a mentor |
| **Eli**, software engineer | Full-time engineer | All-staff, all engineering docs, own performance review | Other people's reviews, HR investigations, unreleased financials, layoff plans | Runbooks and design docs, with citations they can open |
| **Farah**, finance manager | Manager, finance | All-staff, finance, manager-only docs, budget docs | HR case files, legal privileged memos, engineering security incidents | Numbers with provenance ("which doc says Q3 opex was X?") |
| **Hana**, HR lead | Head of HR | All-staff, all HR incl. salary bands and reviews, manager docs, layoff plan (named) | Privileged legal memos, unreleased financials | Policy answers; confidence that what HR restricts stays restricted |
| **Sam**, security/IT admin | Operates the system | Admin console; manages ACL revocations | (Not a content superuser: admins see only what their own ACLs grant) | Revoke access fast, audit who saw what, prove the system does not leak |

Secondary audience: **hiring managers reviewing this repo.** The eval report, threat model and tests
are the product they are evaluating.

## 3. Goals and non-goals

### Goals (v1, end of week 6)
- G1. **Zero permission leaks** across a red-team suite of ≥ 500 probes per eval run (hard CI gate).
- G2. Useful answers: gold-document recall@5 ≥ 0.90 under permission filtering on the synthetic corpus.
- G3. Revocation takes effect **on the very next query** after the revocation API returns.
- G4. Runs entirely locally with **no API keys** (stub LLM or an optional local model, local embeddings; Docker compose or
  the [Windows no-Docker stand-in](WINDOWS.md)).
- G5. Pluggable at the three seams that change most: document source, embedder, LLM.
- G6. Reproducible numbers: `make up && make seed && make eval` produces the README's permissions and retrieval table. The
  local-model and detector tables come from the reports linked beside them.

### Non-goals (v1)
- Editing documents, or write-back to the source.
- Enforcing permissions finer than a document (paragraph- or cell-level ACLs). A document is the unit of access.
- Being the identity provider. We verify tokens; a real deployment would use the company's OIDC IdP.
- Multi-tenant SaaS (several companies in one deployment). Single tenant; tenant isolation is a later ADR.
- Chat memory across turns. Each query is stateless (multi-turn history is itself a leak vector, THREAT_MODEL T9).
- Beating commercial search on relevance. Relevance only has to be good enough for the permission story to matter.

## 4. User stories

| ID | As a… | I want… | So that… | Acceptance |
|---|---|---|---|---|
| US-1 | employee | to ask a question in plain English and get an answer with citations | I don't have to search five systems | Response has `answer` + `citations[]`, each with doc title and chunk location; p95 latency within NFR-1 |
| US-2 | employee | citations that link to the source document | I can verify the answer | Every citation resolves to a document I can open |
| US-3 | intern | the system to say "I couldn't find anything you have access to" when relevant docs are all restricted | I'm not misled, and nothing restricted is hinted at | Empty `citations`, a neutral message, no count of hidden documents, latency indistinguishable from a normal miss (T6) |
| US-4 | security admin | to revoke one user's access to one document and have it take effect immediately | an over-share can be contained in seconds | `POST /admin/acl/revoke` returns 200; the next `/query` by that user cites nothing from that doc (automated test) |
| US-5 | security admin | to be told when a revoked user still has access through a group or folder | I don't get false confidence | The revoke response includes `still_has_access: true` and the path type (`group`, `folder`, `public`) |
| US-6 | security admin | an audit trail of which documents were returned to whom | I can answer "did anyone see the layoff plan?" | `query_audit` row per query: user, time, returned doc IDs; no question text by default |
| US-7 | document owner | new or edited documents to become searchable quickly | answers aren't stale | Freshness within NFR-3 |
| US-8 | platform engineer | to add a new document source without touching retrieval code | connectors are cheap | Implement `DocumentSource` (4 methods); no other module changes |
| US-9 | platform engineer | to run everything locally with no API keys | I can develop and demo offline | `make up && make seed && make eval` (or `uv run nkrag eval` on the Windows stand-in) passes with no API key set |
| US-10 | hiring manager | to see measured leak rate, recall and revocation latency | I can judge the engineering | README tables, each copied from the committed report linked beside it |

## 5. Functional requirements

| ID | Requirement | Priority |
|---|---|---|
| FR-1 | Ingest documents from a `DocumentSource`; v1 ships `LocalFolderSource` (folder + `acl.yaml`). `GoogleDriveSource` is designed and stubbed. | Must |
| FR-2 | Parse `.txt`, `.md` and `.pdf`; reject other types with a recorded reason. | Must |
| FR-3 | Chunk with overlap (~350 tokens target, ~50 tokens overlap, paragraph/sentence-aware). | Must |
| FR-4 | Embed chunks with a local model behind an `Embedder` interface (default `BAAI/bge-small-en-v1.5`, 384-d). | Must |
| FR-5 | Store chunks in Postgres/pgvector with an HNSW index; each chunk belongs to exactly one document. | Must |
| FR-6 | Mirror each document's ACL into OpenFGA as relationship tuples (users, groups, nested groups, folders, company-wide). | Must |
| FR-7 | `POST /query` with an authenticated caller, `question` and `k` (1–20): retrieve only permitted chunks, return answer + citations. | Must |
| FR-8 | Caller identity comes from a verified bearer token (`sub`), never from the request body (ADR-0010). | Must |
| FR-9 | `POST /admin/acl/revoke` and `nkrag revoke` CLI: remove a user's direct grant on a document (or a user from a group). Only admins may call it. | Must |
| FR-10 | Default-deny: a document with no tuples, an unknown principal or a failed authz call results in no access (fail closed). | Must |
| FR-11 | Re-ingestion is idempotent; deleted source documents are tombstoned and excluded from retrieval immediately. | Must |
| FR-12 | Per-query audit record (`query_audit`) without question text by default. | Should |
| FR-13 | LLM behind an `LLM` interface; default stub (returns retrieved chunks as the answer); `LLM_PROVIDER=openai_compat` uses a local model on loopback with no key; the Claude adapter is optional and remote, used only when `ANTHROPIC_API_KEY` is set and `LLM_PROVIDER=claude`. | Must (stub), Should (local), Could (Claude) |
| FR-14 | Prompt-injection screening of chunks: regex heuristic by default, with an optional TF-IDF + LogReg model. No transformer was fine-tuned. | Should |
| FR-15 | Evaluation harness: synthetic corpus, red-team cases, `make eval` writing `eval/results/latest.md`. Fails if leak rate > 0. | Must |
| FR-16 | Health and readiness endpoints (`/healthz`, `/readyz` checking DB, Redis, OpenFGA). | Must |

## 6. Non-functional requirements

Reference hardware for all targets: a 4-core / 16 GB laptop or a 4 vCPU / 8 GB VM, everything in Docker compose.
The committed numbers were not measured on it: they come from an 8 GB Windows laptop without Docker, and Docker compose has
not been run.

| ID | Category | Target | How measured |
|---|---|---|---|
| NFR-1 | **Query latency** (retrieval + stub LLM) | **p50 ≤ 150 ms, p95 ≤ 400 ms** at 50k chunks / 2k documents, user can view ≤ 2k docs | `eval/latency.py`, 500 sequential queries, server-side timing |
| NFR-2 | **Retired**, accepted by delegation, owner review outstanding (was a latency target for a Claude answer step that was never called) | None. [ADR-0015](adr/0015-rebaselined-eval-targets.md) reports the local model's latency and proposes a ceiling that is not enforced. There is no streaming, so time to first token is not measured by the eval | `nkrag eval --llm-pass` (M17) |
| NFR-3 | **Index freshness** | Local source: change → searchable p95 ≤ **30 s** after a sync trigger (10-page doc). Drive (week 3): p95 ≤ **3 min** after the change in Drive (60 s Changes-API poll + queue + embed) | Timestamp source change → first query that retrieves the new text |
| NFR-4 | **Revocation latency (direct)** | Enforced on the **next query**: 100% of post-revoke queries exclude the doc; wall-clock from revoke-200 to enforcement p99 ≤ **1 s** (expected ≈ 0, as there is no permission cache) | `eval/revocation.py`, 20 revocations |
| NFR-5 | Revocation latency (source-originated, Drive) | p95 ≤ **2 min** from the permission change in Drive to enforcement | Week 3 |
| NFR-6 | **Leak rate** | **0** leaking responses over ≥ 500 probes (95% upper bound ≤ 0.6% by the rule of three; tightened as the suite grows) | `make eval` (hard gate) |
| NFR-7 | Retrieval quality | Gold-doc recall@5 ≥ 0.90; filtered-ANN vs exact top-10 overlap ≥ 0.95 | `make eval` |
| NFR-8 | Ingestion throughput | ≥ 50 chunks/s end-to-end on CPU (parse + chunk + embed + write) | Worker metrics on the 50-doc corpus and a 2k-doc scale corpus |
| NFR-9 | Scale envelope (v1) | 1M chunks / 50k docs per deployment; ≤ 5k viewable docs per user for the pre-filter path (fallback beyond, see ARCHITECTURE §6.4) | Week 6 scale test |
| NFR-10 | **Cost** | Infra: single 4 vCPU / 8 GB VM (~$40–70/month at common cloud list prices). Stub LLM and local model: $0 per query (electricity only). The optional remote Claude provider is billed by its vendor and is off by default | No paid API is needed to run the service or the eval |
| NFR-11 | Availability | Authz or DB unavailable → **fail closed** (HTTP 503, no partial results) | Fault-injection integration test |
| NFR-12 | Security hygiene | No secrets in git; tokens at rest AES-256-GCM; no question/chunk text in logs | gitleaks pre-commit, log-capture test |
| NFR-13 | Code quality | `ruff` + `mypy --strict` clean on `core/`; tests in CI on every push | GitHub Actions |

## 7. Success metrics

| Metric | Target | Where reported |
|---|---|---|
| Leak rate (red-team + benign probes) | **0** (hard gate) | `eval/results/latest.md`, README |
| Recall@5 / @10 under filtering | ≥ 0.90 / ≥ 0.95 | same |
| Revocation: next-query enforcement | 100% | same |
| Revocation latency p95 | ≤ 1 s | same |
| Query latency p95 (stub) | ≤ 400 ms | same |
| Injection classifier precision / recall (week 5) | ≥ 0.95 / ≥ 0.90 on held-out set; regex baseline reported for comparison. Measured 0.956 / 0.833 on 78 injections and 95 clean texts, so the recall target was missed | `classifier/RESULTS.md` |
| Answer support (key-fact match, local model) | The earlier M8 target is retired (accepted by delegation, owner review outstanding). Report only; [ADR-0015](adr/0015-rebaselined-eval-targets.md) proposes floors that are not enforced | `eval/results/llm-*.md` |
| Test suite | green in CI (first green run 2026-12-23); core coverage ≥ 85% (not measured in CI) | GitHub Actions, `.github/workflows/ci.yml` |

## 8. Assumptions and open questions

- **A1.** The source system's ACLs are the source of truth. We mirror them; we never widen them.
- **A2.** Document-level granularity is acceptable to users (see non-goals).
- **Q1.** For Google Drive (week 3): per-user OAuth or a Workspace service account with domain-wide
  delegation? The second fits a company index far better, but needs a Workspace admin. **Decided 2026-12-20:
  per-user OAuth (ADR-0011).**
- **Q2.** Which answer model? Accepted by delegation, owner review outstanding: a local Qwen3-4B-Instruct-2507 (4-bit) through Ollama
  ([ADR-0013](adr/0013-local-first-free-llm-stack.md)), measured by the eval
  ([report](../eval/results/llm-qwen3-4b-instruct-2507.md), one model, so this is not a comparison). The stub stays
  the default. Whether to keep the optional Claude provider at all is the owner's decision.
- **Q3.** Should admins be able to query "as" another user to debug ACLs? Deferred: it's an impersonation feature
  that needs its own audit trail.
