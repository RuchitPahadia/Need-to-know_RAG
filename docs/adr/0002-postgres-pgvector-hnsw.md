# 0002. PostgreSQL + pgvector (HNSW) as the vector store

- Status: Accepted
- Date: 2026-12-20

## Context
We need vector similarity search *combined with* relational filtering (document status, allowed document ids)
and transactional updates (replace a document's chunks atomically). Scale target is ≤ 1M chunks per deployment.

## Decision
- PostgreSQL 17 with **pgvector ≥ 0.8**, cosine distance on L2-normalised 384-d vectors.
- HNSW index `m = 16, ef_construction = 128` (same as Drive_Orchestrator, REUSE §2.4); `ef_search` set per
  transaction with `SET LOCAL` (default `max(100, 2k)`).
- **Iterative index scans** (`hnsw.iterative_scan = strict_order`, `max_scan_tuples = 20000`) so filtered queries
  keep scanning until `k` rows pass the filter, which is the reason for the ≥ 0.8 floor.
- Schema in Alembic migrations; raw SQL via psycopg 3 (no ORM in the hot path).

## Alternatives considered
- *Dedicated vector DB (Qdrant, Weaviate, Pinecone):* strong filtered search, but a second datastore to keep
  consistent with document state; transactions across the two are impossible. Revisit beyond ~10M chunks.
- *IVFFlat:* needs training on data and re-tuning as data grows; worse recall/latency trade-off at our scale.
- *Exact search only:* fine for the 50-doc corpus, not for the 1M-chunk envelope.

## Consequences
- One database for documents, chunks, jobs and audit, with real transactions (revoke-first ordering is simpler).
- Filtered recall depends on pgvector behaviour, so the eval measures it explicitly (EVALUATION M3).
- OpenFGA also uses this Postgres instance (separate database), so there is one stateful service to back up.
