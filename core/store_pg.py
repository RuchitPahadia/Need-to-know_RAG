"""PostgreSQL + pgvector implementation of `Store` (ADR-0002).

Filtered search picks one of two plans (ARCHITECTURE §6.3):
- the allowed documents hold ≤ `exact_scan_max_chunks` chunks, or pgvector < 0.8 → exact scan over just
  the allowed chunks (a MATERIALIZED CTE keeps the planner off the HNSW index). Recall is 1.0 and the
  work does not depend on documents the user cannot see.
- otherwise (pgvector ≥ 0.8) → HNSW with `ef_search` raised per transaction and iterative scans, so the
  graph walk continues until `n` rows pass the filter; a still-short result falls back to exact. That
  fallback's cost depends on forbidden neighbours: a residual timing channel, THREAT_MODEL T6.
Search statements are never server-side prepared: a cached generic plan could pin one plan choice per
pooled connection (audit concurrent-query-isolation).
"""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import tuple_row
from psycopg_pool import AsyncConnectionPool

from core.embedding import Vector
from core.logging import get_logger
from core.store import DEFAULT_JOB_LEASE_S, AclEvent, AuditEntry, LockBusy, check_filter_args
from core.types import Candidate, ChunkHit, ChunkRecord, DocumentRecord, RelTuple

log = get_logger(__name__)

_DOC_COLUMNS = (
    "id, source, source_doc_id, title, mime_type, content_sha256, acl_sha256, status, chunk_count, embedding_model, "
    "scorer_fingerprint"
)
_HNSW_EF_SEARCH_MAX = 1000  # pgvector's upper bound


def _doc(row: tuple[Any, ...]) -> DocumentRecord:
    return DocumentRecord(*row)


async def _configure(conn: AsyncConnection[Any]) -> None:
    from pgvector.psycopg import register_vector_async

    await register_vector_async(conn)


class PgStore:
    def __init__(self, pool: AsyncConnectionPool[Any], *, ef_search_min: int, exact_scan_max_chunks: int) -> None:
        self._pool = pool
        self._ef_min = ef_search_min
        self._exact_max = exact_scan_max_chunks
        self.iterative_scan = False

    @classmethod
    async def open(
        cls,
        dsn: str,
        *,
        ef_search_min: int = 100,
        exact_scan_max_chunks: int = 20_000,
        statement_timeout_ms: int = 10_000,
        pool_timeout_s: float = 5.0,
        max_size: int = 10,
    ) -> PgStore:
        pool: AsyncConnectionPool[Any] = AsyncConnectionPool(
            dsn,
            min_size=1,
            max_size=max_size,
            timeout=pool_timeout_s,  # checkout deadline: fail fast (503) instead of hanging when Postgres is down
            kwargs={"options": f"-c statement_timeout={int(statement_timeout_ms)}"},
            configure=_configure,
            open=False,
        )
        await pool.open(wait=True, timeout=10)
        store = cls(pool, ef_search_min=ef_search_min, exact_scan_max_chunks=exact_scan_max_chunks)
        async with pool.connection() as conn:
            row = await (await conn.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector'")).fetchone()
        version = tuple(int(p) for p in str(row[0]).split(".")[:2]) if row else (0, 0)
        store.iterative_scan = version >= (0, 8)
        log.info("pgvector_detected", version=row[0] if row else None, iterative_scan=store.iterative_scan)
        return store

    async def close(self) -> None:
        await self._pool.close()

    # ------------------------------------------------------------------ documents
    async def get_document(self, source: str, source_doc_id: str) -> DocumentRecord | None:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                f"SELECT {_DOC_COLUMNS} FROM documents WHERE source = %s AND source_doc_id = %s",
                (source, source_doc_id),
            )
            row = await cur.fetchone()
        return _doc(row) if row else None

    async def get_document_by_id(self, doc_id: UUID) -> DocumentRecord | None:
        async with self._pool.connection() as conn:
            cur = await conn.execute(f"SELECT {_DOC_COLUMNS} FROM documents WHERE id = %s", (doc_id,))
            row = await cur.fetchone()
        return _doc(row) if row else None

    async def list_documents(self, source: str) -> list[DocumentRecord]:
        async with self._pool.connection() as conn:
            cur = await conn.execute(f"SELECT {_DOC_COLUMNS} FROM documents WHERE source = %s", (source,))
            return [_doc(r) for r in await cur.fetchall()]

    async def replace_document(self, doc: DocumentRecord, chunks: Sequence[ChunkRecord]) -> None:
        """Upsert the document and replace all its chunks in one transaction (readers see old or new)."""
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute(
                """
                INSERT INTO documents (id, source, source_doc_id, title, mime_type, content_sha256,
                                       acl_sha256, status, chunk_count, embedding_model, scorer_fingerprint,
                                       indexed_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, 'active', %s, %s, %s, now())
                ON CONFLICT (id) DO UPDATE SET
                    title = EXCLUDED.title, mime_type = EXCLUDED.mime_type,
                    content_sha256 = EXCLUDED.content_sha256, status = 'active',
                    chunk_count = EXCLUDED.chunk_count, embedding_model = EXCLUDED.embedding_model,
                    scorer_fingerprint = EXCLUDED.scorer_fingerprint,
                    indexed_at = now(), updated_at = now()
                """,
                (
                    doc.id,
                    doc.source,
                    doc.source_doc_id,
                    doc.title,
                    doc.mime_type,
                    doc.content_sha256,
                    doc.acl_sha256,
                    len(chunks),
                    doc.embedding_model,
                    doc.scorer_fingerprint,
                ),
            )
            await conn.execute("DELETE FROM chunks WHERE document_id = %s", (doc.id,))
            async with conn.cursor() as cur:
                await cur.executemany(
                    """
                    INSERT INTO chunks (document_id, ordinal, text, char_start, char_end, page,
                                        token_count, embedding, embedding_model, injection_score)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    [
                        (
                            doc.id,
                            c.chunk.ordinal,
                            c.chunk.text,
                            c.chunk.char_start,
                            c.chunk.char_end,
                            c.chunk.page,
                            c.chunk.token_count,
                            _vec(c.embedding),
                            c.embedding_model,
                            c.injection_score,
                        )
                        for c in chunks
                    ],
                )

    async def set_acl_hash(self, doc_id: UUID, acl_sha256: str) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                "UPDATE documents SET acl_sha256 = %s, updated_at = now() WHERE id = %s", (acl_sha256, doc_id)
            )

    async def mark_deleted(self, doc_id: UUID) -> None:
        async with self._pool.connection() as conn:
            await conn.execute("UPDATE documents SET status = 'deleted', updated_at = now() WHERE id = %s", (doc_id,))

    async def purge_chunks(self, doc_id: UUID) -> None:
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute("DELETE FROM chunks WHERE document_id = %s", (doc_id,))
            await conn.execute("UPDATE documents SET chunk_count = 0 WHERE id = %s", (doc_id,))

    # ------------------------------------------------------------------ search
    async def search_candidates(
        self,
        q: Vector,
        n: int,
        allowed: Sequence[UUID] | None,
        *,
        unfiltered: bool = False,
        exact: bool = False,
        model: str | None = None,
    ) -> list[Candidate]:
        check_filter_args(allowed, unfiltered)
        if allowed is not None and not allowed:
            return []
        qv = _vec(q)
        async with self._pool.connection() as conn, conn.transaction():
            if not self.iterative_scan:
                exact = True  # never a conditional fallback whose cost depends on forbidden data
            if not exact and allowed is not None:
                cur = await conn.execute(
                    "SELECT coalesce(sum(chunk_count), 0) FROM documents WHERE id = ANY(%s) AND status = 'active'",
                    (list(allowed),),
                    prepare=False,
                )
                row = await cur.fetchone()
                exact = int(row[0] if row else 0) <= self._exact_max
            if exact:
                return await self._exact(conn, qv, n, allowed, model)
            rows = await self._ann(conn, qv, n, allowed, model)
            if len(rows) < n:
                log.info("ann_short_result_fallback_exact", got=len(rows), wanted=n)
                return await self._exact(conn, qv, n, allowed, model)
            return rows

    async def _exact(
        self, conn: AsyncConnection[Any], qv: Any, n: int, allowed: Sequence[UUID] | None, model: str | None
    ) -> list[Candidate]:
        where, params = _filter_sql(allowed, model)
        cur = await conn.cursor(row_factory=tuple_row).execute(
            f"""
            WITH scoped AS MATERIALIZED (
                SELECT c.id, c.document_id, c.embedding
                FROM chunks c JOIN documents d ON d.id = c.document_id
                WHERE d.status = 'active' {where}
            )
            SELECT id, document_id, 1 - (embedding <=> %s) AS score
            FROM scoped ORDER BY embedding <=> %s, id LIMIT %s
            """,
            (*params, qv, qv, n),
            prepare=False,
        )
        return [Candidate(r[0], r[1], float(r[2])) for r in await cur.fetchall()]

    async def _ann(
        self, conn: AsyncConnection[Any], qv: Any, n: int, allowed: Sequence[UUID] | None, model: str | None
    ) -> list[Candidate]:
        ef = min(max(self._ef_min, 2 * n), _HNSW_EF_SEARCH_MAX)
        await conn.execute("SELECT set_config('hnsw.ef_search', %s, true)", (str(ef),))
        if self.iterative_scan:
            await conn.execute("SELECT set_config('hnsw.iterative_scan', 'strict_order', true)")
            await conn.execute("SELECT set_config('hnsw.max_scan_tuples', '20000', true)")
        where, params = _filter_sql(allowed, model)
        cur = await conn.cursor(row_factory=tuple_row).execute(
            f"""
            SELECT c.id, c.document_id, 1 - (c.embedding <=> %s) AS score
            FROM chunks c JOIN documents d ON d.id = c.document_id
            WHERE d.status = 'active' {where}
            ORDER BY c.embedding <=> %s LIMIT %s
            """,
            (qv, *params, qv, n),
            prepare=False,
        )
        return [Candidate(r[0], r[1], float(r[2])) for r in await cur.fetchall()]

    async def load_hits(self, candidates: Sequence[Candidate]) -> list[ChunkHit]:
        if not candidates:
            return []
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """
                SELECT c.id, c.document_id, d.title, c.text, c.ordinal, c.page, c.injection_score
                FROM chunks c JOIN documents d ON d.id = c.document_id
                WHERE c.id = ANY(%s) AND d.status = 'active'
                """,
                ([c.chunk_id for c in candidates],),
            )
            rows = {r[0]: r for r in await cur.fetchall()}
        hits: list[ChunkHit] = []
        for c in candidates:
            r = rows.get(c.chunk_id)
            if r is not None:
                hits.append(ChunkHit(r[0], r[1], r[2], r[3], r[4], r[5], c.score, r[6]))
        return hits

    # ------------------------------------------------------------------ audit / ACL
    async def insert_audit(self, entry: AuditEntry) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                """INSERT INTO query_audit (user_id, k, returned_doc_ids, postcheck_dropped, strategy, latency_ms,
                                            llm_provider, llm_model, llm_outcome, llm_latency_ms, quarantined,
                                            llm_endpoint_class)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (
                    entry.user_id,
                    entry.k,
                    list(entry.returned_doc_ids),
                    entry.postcheck_dropped,
                    entry.strategy,
                    entry.latency_ms,
                    entry.llm_provider,
                    entry.llm_model,
                    entry.llm_outcome,
                    entry.llm_latency_ms,
                    entry.quarantined,
                    entry.llm_endpoint_class,
                ),
            )

    async def insert_acl_event(self, event: AclEvent) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                """INSERT INTO acl_events (actor, action, subject, object, still_has_access)
                   VALUES (%s, %s, %s, %s, %s)""",
                (event.actor, event.action, event.subject, event.object, event.still_has_access),
            )

    async def list_overrides(self) -> set[RelTuple]:
        async with self._pool.connection() as conn:
            cur = await conn.execute("SELECT subject, relation, object FROM acl_overrides")
            return {RelTuple(*r) for r in await cur.fetchall()}

    async def add_override(self, t: RelTuple, actor: str) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                """INSERT INTO acl_overrides (subject, relation, object, created_by) VALUES (%s, %s, %s, %s)
                   ON CONFLICT DO NOTHING""",
                (t.user, t.relation, t.object, actor),
            )

    async def remove_overrides(self, ts: Sequence[RelTuple]) -> None:
        if not ts:
            return
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.executemany(
                "DELETE FROM acl_overrides WHERE subject = %s AND relation = %s AND object = %s",
                [(t.user, t.relation, t.object) for t in ts],
            )

    # ------------------------------------------------------------------ locks
    @asynccontextmanager
    async def lock(self, name: str, *, wait: bool = True) -> AsyncIterator[None]:
        """Transaction-scoped advisory lock: released when the transaction ends, even if the holder dies
        or the connection goes back to the pool mid-error (the pool rolls it back)."""
        async with self._pool.connection() as conn, conn.transaction():
            key = _lock_key(name)
            if wait:
                await conn.execute("SET LOCAL statement_timeout = 0")  # waiting for a lock is not a slow query
                await conn.execute("SELECT pg_advisory_xact_lock(%s)", (key,))
            else:
                row = await (await conn.execute("SELECT pg_try_advisory_xact_lock(%s)", (key,))).fetchone()
                if not row or not row[0]:
                    raise LockBusy(name)
            yield

    # ------------------------------------------------------------------ jobs
    async def create_job(
        self, kind: str, source: str, source_doc_id: str | None, key: str, *, lease_s: int = DEFAULT_JOB_LEASE_S
    ) -> UUID | None:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """
                INSERT INTO ingestion_jobs (kind, source, source_doc_id, idempotency_key)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (idempotency_key) DO UPDATE SET
                    status = 'queued', last_error = NULL, created_at = now(), started_at = NULL, finished_at = NULL
                WHERE ingestion_jobs.status NOT IN ('queued', 'running')
                   OR coalesce(ingestion_jobs.started_at, ingestion_jobs.created_at)
                      < now() - make_interval(secs => %s)
                RETURNING id
                """,
                (kind, source, source_doc_id, key, lease_s),
            )
            row = await cur.fetchone()
        return row[0] if row else None

    async def start_job(self, job_id: UUID) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                "UPDATE ingestion_jobs SET status = 'running', started_at = now() WHERE id = %s", (job_id,)
            )

    async def finish_job(self, job_id: UUID, status: str, error: str | None = None) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                """UPDATE ingestion_jobs SET status = %s, last_error = %s, attempts = attempts + 1,
                          finished_at = now() WHERE id = %s""",
                (status, error[:500] if error else None, job_id),
            )

    async def ping(self) -> None:
        async with self._pool.connection() as conn:
            await conn.execute("SELECT 1")


def _vec(v: Any) -> Any:
    from pgvector import Vector as PgVector

    return PgVector(list(map(float, v)))


def _filter_sql(allowed: Sequence[UUID] | None, model: str | None = None) -> tuple[str, tuple[Any, ...]]:
    clauses: list[str] = []
    params: list[Any] = []
    if allowed is not None:
        clauses.append("AND c.document_id = ANY(%s)")
        params.append(list(allowed))
    if model is not None:
        clauses.append("AND d.embedding_model = %s")
        params.append(model)
    return " ".join(clauses), tuple(params)


def _lock_key(name: str) -> int:
    return int.from_bytes(hashlib.blake2b(name.encode(), digest_size=8).digest(), "big", signed=True)
