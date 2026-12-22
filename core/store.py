"""Persistence for documents, chunks (vectors), jobs, audit and ACL overrides.

`search_candidates` returns ids and scores only; text is loaded afterwards for authorized hits, so
not even the post-filter path reads restricted text into memory (ARCHITECTURE §6.2).
A filtered search requires an allowed set; an unfiltered one requires `unfiltered=True` (THREAT_MODEL T12).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, replace
from typing import Protocol
from uuid import UUID

import numpy as np

from core.embedding import Vector
from core.types import Candidate, ChunkHit, ChunkRecord, DocumentRecord, RelTuple


@dataclass(frozen=True)
class AuditEntry:
    user_id: str
    k: int
    returned_doc_ids: tuple[UUID, ...]
    postcheck_dropped: int
    strategy: str
    latency_ms: int
    # Audit v2 (migration 0004). Metadata about the model call only: never content (T3/T6, plan D18).
    llm_provider: str | None = None
    llm_model: str | None = None
    llm_outcome: str | None = None  # ok|refused|ungrounded|invalid_output|truncated|unavailable|no_sources|quarantined
    llm_latency_ms: int | None = None  # None when the model was not called
    quarantined: int = 0  # hits withheld by quarantine (all from documents the user may read)
    llm_endpoint_class: str = "none"  # none|loopback|remote


@dataclass(frozen=True)
class AclEvent:
    actor: str
    action: str
    subject: str
    object: str
    still_has_access: bool | None  # None: unknown (the follow-up check failed) or not applicable


class LockBusy(Exception):
    """A named lock is held by someone else (e.g. another sync of the same source is running)."""


DEFAULT_JOB_LEASE_S = 900


class Store(Protocol):
    # documents
    async def get_document(self, source: str, source_doc_id: str) -> DocumentRecord | None: ...
    async def get_document_by_id(self, doc_id: UUID) -> DocumentRecord | None: ...
    async def list_documents(self, source: str) -> list[DocumentRecord]: ...
    async def replace_document(self, doc: DocumentRecord, chunks: Sequence[ChunkRecord]) -> None: ...
    async def set_acl_hash(self, doc_id: UUID, acl_sha256: str) -> None: ...
    async def mark_deleted(self, doc_id: UUID) -> None: ...
    async def purge_chunks(self, doc_id: UUID) -> None: ...

    # search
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
        """Nearest chunks among active documents (and, if given, embedded with `model`)."""
        ...

    async def load_hits(self, candidates: Sequence[Candidate]) -> list[ChunkHit]: ...

    # audit / ACL bookkeeping
    async def insert_audit(self, entry: AuditEntry) -> None: ...
    async def insert_acl_event(self, event: AclEvent) -> None: ...
    async def list_overrides(self) -> set[RelTuple]: ...
    async def add_override(self, t: RelTuple, actor: str) -> None: ...
    async def remove_overrides(self, ts: Sequence[RelTuple]) -> None: ...

    # locks
    def lock(self, name: str, *, wait: bool = True) -> AbstractAsyncContextManager[None]:
        """Mutual exclusion across processes. wait=False raises LockBusy instead of waiting."""
        ...

    # jobs
    async def create_job(
        self, kind: str, source: str, source_doc_id: str | None, key: str, *, lease_s: int = DEFAULT_JOB_LEASE_S
    ) -> UUID | None:
        """Record a job. Returns None if an identical job (same idempotency key) is queued or running and
        younger than `lease_s`; an older one is presumed lost (crash, dropped enqueue) and is reclaimed."""
        ...

    async def start_job(self, job_id: UUID) -> None: ...

    async def finish_job(self, job_id: UUID, status: str, error: str | None = None) -> None: ...

    async def ping(self) -> None: ...


def check_filter_args(allowed: Sequence[UUID] | None, unfiltered: bool) -> None:
    if allowed is None and not unfiltered:
        raise ValueError("search without an allowed set requires unfiltered=True (THREAT_MODEL T12)")
    if allowed is not None and unfiltered:
        raise ValueError("pass either an allowed set or unfiltered=True, not both")


class MemoryStore:
    """In-memory Store for unit tests. Search is exact cosine similarity."""

    def __init__(self) -> None:
        self.docs: dict[UUID, DocumentRecord] = {}
        self.chunks: dict[UUID, list[tuple[UUID, ChunkRecord]]] = {}
        self.audit: list[AuditEntry] = []
        self.acl_events: list[AclEvent] = []
        self.overrides: dict[RelTuple, str] = {}
        self.jobs: dict[str, tuple[UUID, str, float]] = {}
        self.clock: Callable[[], float] = time.monotonic
        self._locks: dict[str, asyncio.Lock] = {}
        self._next = 0

    def _uuid(self) -> UUID:
        self._next += 1
        return UUID(int=self._next)

    async def get_document(self, source: str, source_doc_id: str) -> DocumentRecord | None:
        return next((d for d in self.docs.values() if d.source == source and d.source_doc_id == source_doc_id), None)

    async def get_document_by_id(self, doc_id: UUID) -> DocumentRecord | None:
        return self.docs.get(doc_id)

    async def list_documents(self, source: str) -> list[DocumentRecord]:
        return [d for d in self.docs.values() if d.source == source]

    async def replace_document(self, doc: DocumentRecord, chunks: Sequence[ChunkRecord]) -> None:
        self.docs[doc.id] = replace(doc, status="active", chunk_count=len(chunks))
        self.chunks[doc.id] = [(self._uuid(), c) for c in chunks]

    async def set_acl_hash(self, doc_id: UUID, acl_sha256: str) -> None:
        self.docs[doc_id] = replace(self.docs[doc_id], acl_sha256=acl_sha256)

    async def mark_deleted(self, doc_id: UUID) -> None:
        if doc_id in self.docs:
            self.docs[doc_id] = replace(self.docs[doc_id], status="deleted")

    async def purge_chunks(self, doc_id: UUID) -> None:
        self.chunks.pop(doc_id, None)
        if doc_id in self.docs:
            self.docs[doc_id] = replace(self.docs[doc_id], chunk_count=0)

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
        allowed_set = None if allowed is None else set(allowed)
        scored: list[Candidate] = []
        for doc_id, rows in self.chunks.items():
            if self.docs[doc_id].status != "active":
                continue
            if model is not None and self.docs[doc_id].embedding_model != model:
                continue
            if allowed_set is not None and doc_id not in allowed_set:
                continue
            for chunk_id, rec in rows:
                score = float(np.dot(q, np.asarray(rec.embedding, dtype=np.float32)))
                scored.append(Candidate(chunk_id, doc_id, score))
        scored.sort(key=lambda c: (-c.score, str(c.chunk_id)))
        return scored[:n]

    async def load_hits(self, candidates: Sequence[Candidate]) -> list[ChunkHit]:
        hits: list[ChunkHit] = []
        for c in candidates:
            doc = self.docs[c.document_id]
            if doc.status != "active":
                continue
            for chunk_id, rec in self.chunks.get(c.document_id, []):
                if chunk_id == c.chunk_id:
                    hits.append(
                        ChunkHit(
                            chunk_id=chunk_id,
                            document_id=doc.id,
                            title=doc.title,
                            text=rec.chunk.text,
                            ordinal=rec.chunk.ordinal,
                            page=rec.chunk.page,
                            score=c.score,
                            injection_score=rec.injection_score,
                        )
                    )
        return hits

    async def insert_audit(self, entry: AuditEntry) -> None:
        self.audit.append(entry)

    async def insert_acl_event(self, event: AclEvent) -> None:
        self.acl_events.append(event)

    async def list_overrides(self) -> set[RelTuple]:
        return set(self.overrides)

    async def add_override(self, t: RelTuple, actor: str) -> None:
        self.overrides.setdefault(t, actor)

    async def remove_overrides(self, ts: Sequence[RelTuple]) -> None:
        for t in ts:
            self.overrides.pop(t, None)

    @asynccontextmanager
    async def lock(self, name: str, *, wait: bool = True) -> AsyncIterator[None]:
        lk = self._locks.setdefault(name, asyncio.Lock())
        if not wait and lk.locked():
            raise LockBusy(name)
        async with lk:
            yield

    async def create_job(
        self, kind: str, source: str, source_doc_id: str | None, key: str, *, lease_s: int = DEFAULT_JOB_LEASE_S
    ) -> UUID | None:
        now = self.clock()
        if key in self.jobs:
            job_id, status, since = self.jobs[key]
            if status in ("queued", "running") and now - since < lease_s:
                return None  # an identical job is in flight and its lease is live
            self.jobs[key] = (job_id, "queued", now)  # same row reused, as in PgStore
            return job_id
        job_id = self._uuid()
        self.jobs[key] = (job_id, "queued", now)
        return job_id

    def job_status(self, job_id: UUID) -> str | None:
        return next((s for jid, s, _ in self.jobs.values() if jid == job_id), None)

    async def _set_job(self, job_id: UUID, status: str) -> None:
        for key, (jid, _, _) in self.jobs.items():
            if jid == job_id:
                self.jobs[key] = (jid, status, self.clock())

    async def start_job(self, job_id: UUID) -> None:
        await self._set_job(job_id, "running")

    async def finish_job(self, job_id: UUID, status: str, error: str | None = None) -> None:
        await self._set_job(job_id, status)

    async def ping(self) -> None:
        return None
