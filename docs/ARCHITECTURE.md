# Architecture

| | |
|---|---|
| Status | Draft v1 (Phase 1) |
| Last updated | 2026-12-22 |
| Decisions | [docs/adr/](adr/) |

## 1. Design principles

1. **Authorization is decided at query time, by the authorization system, for this user.** The vector
   index is permission-agnostic: chunks carry a `document_id`, never a copy of the ACL. Changing who
   can see a document never requires re-embedding it.
2. **Default deny, fail closed.** A document with no relationship tuples is visible to nobody. If
   OpenFGA or Postgres errors, the query fails with 503; it never degrades to "unfiltered".
3. **Two independent gates.** Retrieval pre-filters by the user's allowed documents *and* every
   document that survives to the response is re-checked with a batch `Check` (§6.3). A bug in either
   gate alone does not leak.
4. **The LLM only ever sees authorized text.** Prompt injection can then mislead a user about
   documents they are already allowed to read, but cannot pull in documents they are not
   (THREAT_MODEL T3).
5. **Citations are built by the server, not by the model.** The model may only refer to chunk
   handles it was given; anything else is dropped.
6. **Seams where change is expected:** `DocumentSource`, `Embedder`, `LLM`, `AuthzClient`, `VectorStore`.

## 2. Components

```mermaid
flowchart LR
    subgraph Clients
        U[Employee client<br/>CLI / web UI wk6]
        A[Admin client]
    end

    subgraph API["api/ (FastAPI)"]
        AUTH[Token verification<br/>sub = user id]
        Q[POST /query]
        RV[POST /admin/acl/revoke]
        SY[POST /admin/sync]
    end

    subgraph Core["core/ (domain logic, no web or queue imports)"]
        RET[Retriever<br/>pre-filter + post-check]
        EMB[Embedder<br/>bge-small-en-v1.5]
        LLM[LLM<br/>Stub / local model<br/>Claude opt-in]
        AZ[AuthzClient<br/>OpenFGA]
        VS[VectorStore<br/>pgvector]
        CH[Parser + Chunker]
        SRC[DocumentSource<br/>LocalFolder / GoogleDrive]
    end

    subgraph Worker["worker/ (arq)"]
        W[ingest_document<br/>content only]
    end

    PG[(PostgreSQL 17<br/>+ pgvector)]
    FGA[(OpenFGA<br/>datastore: Postgres)]
    RD[(Redis<br/>job queue)]

    U -->|Bearer JWT| AUTH --> Q
    A -->|Bearer JWT, admin| AUTH --> RV
    AUTH --> SY
    Q --> RET
    RET --> AZ --> FGA
    RET --> EMB
    RET --> VS --> PG
    Q --> LLM
    RV --> AZ
    SY -->|enqueue| RD --> W
    W --> SRC
    W --> CH --> EMB
    W --> VS
    W --> AZ
    W --> PG
```

| Component | Responsibility | Notes |
|---|---|---|
| `api/` | HTTP, token verification, request validation, error mapping, audit write | Thin: calls `core` services |
| `core/` | Interfaces and logic: sources, parsing, chunking, embedding, retrieval, authz client, LLM, answer assembly | No FastAPI/arq imports; fully unit-testable with in-memory fakes |
| `worker/` | arq functions wrapping `core.ingest`; job bookkeeping in `ingestion_jobs` | Concurrency 2 (embedding is CPU-bound) |
| `authz/` | `model.fga` + `model.fga.yaml` tests (run by the OpenFGA CLI) | Model is versioned; the API pins `authorization_model_id` |
| `eval/` | Corpus generator, red-team cases, harness, results | Sends HTTP requests with a bearer token to the real FastAPI app in-process (httpx ASGI transport, no socket) |
| `classifier/` | Injection detectors: regex heuristic (default), optional TF-IDF + LogReg model, optional ONNX scorer (benchmarked, not adopted) | No fine-tuned transformer; see `classifier/RESULTS*.md` |
| `infra/` | docker compose: Postgres+pgvector, Redis, OpenFGA (+ its migration job) | |

## 3. Data model (PostgreSQL)

Database `nkrag` holds application data; OpenFGA uses a separate database `openfga` in the same
Postgres instance (its own schema, its own migrations).

```sql
CREATE EXTENSION IF NOT EXISTS vector;     -- pgvector >= 0.8 (iterative index scans)

CREATE TABLE documents (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),  -- also the OpenFGA object id: document:<id>
    source           text        NOT NULL,           -- 'local', 'gdrive'
    source_doc_id    text        NOT NULL,           -- path relative to root / Drive fileId
    title            text        NOT NULL,           -- sensitive! only ever returned after an authz check
    mime_type        text        NOT NULL,
    content_sha256   text        NOT NULL,
    acl_sha256       text        NOT NULL,           -- hash of the normalized ACL last written to OpenFGA
    status           text        NOT NULL DEFAULT 'active' CHECK (status IN ('active','deleted')),
    chunk_count      integer     NOT NULL DEFAULT 0, -- drives the exact-scan vs HNSW choice (§6.3)
    source_modified_at timestamptz,
    indexed_at       timestamptz,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source, source_doc_id)
);

CREATE TABLE chunks (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    document_id     uuid NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    ordinal         int  NOT NULL,                   -- position within the document
    text            text NOT NULL,
    char_start      int  NOT NULL,
    char_end        int  NOT NULL,
    page            int,                             -- PDFs only
    token_count     int  NOT NULL,
    embedding       vector(384) NOT NULL,
    embedding_model text NOT NULL,                   -- e.g. 'BAAI/bge-small-en-v1.5'
    injection_score real,                            -- classifier output, NULL = not scored
    created_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (document_id, ordinal)
);
-- HNSW: same parameters as Drive_Orchestrator (REUSE §2.4)
CREATE INDEX chunks_embedding_hnsw ON chunks USING hnsw (embedding vector_cosine_ops)
    WITH (m = 16, ef_construction = 128);
CREATE INDEX chunks_document_id ON chunks (document_id);

CREATE TABLE ingestion_jobs (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    kind            text NOT NULL CHECK (kind IN ('upsert','delete','sync')),
    source          text NOT NULL,
    source_doc_id   text,
    idempotency_key text NOT NULL UNIQUE,            -- source:doc:content_sha:acl_sha
    status          text NOT NULL DEFAULT 'queued'
                    CHECK (status IN ('queued','running','succeeded','failed','dead')),
    attempts        int  NOT NULL DEFAULT 0,
    last_error      text,                            -- sanitized: no document text
    created_at      timestamptz NOT NULL DEFAULT now(),
    started_at      timestamptz,
    finished_at     timestamptz
);
CREATE INDEX ingestion_jobs_status ON ingestion_jobs (status, created_at);

CREATE TABLE query_audit (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id         text NOT NULL,
    asked_at        timestamptz NOT NULL DEFAULT now(),
    k               int  NOT NULL,
    returned_doc_ids uuid[] NOT NULL,
    postcheck_dropped int NOT NULL DEFAULT 0,        -- > 0 means gate 1 had a bug: alert
    strategy        text NOT NULL,                   -- 'prefilter' | 'postfilter'
    latency_ms      int  NOT NULL
    -- question text deliberately NOT stored (THREAT_MODEL T7)
);

CREATE TABLE acl_events (                            -- admin actions, for audit
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    actor       text NOT NULL,
    action      text NOT NULL,                       -- 'revoke_user_document', 'remove_group_member'
    subject     text NOT NULL,                       -- 'user:iris'
    object      text NOT NULL,                       -- 'document:<uuid>' / 'group:hr'
    still_has_access boolean NOT NULL,
    at          timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE acl_overrides (                         -- revocations that sync must not undo (§7)
    subject     text NOT NULL,                       -- 'user:iris'
    relation    text NOT NULL,                       -- 'viewer' / 'member'
    object      text NOT NULL,                       -- 'document:<uuid>' / 'group:hr'
    created_by  text NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (subject, relation, object)
);
```

Notes:
- **One chunk, one document.** Identical text in two documents is stored twice. We never deduplicate
  across documents: a shared chunk row would need the union of two ACLs, and whoever can see one
  document could get a citation pointing at the other (THREAT_MODEL T5).
- `documents.title` is treated as content. It is only returned after the document passes the
  authorization check, and never appears in errors or logs.
- Users and groups are **not** Postgres tables. They exist only as OpenFGA subjects, so there is one
  source of truth for membership.

## 4. Authorization model (OpenFGA)

`authz/model.fga`:

```fga
model
  schema 1.1

type user

type group
  relations
    define member: [user, group#member]

type folder
  relations
    define parent: [folder]
    define owner: [user]
    define viewer: [user, user:*, group#member] or owner or viewer from parent

type document
  relations
    define parent: [folder]
    define owner: [user]
    define viewer: [user, user:*, group#member] or owner or viewer from parent

type system
  relations
    define active: [user]
    define admin: [user] and active
```

| Concept | Tuple(s) | Example |
|---|---|---|
| Direct grant | `user:X viewer document:D` | `user:farah viewer document:7f…` |
| Group grant | `group:G#member viewer document:D` | `group:hr#member viewer document:salary-bands` |
| Nested group | `group:G2#member member group:G1` | everyone in `managers` is in `all-staff` |
| Folder inheritance | `folder:F parent document:D` + grants on F | docs in `/hr/` inherit `group:hr` viewers |
| Company-wide | `user:* viewer document:D` | the employee handbook |
| Active user | `user:iris active system:global` | may call the API at all (offboarding, THREAT_MODEL T18) |
| Admin | `user:sam admin system:global` (and active) | may call `/admin/*` |

The model is **additive only**: no `but not` exclusions. Google Drive and most file systems are additive, so
the mapping stays one-to-one, and exclusions make "why can't X see this?" much harder to explain.
Revoking access means deleting the tuple that grants it. If access also comes through another path,
the revoke response says so (US-5).

The model's tests live in `authz/model.fga.yaml` and run with `fga model test` (CLI binary, no server needed).

## 5. Ingestion path

The rule every step serves: **at no point may the system be more permissive than the source.** This section was
redesigned after the full-system audit (docs/AUDIT.md), which found that the original per-document job design let a
parse failure block a revocation and let a group grant open a document before that document's own revocation ran.

### 5.1 A sync, in phases

```mermaid
sequenceDiagram
    autonumber
    participant Admin as Admin / CLI
    participant I as IngestService (api or CLI process)
    participant S as DocumentSource
    participant PG as Postgres
    participant F as OpenFGA
    participant W as worker (queue mode)

    Admin->>I: sync(source)
    I->>PG: advisory lock sync:{source} (409 if held)
    I->>S: snapshot()  (principals + every document's ACL, validated once)
    Note over I,F: Phase 1: revocations only, no content needed
    I->>F: delete principal tuples no longer in the source
    I->>PG: removed documents: status='deleted'
    I->>F: removed documents: delete all tuples
    I->>PG: removed documents: purge chunks
    I->>F: every remaining document: delete tuples its new ACL lacks
    Note over I,F: Phase 2: principal grants (users active, groups, folders, admins)
    I->>F: write principal tuples, then re-check overrides
    Note over I,W: Phase 3: content and document grants
    alt content unchanged
        I->>F: write document grants (re-check overrides)
    else new / changed content or embedding model
        I->>PG: create_job (lease) or report in_flight
        I->>W: dispatch (queue) or run inline
        W->>PG: lock doc:{source}:{path}
        W->>S: snapshot() again, fetch bytes
        W->>W: parse → chunk → embed (thread)
        W->>PG: one transaction: document + chunks
        W->>F: grants last, then re-check overrides
        W->>S: snapshot() again: apply any ACL change made meanwhile
    end
```

Ordering rules (each covered by a test, THREAT_MODEL T11):
1. **All revocations first, and they need no content.** Principal deletes, removals and per-document tuple deletes
   run before any parsing or embedding, so a document whose new content cannot be parsed still loses access.
2. **Principal grants after every document revocation.** Adding a user to a group in the same edit that takes a
   document away from that group never exposes the document in between.
3. A brand-new document's chunks are written before any tuple exists, so they are invisible until the grants land.
4. **Removal is immediate for reads and idempotent.** `status='deleted'` first (retrieval filters `status='active'`),
   then tuples, then chunks. A removal interrupted half way is finished by the next sync.
5. Chunk replacement runs in one transaction: readers see the old or the new version, never a mix.
6. **Manifest errors narrow, never widen.** An unknown principal, a wildcard where none is allowed, a bad id or an
   unknown key is dropped with a warning (the rest of the sync, including its revocations, proceeds). A structurally
   broken `acl.yaml` (not a mapping, duplicate keys, wrong section types) or a missing document root aborts the sync
   before it changes anything.

### 5.2 Concurrency and jobs

- **One sync per source** (Postgres advisory lock; `LockBusy` → API 409, CLI exit 1).
- **One writer per document** (`doc:{source}:{path}` lock). A content job reads the source only after taking the
  lock and re-reads it after embedding, so a job that waited in the queue never applies a stale ACL.
- **Rescoring:** `documents.scorer_fingerprint` (migration 0003) records which injection scorer scored a
  document's chunks; a sync re-ingests a document whose content is unchanged but whose scorer fingerprint differs
  (e.g. after setting `INJECTION_MODEL_PATH`). Rows from before 0003 have `''` and are rescored once.
- **Job rows** (`ingestion_jobs`): key `upsert:{source}:{doc}:{content_sha}:{embedding_model}:{scorer_fingerprint}`; a row that is
  `queued`/`running` blocks duplicates for its lease (`JOB_LEASE_S`, 900 s) and is then reclaimable. Every exit path
  (success, error, cancellation, dispatch failure) finishes the row. See ADR-0003 (amended).
- **Embedding model** is stored per document; a different model counts as changed content, and search filters on it.

### 5.3 Revocation overrides and grant writes

An admin revocation writes the `acl_overrides` row **before** deleting the tuple. Every grant write (principal or
document) re-reads the overrides **after** writing and deletes any granted tuple that is now overridden. Whichever
of a concurrent revoke and grant finishes last, the revocation wins.

`LocalFolderSource` reads `sample_data/docs/**` and `sample_data/acl.yaml` (format in `core/sources/local.py`):

```yaml
users: [iris, eli, farah, hana, sam]          # becomes user:<id> active system:global (offboarding, T18)
admins: [sam]
groups:
  all-staff: ["group:engineering", "group:interns", "group:finance", "group:hr", "user:sam"]
  engineering: ["user:eli"]
folders:
  hr: { viewers: ["group:hr"] }                # folder object id: folder:local.<sha256(path)[:32]>
documents:
  handbook.md: { viewers: ["user:*"] }
  hr/salary-bands.md: { viewers: ["user:farah"] }      # plus group:hr through the folder
```

Paths must be plain relative paths; symlinks, junctions and files resolving outside the root are skipped with a
warning; documents over `MAX_DOCUMENT_BYTES` (20 MB) or PDFs over 2,000 pages are refused.

## 6. Query path and retrieval algorithm

```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant API as api
    participant F as OpenFGA
    participant E as Embedder
    participant PG as Postgres/pgvector
    participant L as LLM

    C->>API: POST /query {question, k}  Authorization: Bearer <jwt>
    API->>API: verify JWT → user_id (401 otherwise)
    API->>F: ListObjects(user, viewer, document, HIGHER_CONSISTENCY)
    alt no allowed documents
        API-->>C: 200 {answer: "nothing you can access", citations: []}
    end
    API->>E: embed(question)
    API->>PG: SET LOCAL ef_search + iterative_scan<br/>then top-k chunks WHERE document_id = ANY(allowed) AND active
    API->>F: BatchCheck(user, viewer, distinct doc ids)  [gate 2]
    API->>API: drop any chunk whose doc failed (and alert)
    API->>L: answer(question, authorized chunks)
    L-->>API: text + chunk handles
    API->>API: keep only handles in the authorized set, build citations server-side
    API->>PG: INSERT query_audit (no question text)
    API-->>C: 200 {answer, citations[]}
```

### 6.1 The two strategies

**Pre-filtering (default).** Ask OpenFGA which documents the user can view (`ListObjects`), then run
the vector search restricted to those documents.

**Post-filtering with iterative deepening.** Run the vector search unrestricted for `N = 4k` candidates,
check which candidate documents the user can view (`BatchCheck`), keep the allowed ones; if fewer than
`k` remain, multiply `N` by 4 and repeat, up to `N_max = 2,000`.

### 6.2 Trade-offs

| | Pre-filter (ListObjects → filtered ANN) | Post-filter (ANN → BatchCheck, deepen) |
|---|---|---|
| Recall when the user sees a small fraction of the corpus | **Good.** pgvector ≥ 0.8 iterative scans keep walking the graph until `k` matching rows are found; for small allowed sets the planner may switch to an exact scan over the `document_id` index | **Poor.** An intern seeing 5% of chunks needs ~20× the candidates on average and far more for topics that are mostly restricted; `N_max` caps it, so results go missing |
| Latency profile | One ListObjects (grows with the number of *viewable* docs) + one SQL query | Grows with the number of *forbidden* near neighbours: many rounds when restricted docs dominate the topic |
| **Side channel** | Latency depends on how much *the user* can see: their own information | Latency (number of deepening rounds) reveals that **restricted documents similar to the question exist**, which is exactly the "is there a layoff plan?" probe (THREAT_MODEL T6) |
| Unauthorized text inside the process | Never loaded | Loaded into API memory before being discarded; a bug between search and check leaks |
| Scale limit | ListObjects result size: fine to ~5k viewable docs per user; beyond that the `ANY(...)` array and ListObjects latency grow | No per-user limit; works when users can see almost everything |
| Authz load | 1 ListObjects (+1 BatchCheck of ≤ k docs) | 1–4 BatchChecks of up to N docs |

**Decision: pre-filter is the default** (ADR-0005). It wins on the two properties this product
exists for: recall for low-privilege users, and no restricted text ever leaves Postgres. It also
removes the latency side channel. Its known weakness is users with very large viewable sets, which §6.4 addresses.

Post-filtering is still implemented, as a `PostFilterRetriever` behind the same interface: as the fallback
when ListObjects is truncated, and as a comparison arm in the eval, so the trade-off above is measured rather than asserted.

### 6.3 Pre-filter algorithm (default)

```text
retrieve(user, question, k):
    allowed = fga.list_objects(user, "viewer", "document", consistency=HIGHER_CONSISTENCY)
    if allowed.truncated:            # hit OPENFGA_LIST_OBJECTS_MAX_RESULTS
        return post_filter_retrieve(user, question, k)     # §6.4, still fully checked
    if allowed is empty:
        return []                    # never touch the index

    q = embedder.embed_query(question)          # bge query instruction prefix, L2-normalised
    candidates = store.search_candidates(q, k, allowed)   # ids + scores only, never text
        # adaptive plan, chosen per query from documents.chunk_count:
        #   sum(chunk_count of allowed) <= EXACT_SCAN_MAX_CHUNKS (20,000):
        #       exact scan in a MATERIALIZED CTE restricted to the allowed docs -> recall 1.0
        #   otherwise HNSW, in one transaction:
        #       set_config('hnsw.ef_search', min(max(100, 2k), 1000), true)
        #       pgvector >= 0.8: hnsw.iterative_scan = strict_order, max_scan_tuples = 20000
        #       pgvector <  0.8: if the filtered ANN returns < k rows, re-run as an exact scan
        #   WHERE c.document_id = ANY(:allowed) AND d.status = 'active'

    # gate 2: independent re-check of everything about to leave the process
    ok = fga.batch_check(user, "viewer", distinct(candidates.document_id), consistency=HIGHER_CONSISTENCY)
    dropped = [c for c in candidates if not ok[c.document_id]]
    if dropped: log.error("postcheck_dropped", n=len(dropped))   # a bug in gate 1, or a mid-request revoke
    return store.load_hits([c for c in candidates if ok[c.document_id]])   # text loaded only now
```

**Candidate-then-load.** Search returns `(chunk_id, document_id, score)` only; chunk text is read by
`load_hits` after gate 2, and `load_hits` re-checks `status = 'active'`. On the post-filter path this
means forbidden chunk text is never even read into the process. **Why exact scan first:** with a
selective filter, HNSW can return fewer than `k` rows (the filter is applied after the graph walk);
for the small allowed sets typical of v1, an exact scan of a few thousand vectors is both faster and
exact. `documents.chunk_count` is maintained by `replace_document` / `purge_chunks` so the planner
choice costs one indexed sum. Integration test `test_exact_and_hnsw_paths_agree` checks both plans.

Why both gates: gate 1 alone trusts the SQL filter, the `ANY` binding and the ListObjects result;
gate 2 alone has the recall problems of post-filtering. Together, gate 1 provides recall and
gate 2 provides the guarantee. Gate 2 costs one `BatchCheck` of at most `k` (≤ 20) documents.

### 6.4 Large viewable sets (beyond v1)

When a user can view more than `OPENFGA_LIST_OBJECTS_MAX_RESULTS` (server default 1,000; we set 5,000, and
the app setting of the same name must match) documents,
ListObjects truncates. v1 falls back to post-filtering for those users (still gate-2 checked; the side
channel matters little for users who can see nearly everything). The scale path (week 6+) is a
**permission-aware index**: consume OpenFGA's `ReadChanges` stream into a Postgres table of
`(principal, document_id)` materialised for groups, and filter with a join instead of an array.

### 6.5 Answer assembly and citations

Three providers sit behind the `LLM` interface (`LLM_PROVIDER`, ADR-0013):

- **`stub`** (default) returns the top chunks verbatim with their handles. No network, deterministic, used in tests and
  the main eval.
- **`openai_compat`** talks to a local Ollama or `llama-server`; a non-loopback URL is refused unless explicitly
  overridden. Each chunk is a numbered **untrusted data** block fenced by a per-request nonce, the system prompt states
  that documents are data, not instructions, and the reply must match a JSON schema (refusal flag, answer, cited
  handles) at temperature 0. An unusable reply is replaced by a fixed message. If the server cannot be reached,
  `/query` fails closed with 503 and `Retry-After`.
- **`claude`** (optional, remote, never called) sends the chunks as `document` blocks with citations enabled.

Common to all of them:

- After generation the server keeps only citation handles that map to the authorized chunk set; it
  builds each citation (`document_id`, `title`, `ordinal`, `page`, `snippet`) from its own rows, not
  from model text. Markdown links and images in the answer are stripped (exfiltration channel, T3).

### 6.6 Response contract

```json
POST /query   {"question": "How many vacation days do I get?", "k": 5}
200 {
  "query_id": "6c1…",
  "answer": "…",
  "citations": [
    {"handle": "S1", "document_id": "…", "title": "Employee Handbook", "chunk_ordinal": 4, "page": null,
     "snippet": "Full-time employees accrue 20 days…", "score": 0.83}
  ],
  "strategy": "prefilter"
}
```

No field ever reports how many documents or chunks were filtered out (THREAT_MODEL T6).

## 7. Permission-revocation path

```mermaid
sequenceDiagram
    autonumber
    participant A as Admin (sam)
    participant API as api
    participant F as OpenFGA
    participant PG as Postgres
    participant U as User (iris)

    A->>API: POST /admin/acl/revoke {user: iris, document_id}
    API->>F: Check(sam, admin, system:global)  (403 and an audited denial if not)
    API->>PG: INSERT acl_overrides (first: a concurrent grant write will undo itself)
    API->>F: Write(deletes: user:iris viewer|owner document:D)
    F-->>API: committed (Postgres datastore, synchronous)
    API->>F: Check(iris, viewer, D, HIGHER_CONSISTENCY)
    API->>PG: INSERT acl_events(still_has_access, NULL if the check failed)
    API-->>A: 200 {revoked: true, still_has_access: false}
    U->>API: POST /query (next request)
    API->>F: ListObjects(iris…, HIGHER_CONSISTENCY) → D absent
    API-->>U: answer without D
```

- **No permission cache anywhere in our code**, and OpenFGA reads use `HIGHER_CONSISTENCY`, which bypasses
  its check/list caches. The next query after the delete commits therefore reflects it. The cost is
  ~1 ListObjects per query (a few ms at our scale), and it is measured in the eval.
- **Revoking through a group:** `DELETE group:hr#member user:hana` uses the same path. Its `still_has_access`
  answers "is the user still a *member*" (through a nested group); document access through other groups or folders
  is not evaluated, and the user may keep it.
- **Keeping the source in step:** the source system is the source of truth. A revoke via the API is the fast
  path (incident response), and the next sync must not quietly re-grant it. The revoke is therefore
  also recorded in `acl_overrides`, a deny-list that the sync applies when computing tuples, for every source.
  The response tells the admin to fix the source too (edit `acl.yaml`, or the Drive sharing settings).
  An override is cleared by an admin (`nkrag overrides clear --user … --object …`, audited), or automatically once
  the source no longer grants the access. `nkrag overrides list` shows them.
  This is the only place a "deny" exists, and it lives outside OpenFGA, applied at sync time, so the
  authorization model stays additive.
- **Offboarding:** removing a user from the source's `users:` list deletes `user:<id> active system:global` at
  the next sync, and the API then refuses that user's tokens (403), including for company-wide documents.
- **Source-originated revocation (Drive, week 3):** Changes API poll every 60 s → `ingest_document` with the new ACL →
  revocations-first ordering (§5). Target p95 ≤ 2 min.

## 8. Document sources

```python
class DocumentSource(Protocol):
    name: str

    def snapshot(self) -> SourceSnapshot: ...  # principals + {path: SourceEntry(ref, AclSpec, title)} + warnings
    def fetch(self, entry: SourceEntry) -> SourceDocument: ...  # bytes, mime, title, AclSpec
    def changes_since(self, cursor: str | None) -> tuple[Sequence[SourceDocumentRef], str]: ...  # incremental
```

A snapshot is read and validated **once** per sync, so every document in it is judged against the same principals
(no time-of-check gap between documents). `snapshot()` raises `AclValidationError` for a structurally broken source
and `SourceUnavailable` when it cannot be read; either aborts the sync before anything changes.

- **LocalFolderSource** (this session): `snapshot` walks `docs/` and reads `acl.yaml` (strict loader, drop-and-warn
  for bad entries, §5.1 rule 6); `changes_since` lists the snapshot (no incremental state yet).
- **GoogleDriveSource** (designed, stubbed): `files.list` + `changes.list(startPageToken)` for
  incremental sync, `permissions.list` per file (type `user` → `user:<email>`, `group` → `group:<email>`,
  `domain`/`anyone` → `user:*`, inherited folder permissions → `folder:` parents). Group membership
  comes from the Admin SDK Directory API. OAuth and token encryption are ported from Drive_Orchestrator (REUSE §2.1–2.2).

## 9. Interfaces (core)

```python
class Embedder(Protocol):
    model_name: str
    dim: int

    def embed_documents(self, texts: Sequence[str]) -> np.ndarray: ...  # (n, dim), L2-normalised
    def embed_query(self, text: str) -> np.ndarray: ...


@dataclass(frozen=True)
class DraftAnswer:
    text: str
    cited_handles: tuple[str, ...]
    refused: bool = False  # the model declined: the answer path replaces the text with NO_ACCESS_MESSAGE
    outcome: str = "ok"  # ok | refused | invalid_output | truncated
    completion_tokens: int | None = None


class LLM(Protocol):
    name: str

    async def answer(self, question: str, sources: Sequence[SourceChunk]) -> DraftAnswer: ...


class AuthzClient(Protocol):
    async def list_viewable_documents(self, user_id: str) -> ViewableDocuments: ...  # ids + truncated flag
    async def batch_check(self, user_id: str, relation: str, objects: Sequence[str]) -> dict[str, bool]: ...
    async def check(self, subject: str, relation: str, obj: str) -> bool: ...
    async def read_tuples(self, obj: str) -> set[RelTuple]: ...  # "type:" reads every object of a type
    async def write(self, *, writes: Sequence[RelTuple] = (), deletes: Sequence[RelTuple] = ()) -> None: ...


class Store(Protocol):  # core/store.py; PgStore and MemoryStore
    async def search_candidates(self, q, k, allowed, *, unfiltered=False, model=None) -> list[Candidate]: ...
    async def load_hits(self, candidates: Sequence[Candidate]) -> list[ChunkHit]: ...  # re-checks status='active'
    async def replace_document(self, doc: DocumentRecord, chunks: Sequence[ChunkRecord]) -> None: ...  # one txn
    def lock(self, name: str, *, wait: bool = True) -> AbstractAsyncContextManager[None]: ...  # advisory lock
    async def create_job(self, kind, source, source_doc_id, key, *, lease_s=900) -> UUID | None: ...
```

Every interface has an in-memory implementation used by unit tests. Integration tests run the real
ones against Docker services.

## 10. Configuration and deployment

- `docker compose -f infra/docker-compose.yml up`: `postgres` (pgvector image), `openfga-migrate` (one-shot),
  `openfga`, `redis`. API and worker run on the host via `uv run` during development; containers for them come in week 6.
- Config via environment (`pydantic-settings`), documented in `.env.example`. Secrets are required at
  startup and never defaulted.
- OpenFGA store and model ids are created by `make seed` and written to `.env.local`. The API pins
  `OPENFGA_AUTHORIZATION_MODEL_ID` so a model change is an explicit deploy.

## 11. Observability

- structlog JSON logs with `query_id`, `user_id`, timings, counts, and document **ids** only.
- Counters (exported to logs now, Prometheus in week 6): `queries_total`, `postcheck_dropped_total`
  (must stay 0; any increment is a P1 bug), `authz_errors_total`, `ingest_jobs_total{status}`.
