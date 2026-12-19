"""Ingestion: parse → chunk → embed → store, and mirror ACLs into OpenFGA (ARCHITECTURE §5).

Ordering rules (each has a test in tests/unit/test_ingest.py):
1. All computation (parse, chunk, embed) happens before any write.
2. Tuple deletions (revocations) are written first, content second, grants last. A crash at any point
   leaves the system no more permissive than the source.
3. A new document's chunks exist before any tuple does, so they are invisible until grants land.
4. Deletion flips status to 'deleted' first (retrieval filters on it), then removes tuples, then chunks.
"""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass, field
from typing import Protocol
from uuid import UUID, uuid4

from core.acl import (
    acl_hash,
    apply_overrides,
    diff,
    document_tuples,
    principal_tuples,
    stale_overrides,
)
from core.authz import AuthzClient
from core.chunking import chunk_text
from core.embedding import Embedder
from core.logging import get_logger
from core.parsing import UnsupportedDocument, parse
from core.sources.base import AclValidationError, DocumentSource
from core.store import Store
from core.types import ChunkRecord, DocumentRecord, RelTuple, SourceDocument, document_object

log = get_logger(__name__)

_PRINCIPAL_TYPES = ("group:", "folder:", "system:")


class InjectionScorer(Protocol):
    def score(self, text: str) -> float: ...


class JobDispatcher(Protocol):
    """Hands a recorded job to a worker (worker/queue.py). Core never imports the queue library."""

    async def upsert(self, job_id: UUID, source_doc_id: str) -> None: ...

    async def delete(self, job_id: UUID, source_doc_id: str) -> None: ...


@dataclass
class SyncReport:
    upserted: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)  # source_doc_id -> safe error message
    principal_writes: int = 0
    principal_deletes: int = 0


def safe_error(exc: BaseException) -> str:
    """Error text that can be stored and logged: our own exception messages never include document text."""
    if isinstance(exc, (UnsupportedDocument, AclValidationError)):
        return f"{type(exc).__name__}: {exc}"
    return type(exc).__name__


class IngestService:
    def __init__(
        self,
        store: Store,
        authz: AuthzClient,
        embedder: Embedder,
        scorer: InjectionScorer | None = None,
        *,
        chunk_target_tokens: int = 350,
        chunk_overlap_tokens: int = 50,
    ) -> None:
        self.store = store
        self.authz = authz
        self.embedder = embedder
        self.scorer = scorer
        self.chunk_target = chunk_target_tokens
        self.chunk_overlap = chunk_overlap_tokens

    # ---------------------------------------------------------------- principals
    async def sync_principals(self, source: DocumentSource) -> tuple[int, int]:
        raw = principal_tuples(source.principals())
        overrides = await self.store.list_overrides()
        desired = apply_overrides(raw, overrides)
        current: set[RelTuple] = set()
        for t in _PRINCIPAL_TYPES:
            current |= await self.authz.read_tuples(t)
        d = diff(current, desired)
        await self.authz.write(deletes=sorted(d.to_delete))  # revocations first
        await self.authz.write(writes=sorted(d.to_write))
        objects = {t.object for t in overrides if t.object.startswith(_PRINCIPAL_TYPES)}
        await self.store.remove_overrides(sorted(stale_overrides(raw, overrides, objects)))
        log.info("principals_synced", writes=len(d.to_write), deletes=len(d.to_delete))
        return len(d.to_write), len(d.to_delete)

    # ---------------------------------------------------------------- full sync
    async def sync(self, source: DocumentSource, dispatcher: JobDispatcher | None = None) -> SyncReport:
        report = SyncReport()
        report.principal_writes, report.principal_deletes = await self.sync_principals(source)
        existing = {d.source_doc_id: d for d in await self.store.list_documents(source.name)}
        overrides = await self.store.list_overrides()
        seen: set[str] = set()

        for ref in source.list_documents():
            seen.add(ref.source_doc_id)
            try:
                doc = source.fetch(ref)
                current = existing.get(ref.source_doc_id)
                content_sha = hashlib.sha256(doc.data).hexdigest()
                if current is not None and current.status == "active" and current.content_sha256 == content_sha:
                    desired = apply_overrides(document_tuples(current.id, doc.acl), overrides)
                    if current.acl_sha256 == acl_hash(desired):
                        report.unchanged.append(ref.source_doc_id)
                        continue
                acl_fp = acl_hash(document_tuples(UUID(int=0), doc.acl))  # stable across processes
                key = f"upsert:{source.name}:{ref.source_doc_id}:{content_sha}:{acl_fp}"
                job_id = await self.store.create_job("upsert", source.name, ref.source_doc_id, key)
                if job_id is None:
                    continue  # identical job already in flight
                if dispatcher is not None:
                    await dispatcher.upsert(job_id, ref.source_doc_id)
                else:
                    await self.run_upsert_job(job_id, doc)
                report.upserted.append(ref.source_doc_id)
            except Exception as exc:
                report.failed[ref.source_doc_id] = safe_error(exc)
                log.warning("ingest_failed", source_doc_id=ref.source_doc_id, error=safe_error(exc))

        for source_doc_id, rec in existing.items():
            if source_doc_id in seen or rec.status != "active":
                continue
            key = f"delete:{source.name}:{source_doc_id}:{rec.id}"
            job_id = await self.store.create_job("delete", source.name, source_doc_id, key)
            if job_id is None:
                continue
            if dispatcher is not None:
                await dispatcher.delete(job_id, source_doc_id)
            else:
                await self.run_delete_job(job_id, source.name, source_doc_id)
            report.deleted.append(source_doc_id)
        return report

    # ---------------------------------------------------------------- jobs
    async def run_upsert_job(self, job_id: UUID, doc: SourceDocument) -> None:
        try:
            await self.ingest_document(doc)
        except Exception as exc:
            await self.store.finish_job(job_id, "failed", safe_error(exc))
            raise
        await self.store.finish_job(job_id, "succeeded")

    async def run_delete_job(self, job_id: UUID, source: str, source_doc_id: str) -> None:
        try:
            await self.delete_document(source, source_doc_id)
        except Exception as exc:
            await self.store.finish_job(job_id, "failed", safe_error(exc))
            raise
        await self.store.finish_job(job_id, "succeeded")

    # ---------------------------------------------------------------- one document
    async def ingest_document(self, doc: SourceDocument) -> UUID:
        existing = await self.store.get_document(doc.ref.source, doc.ref.source_doc_id)
        doc_id = existing.id if existing else uuid4()
        content_sha = hashlib.sha256(doc.data).hexdigest()
        content_changed = existing is None or existing.status != "active" or existing.content_sha256 != content_sha

        overrides = await self.store.list_overrides()
        raw = document_tuples(doc_id, doc.acl)
        desired = apply_overrides(raw, overrides)

        # 1. compute everything before writing anything
        records: list[ChunkRecord] = []
        if content_changed:
            records = await self._embed(doc)

        current = await self.authz.read_tuples(document_object(doc_id)) if existing else set()
        d = diff(current, desired)

        # 2. revocations first
        await self.authz.write(deletes=sorted(d.to_delete))
        # 3. content (one transaction)
        if content_changed:
            await self.store.replace_document(
                DocumentRecord(
                    id=doc_id,
                    source=doc.ref.source,
                    source_doc_id=doc.ref.source_doc_id,
                    title=doc.title,
                    mime_type=doc.mime_type,
                    content_sha256=content_sha,
                    acl_sha256=existing.acl_sha256 if existing else "",
                ),
                records,
            )
        # 4. grants last
        await self.authz.write(writes=sorted(d.to_write))
        await self.store.set_acl_hash(doc_id, acl_hash(desired))
        await self.store.remove_overrides(sorted(stale_overrides(raw, overrides, {document_object(doc_id)})))
        log.info(
            "document_ingested",
            document_id=str(doc_id),
            chunks=len(records) if content_changed else None,
            tuple_writes=len(d.to_write),
            tuple_deletes=len(d.to_delete),
        )
        return doc_id

    async def _embed(self, doc: SourceDocument) -> list[ChunkRecord]:
        parsed = parse(doc.data, doc.mime_type)
        chunks = chunk_text(parsed, self.chunk_target, self.chunk_overlap)
        vectors = await asyncio.to_thread(self.embedder.embed_documents, [c.text for c in chunks])
        return [
            ChunkRecord(
                chunk=c,
                embedding=[float(x) for x in v],
                embedding_model=self.embedder.model_name,
                injection_score=self.scorer.score(c.text) if self.scorer else None,
            )
            for c, v in zip(chunks, vectors, strict=True)
        ]

    async def delete_document(self, source: str, source_doc_id: str) -> None:
        rec = await self.store.get_document(source, source_doc_id)
        if rec is None:
            return
        await self.store.mark_deleted(rec.id)  # retrieval excludes it from here on
        current = await self.authz.read_tuples(document_object(rec.id))
        await self.authz.write(deletes=sorted(current))
        await self.store.purge_chunks(rec.id)
        log.info("document_deleted", document_id=str(rec.id))
