"""The only module that enqueues with arq (ADR-0003). Core sees the `JobDispatcher` protocol."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from core.config import Settings


class ArqDispatcher:
    def __init__(self, pool: Any) -> None:
        self._pool = pool

    @classmethod
    async def connect(cls, settings: Settings) -> ArqDispatcher:
        from arq import create_pool
        from arq.connections import RedisSettings

        return cls(await create_pool(RedisSettings.from_dsn(settings.redis_url)))

    async def upsert(self, job_id: UUID, source_doc_id: str) -> None:
        # _job_id dedupes re-deliveries in Redis; ingestion_jobs.idempotency_key is the durable guard.
        await self._pool.enqueue_job("ingest_document", str(job_id), source_doc_id, _job_id=f"upsert:{job_id}")

    async def delete(self, job_id: UUID, source_doc_id: str) -> None:
        await self._pool.enqueue_job("delete_document", str(job_id), source_doc_id, _job_id=f"delete:{job_id}")

    async def sync(self) -> None:
        await self._pool.enqueue_job("sync_source")

    async def close(self) -> None:
        await self._pool.aclose()
