"""The only module that enqueues with arq (ADR-0003). Core sees the `JobDispatcher` protocol."""

from __future__ import annotations

from typing import Any
from uuid import UUID, uuid4

from core.config import Settings


class DispatchFailed(RuntimeError):
    """arq did not accept the job. The caller marks the job row failed; the next sync retries."""


class ArqDispatcher:
    def __init__(self, pool: Any, *, owned: bool = True) -> None:
        self._pool = pool
        self._owned = owned

    @classmethod
    async def connect(cls, settings: Settings) -> ArqDispatcher:
        from arq import create_pool
        from arq.connections import RedisSettings

        return cls(await create_pool(RedisSettings.from_dsn(settings.redis_url), retry=1))

    async def upsert(self, job_id: UUID, source_doc_id: str) -> None:
        # A fresh arq id per dispatch. Reusing the row id made arq silently drop a re-dispatch while the
        # previous run's result was still kept (audit concurrency#2). ingestion_jobs is the durable dedupe.
        queued = await self._pool.enqueue_job(
            "ingest_document", str(job_id), source_doc_id, _job_id=f"upsert:{job_id}:{uuid4().hex}"
        )
        if queued is None:
            raise DispatchFailed("enqueue rejected")

    async def ping(self) -> None:
        await self._pool.ping()

    async def close(self) -> None:
        if self._owned:
            await self._pool.aclose()
