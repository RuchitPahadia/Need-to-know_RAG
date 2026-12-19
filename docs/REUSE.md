# Reuse plan: what we take from Drive_Orchestrator (and what we don't)

Need-to-Know RAG builds on [Drive_Orchestrator](https://github.com/RuchitPahadia/Drive_Orchestrator)
(Next.js/TypeScript, Google Drive OAuth, AES-256-GCM token storage, BullMQ/Redis indexing worker,
pgvector + HNSW semantic search over photos). This document records what was read during the
Phase 0 recon (shallow clone at commit `61a7a3b`, kept read-only under `reference/`, git-ignored),
how each pattern maps to Python, and what we deliberately leave behind.

The reference repo was **not** executed and its dependencies were **not** installed.

A secondary reference, [Enterprise_Auth](https://github.com/RuchitPahadia/Enterprise_Auth)
(Spring Boot, JWT + RBAC), was skimmed for identity/role ideas only.

---

## 1. Summary table

| Area | Drive_Orchestrator file(s) | Port? | Python target (this repo) | Change on the way over |
|---|---|---|---|---|
| Token encryption | `lib/crypto.ts`, `tests/crypto.test.ts` | **Yes** | `core/crypto.py` (week 3, with the Drive connector) | Real 32-byte key instead of SHA-256 of a passphrase; key-id prefix for rotation; AAD binding ciphertext to its account row |
| Google OAuth | `lib/google-oauth.ts`, `lib/oauth.ts`, `app/api/accounts/{connect,callback}/route.ts` | **Yes (week 3)** | `core/sources/google_drive/oauth.py` + FastAPI routes | Scope changes from `drive.file` to `drive.readonly` (we must see existing files and their permissions); keep the `state` anti-CSRF cookie + constant-time compare |
| Token refresh | `lib/drive-client.ts` | **Yes (week 3)** | `GoogleDriveSource._client()` | Keep the 5-minute proactive refresh window and "re-encrypt and persist refreshed token" behaviour |
| Drive listing | `lib/drive-scanner.ts` | **Partly** | `GoogleDriveSource.list_documents()` | Replace full rescans with the Drive **Changes API** (`changes.list` + `startPageToken`) so content *and permission* changes arrive incrementally |
| Job queue | `lib/queue.ts`, `lib/indexing-scheduler.ts`, `workers/indexer.ts` | **Pattern only** | `worker/` with **arq** (see ADR-0003) | Keep: 3 attempts, exponential backoff, dead-letter handling, graceful SIGTERM. Change: durable job state in a Postgres `ingestion_jobs` table, idempotency keys, no silent inline fallback |
| DB access | `lib/db.ts` | **Pattern** | `core/db.py` (psycopg 3 async pool) | Keep: single pool, parameterised SQL only, `withTransaction` helper, TLS verification via a CA cert. Drop the Next.js HMR singleton hack |
| Vector schema | `db/schema.sql`, `scripts/migrate-hnsw-tuning.sql` | **Yes** | Alembic migration `0001` | Same HNSW parameters (`m=16`, `ef_construction=128`, cosine ops), `ef_search` raised per transaction; 384-d (bge-small) instead of 512-d (CLIP) |
| Embedding service | `lib/embeddings.ts` | **Pattern** | `core/embedding.py` (`Embedder` protocol) | Keep: lazy singleton model load, L2 normalisation, dimension/finite checks before writing to pgvector |
| Search query | `app/api/photos/search/route.ts` | **Pattern, with a fix** | `core/retrieval.py` | The reference filters by `WHERE p.user_id = $2` *after* an HNSW scan, which silently returns fewer than `k` rows for selective filters. We pre-filter with pgvector ≥ 0.8 iterative scans (ADR-0005) |
| Rate limiting | `lib/rate-limit.ts`, `tests/rate-limit.test.ts` | **Yes (week 6)** | `api/ratelimit.py` | Same fixed-window algorithm and test cases, but backed by Redis (`INCR` + `EXPIRE`) so it holds across API replicas |
| API helpers | `lib/api-utils.ts` | **Yes** | `api/errors.py` | Generic client error messages, full detail server-side only; `Retry-After` on 429 |
| Logging | `lib/logger.ts` | **Pattern, with a fix** | `core/logging.py` (structlog JSON) | The reference logs raw search text (`Generating embedding for query: "..."`). We never log question text, chunk text or document titles (THREAT_MODEL T7) |
| Tests | `tests/*.test.ts` (vitest, unit only) | **Pattern** | `tests/` (pytest) | Add what the reference lacks: integration tests against real Postgres/OpenFGA in CI |
| CI | `.github/workflows/ci.yml` | **Pattern** | `.github/workflows/ci.yml` | Same stages (typecheck, lint, test) plus service containers for integration tests |
| Docker compose | `docker-compose.yml` | **Pattern** | `infra/docker-compose.yml` | Keep health-checked `depends_on`; add Postgres+pgvector and OpenFGA |

---

## 2. Details per area

### 2.1 Token encryption (`lib/crypto.ts`)

What it does: AES-256-GCM, a fresh random 12-byte IV per call, a 16-byte auth tag, serialised as
`ivHex:tagHex:cipherHex`. The key is `SHA-256(TOKEN_ENCRYPTION_KEY)`. Tests cover round-trip, IV
uniqueness, format, malformed input, tampered tag and unicode.

Port to Python with `cryptography.hazmat.primitives.ciphers.aead.AESGCM`:

```python
# core/crypto.py (week 3)
def encrypt(plaintext: str, *, aad: bytes) -> str:
    nonce = os.urandom(12)
    ct = AESGCM(_key(KEY_ID)).encrypt(nonce, plaintext.encode(), aad)  # ct includes the 16-byte tag
    return f"v1:{KEY_ID}:{b64(nonce)}:{b64(ct)}"
```

Improvements, each with a test:

1. **Key material.** SHA-256 of a passphrase is not a KDF: a weak passphrase gives a weak key.
   We require `TOKEN_ENCRYPTION_KEYS` to hold base64-encoded 32-byte random keys and refuse to start otherwise.
2. **Rotation.** A `key_id` in the envelope lets several keys coexist: decrypt with any, encrypt with the newest.
3. **AAD.** Bind each ciphertext to its row (`aad = f"oauth_account:{account_id}".encode()`), so an attacker
   with DB write access cannot swap one account's encrypted token into another row.
4. Port the six existing test cases as-is; add rotation and AAD-mismatch cases.

### 2.2 Google OAuth (`lib/google-oauth.ts`, connect/callback routes)

Keep:
- `access_type=offline` + `prompt=consent` so a refresh token is always issued.
- 32 random bytes of `state` in a 10-minute `httpOnly`, `SameSite=Lax` cookie, compared in constant time
  (`hmac.compare_digest`) on the callback; generic error messages to the browser, details in server logs.
- Re-connect updates the existing row rather than inserting a duplicate.

Change:
- **Scope.** The reference uses `drive.file`, which only sees files the app created or the user opened
  with it. That is the right least-privilege choice for a photo uploader, and the wrong one for
  "answer questions over the company's existing documents". We need `drive.readonly` (content +
  `permissions`), or for a Workspace deployment a domain-wide-delegated service account. This will
  be decided in week 3 (ADR to be written then); the stub in this session documents both options.
- Per-user OAuth reads the Drive **as that user**. For a company index we want a single indexing
  identity plus per-document permission lists, *not* one index per user. See ARCHITECTURE §8.

### 2.3 Queue and worker (`lib/queue.ts`, `workers/indexer.ts`)

Keep: `attempts: 3`, exponential backoff (5 s → 10 s → 20 s), dead-letter on exhaustion,
completed-job retention for audit, concurrency 2 for CPU-bound model inference, graceful `SIGTERM`.

Change:
- When `REDIS_URL` is missing the reference falls back to a mock queue that either throws or runs inline,
  depending on the environment. Silent mode switches make "is it indexed?" hard to reason about.
  We use **one explicit mode** per process: `INGEST_MODE=queue|inline` (inline only for tests and the CLI).
- Job state lives in Postgres (`ingestion_jobs`), not only in Redis. Redis becomes a delivery mechanism;
  the database is the record. This also makes the queue library swappable (ADR-0003).
- Jobs carry an **idempotency key** (`source:source_doc_id:content_sha256:acl_hash`) so a re-delivered
  job is a no-op. The reference enqueues without a `jobId`, so duplicates are possible.

### 2.4 pgvector schema and HNSW settings

Reference: `VECTOR(512)`, `hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 128)`,
recommending `hnsw.ef_search = 100`. We keep the same index parameters (they are sensible defaults
for < 10 M vectors) with a 384-d column, and set `ef_search` per transaction with `SET LOCAL` so it
cannot leak into other pooled sessions.

The reference search query filters on `user_id` after the ANN scan. pgvector applies `WHERE` filters
to the `ef_search` candidates the index returns, so a selective filter can return far fewer than
`LIMIT` rows. For a single-owner photo library that rarely bites; for permission filtering, where
an intern may see only 5% of chunks, it is the main correctness problem. ADR-0005 covers the fix.

### 2.5 Rate limiting (`lib/rate-limit.ts`)

An in-memory fixed window, keyed `search:<userId>`, 30/min, with pure functions and an injectable clock
for tests. We port the algorithm and the four test cases, swap the store for Redis, and key it on the
authenticated subject. Scheduled for week 6 (not a confidentiality control).

### 2.6 Tests

The reference has fast unit tests for crypto, rate limiting, pagination and image validation, and
`scripts/test-phase*.ts` scripts that need a live database. CI runs only the unit tests. We copy the
style (small, pure, injectable clock) and add what is missing for a security-critical system:
integration tests against real Postgres + OpenFGA in CI, and property-style invariant tests.

### 2.7 Enterprise_Auth (RBAC ideas)

- JWT (HS256, `sub` = username, 24 h expiry), roles loaded from the DB per request, `@PreAuthorize("hasRole('ADMIN')")`
  on admin controllers.
- **Taken:** "identity comes from a verified token, never from the request body" (ADR-0010); a coarse admin
  role guarding the revoke endpoint (modelled as `system:global#admin` in OpenFGA).
- **Not taken:** role-based checks for document access. Two roles cannot express "Farah and the HR
  group can see this one spreadsheet". Per-object relationships (ReBAC, ADR-0004) can. Also not taken:
  the default `JWT_SECRET` fallback in `application.yml`. We fail at startup when secrets are missing.

---

## 3. Deliberately not carried over

| Item | Why not |
|---|---|
| Multi-account storage routing, replication factor, quota tracking (`storage-router.ts`, `photo_replicas`) | Photo-storage features; unrelated to question answering |
| Thumbnails as base64 in the DB, EXIF parsing, `sharp` | Image-specific |
| CLIP ViT-B/32 (`Xenova/clip-vit-base-patch32`) | Cross-modal image model; text retrieval wants a text-tuned model (bge-small) |
| NextAuth session handling, Next.js middleware matcher | Different stack; we use FastAPI dependencies |
| Global singletons for HMR | A Next.js dev-server workaround with no Python equivalent need |
| `drive.file` scope | Wrong for indexing pre-existing documents (see §2.2) |
| Silent queue fallback (mock queue when `REDIS_URL` unset) | Ambiguous runtime behaviour (see §2.3) |
| Logging of raw query text | Leaks sensitive intent into logs (THREAT_MODEL T7) |
| `graphify-out/`, `agents/`, `.agents/` | Tooling artefacts of that repo |
| `rejectUnauthorized: false` fallback for remote DB TLS | We require `sslmode=verify-full` for non-local databases |
