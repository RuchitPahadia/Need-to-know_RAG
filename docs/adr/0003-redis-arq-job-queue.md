# 0003. Redis + arq for ingestion jobs; job state lives in Postgres

- Status: Accepted (amended after the full-system audit, see docs/AUDIT.md)
- Date: 2026-12-20

## Context
Ingestion (parse, embed, write tuples) is slow and retryable; it must not run in request handlers. The brief allows
arq or RQ. Drive_Orchestrator used BullMQ with retries, exponential backoff and a dead-letter queue.

## Decision
Use **arq** on Redis, with Postgres as the system of record for jobs:
- One arq function, `ingest_document(job_id, source_doc_id)` (content only); `max_tries = 3`, exponential backoff
  (5 s, 10 s, 20 s), 600 s timeout; after the last try the job row goes to `dead` (our DLQ). Revocations and deletions
  never go through the queue: sync applies them synchronously before any content work (ARCHITECTURE §5).
- `ingestion_jobs.idempotency_key` (`upsert:{source}:{doc}:{content_sha}:{embedding_model}:{scorer_fingerprint}`) is the durable guard.
  The ACL is *not* in the key: the job reads the current ACL from the source when it runs.
- Each dispatch uses a **fresh** arq `_job_id`. Reusing the row id made arq silently drop a re-dispatch while the
  previous run's result was still kept (found in the audit). A `None` from `enqueue_job` raises, and the row is
  marked failed.
- A thin `ArqDispatcher` (`worker/queue.py`) is the only place that imports arq.
- `INGEST_MODE=inline` runs the same functions synchronously for tests and the CLI. It is explicit, never a silent fallback.

## Why arq over RQ
- **Async-native**: the rest of the stack (psycopg 3 async, OpenFGA async SDK, httpx) is async; ingest code is shared
  with the API without sync/async duplication.
- **Runs on Windows** for local development; RQ workers rely on `fork()` and need WSL or Docker on Windows.
- Built-in retries with backoff, job ids for deduplication, and cron jobs (periodic source sync).

## Risks
- arq is in **maintenance-only mode** upstream (still released: 0.28.0, April 2026). Mitigation: the adapter boundary
  plus Postgres-held job state make a swap (SAQ, Streaq, or Postgres `SKIP LOCKED`) a contained change of about one file.
- Redis is not the record. **Amended after the audit:** there is no reconciler. Instead, `queued`/`running` rows carry
  a **lease** (`JOB_LEASE_S`, 900 s, longer than the job timeout); a later sync may reclaim an expired row and
  dispatch it again. Every exit path of a job, cancellation included, finishes the row. A job lost in Redis therefore
  delays a *content* update by at most one lease plus one sync interval. It can never delay a revocation, because
  revocations do not use the queue.

## Alternatives considered
- *RQ:* mature and actively maintained, but sync/fork-based (above).
- *Celery:* heavy for three job types; weak asyncio story.
- *Postgres-only queue (`SELECT … FOR UPDATE SKIP LOCKED`, e.g. procrastinate):* would remove Redis entirely. A good
  option, but the brief fixes Redis, and it is the documented swap path.
