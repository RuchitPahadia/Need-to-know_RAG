# 0003. Redis + arq for ingestion jobs; job state lives in Postgres

- Status: Accepted
- Date: 2026-12-20

## Context
Ingestion (parse, embed, write tuples) is slow and retryable; it must not run in request handlers. The brief allows
arq or RQ. Drive_Orchestrator used BullMQ with retries, exponential backoff and a dead-letter queue.

## Decision
Use **arq** on Redis, with Postgres as the system of record for jobs:
- arq functions `sync_source`, `ingest_document`, `delete_document`; `max_tries = 3`, exponential backoff
  (5 s, 10 s, 20 s); after the last try the job row goes to `dead` (our DLQ).
- arq `_job_id` = the job's idempotency key, so duplicate enqueues are dropped; the `ingestion_jobs.idempotency_key`
  unique constraint is the durable guard.
- A thin `JobQueue` adapter (`enqueue(kind, job_id)`) is the only place that imports arq.
- `INGEST_MODE=inline` runs the same functions synchronously for tests and the CLI. It is explicit, never a silent fallback.

## Why arq over RQ
- **Async-native**: the rest of the stack (psycopg 3 async, OpenFGA async SDK, httpx) is async; ingest code is shared
  with the API without sync/async duplication.
- **Runs on Windows** for local development; RQ workers rely on `fork()` and need WSL or Docker on Windows.
- Built-in retries with backoff, job ids for deduplication, and cron jobs (periodic source sync).

## Risks
- arq is in **maintenance-only mode** upstream (still released: 0.28.0, April 2026). Mitigation: the adapter boundary
  plus Postgres-held job state make a swap (SAQ, Streaq, or Postgres `SKIP LOCKED`) a contained change of about one file.
- Redis is not the record. If Redis loses jobs, a periodic reconciler re-enqueues `queued` rows older than 5 minutes.

## Alternatives considered
- *RQ:* mature and actively maintained, but sync/fork-based (above).
- *Celery:* heavy for three job types; weak asyncio story.
- *Postgres-only queue (`SELECT … FOR UPDATE SKIP LOCKED`, e.g. procrastinate):* would remove Redis entirely. A good
  option, but the brief fixes Redis, and it is the documented swap path.
