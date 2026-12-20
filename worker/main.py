"""arq worker: `nkrag worker` (or `uv run arq worker.main.WorkerSettings` on Linux/macOS).

Retries: 3 tries with exponential backoff (5 s, 10 s, 20 s), the same policy as Drive_Orchestrator's
BullMQ queue (docs/REUSE.md §2.3). After the last try the job row is marked 'dead'.

A job carries only (job_id, source_doc_id). It reads the document *and its ACL* from the source under
the document lock (core/ingest.py), so a job that waited in the queue never applies a stale ACL.
"""

from __future__ import annotations

import logging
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

MAX_TRIES = 3
BASE_DELAY_S = 5
JOB_TIMEOUT_S = 600  # below the job lease (900 s): a timed-out job is never still running when reclaimed
log = get_logger(__name__)


async def startup(ctx: dict[str, Any]) -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    logging.getLogger("arq").setLevel(logging.WARNING)  # arq logs job arguments at INFO
    stack = AsyncExitStack()
    ctx["stack"] = stack
    ctx["services"] = await stack.enter_async_context(open_services(settings, need_llm=False))
    ctx["source"] = LocalFolderSource(settings.local_source_root, max_document_bytes=settings.max_document_bytes)


async def shutdown(ctx: dict[str, Any]) -> None:
    await ctx["stack"].aclose()


async def ingest_document(ctx: dict[str, Any], job_id: str, source_doc_id: str) -> None:
    services: Services = ctx["services"]
    try:
        await services.ingest.run_upsert_job(UUID(job_id), ctx["source"], source_doc_id)
    except Exception as exc:
        attempt = int(ctx.get("job_try", 1))
        if attempt < MAX_TRIES:
            delay = BASE_DELAY_S * 2 ** (attempt - 1)
            log.warning("job_retry", job_id=job_id, attempt=attempt, delay_s=delay, error=safe_error(exc))
            raise Retry(defer=delay) from None  # `from None`: arq logs the cause chain
        await services.store.finish_job(UUID(job_id), "dead", safe_error(exc))
        log.error("job_dead", job_id=job_id, error=safe_error(exc))


class WorkerSettings:
    functions = [func(ingest_document, max_tries=MAX_TRIES, timeout=JOB_TIMEOUT_S)]  # noqa: RUF012
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
    max_jobs = 2  # embedding is CPU-bound
    keep_result = 3600
