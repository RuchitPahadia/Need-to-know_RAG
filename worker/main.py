"""arq worker: `uv run arq worker.main.WorkerSettings` (or `nkrag worker`).

Retries: 3 tries with exponential backoff (5 s, 10 s, 20 s), the same policy as Drive_Orchestrator's
BullMQ queue (docs/REUSE.md §2.3). After the last try the job row is marked 'dead'.
"""

from __future__ import annotations

from contextlib import AsyncExitStack
from typing import Any
from uuid import UUID

from arq import Retry
from arq.connections import RedisSettings
from arq.worker import func

from core.config import get_settings
from core.ingest import safe_error
from core.logging import configure_logging, get_logger
from core.services import Services, open_services
from core.sources.local import LocalFolderSource
from core.types import SourceDocumentRef
from worker.queue import ArqDispatcher

MAX_TRIES = 3
BASE_DELAY_S = 5
log = get_logger(__name__)


async def startup(ctx: dict[str, Any]) -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    stack = AsyncExitStack()
    ctx["stack"] = stack
    ctx["services"] = await stack.enter_async_context(open_services(settings))
    ctx["source"] = LocalFolderSource(settings.local_source_root)
    ctx["dispatcher"] = ArqDispatcher(ctx["redis"])


async def shutdown(ctx: dict[str, Any]) -> None:
    await ctx["stack"].aclose()


async def _with_retry(ctx: dict[str, Any], job_id: str, run: Any) -> None:
    services: Services = ctx["services"]
    try:
        await run()
    except Exception as exc:
        attempt = int(ctx.get("job_try", 1))
        if attempt < MAX_TRIES:
            delay = BASE_DELAY_S * 2 ** (attempt - 1)
            log.warning("job_retry", job_id=job_id, attempt=attempt, delay_s=delay, error=safe_error(exc))
            raise Retry(defer=delay) from exc
        await services.store.finish_job(UUID(job_id), "dead", safe_error(exc))
        log.error("job_dead", job_id=job_id, error=safe_error(exc))


async def ingest_document(ctx: dict[str, Any], job_id: str, source_doc_id: str) -> None:
    services: Services = ctx["services"]
    source: LocalFolderSource = ctx["source"]

    async def run() -> None:
        doc = source.fetch(SourceDocumentRef(source=source.name, source_doc_id=source_doc_id))
        await services.ingest.run_upsert_job(UUID(job_id), doc)

    await _with_retry(ctx, job_id, run)


async def delete_document(ctx: dict[str, Any], job_id: str, source_doc_id: str) -> None:
    services: Services = ctx["services"]

    async def run() -> None:
        await services.ingest.run_delete_job(UUID(job_id), "local", source_doc_id)

    await _with_retry(ctx, job_id, run)


async def sync_source(ctx: dict[str, Any]) -> dict[str, int]:
    services: Services = ctx["services"]
    report = await services.ingest.sync(ctx["source"], ctx["dispatcher"])
    return {"upserted": len(report.upserted), "deleted": len(report.deleted), "failed": len(report.failed)}


class WorkerSettings:
    functions = [  # noqa: RUF012 (arq reads these class attributes)
        func(ingest_document, max_tries=MAX_TRIES),
        func(delete_document, max_tries=MAX_TRIES),
        func(sync_source, max_tries=1),
    ]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
    max_jobs = 2  # embedding is CPU-bound
    keep_result = 3600
