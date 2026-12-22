"""Ingestion: mirror a source's ACLs into OpenFGA and its content into the store (ARCHITECTURE §5).

The rule every step serves: **at no point may the system be more permissive than the source.**
A sync therefore runs in phases, and phase 1 never depends on content, jobs or the queue:

1. Revoke (synchronous, no parsing or embedding):
   a. principal tuple deletions (group members, folder grants, admins, active users);
   b. documents gone from the source: hide (status='deleted'), untuple, purge; earlier half-done
      deletions are finished here too;
   c. every remaining document: delete the tuples its new ACL no longer has.
2. Principal grants. Safe now: every document is already at most as open as its new ACL.
3. Per document: content (parse → chunk → embed → store) and then its grants. Inline, or as a job.

Grant writes are followed by an override re-check (`_grant`). Admin revocation writes the override
*before* deleting the tuple, so whichever of the two runs last, the revocation wins (THREAT_MODEL T2).
A sync holds a per-source lock; content jobs hold a per-document lock and read the source *after*
taking it, so an older snapshot can never write grants after a newer one revoked them.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
from dataclasses import dataclass, field
from typing import Protocol
from uuid import UUID, uuid4

from core.acl import acl_hash, apply_overrides, diff, document_tuples, principal_tuples, stale_overrides
from core.authz import AuthzClient, AuthzUnavailable
from core.chunking import chunk_text
from core.embedding import Embedder
from core.logging import get_logger
from core.parsing import UnsupportedDocument, parse
from core.sources.base import AclValidationError, DocumentSource, SourceEntry, SourceSnapshot, SourceUnavailable
from core.store import DEFAULT_JOB_LEASE_S, Store
from core.types import ChunkRecord, DocumentRecord, RelTuple, SourceDocument, document_object

log = get_logger(__name__)

_PRINCIPAL_TYPES = ("group:", "folder:", "system:")


class InjectionScorer(Protocol):
    def score(self, text: str) -> float: ...


def scorer_fingerprint(scorer: object | None) -> str:
    """A stable id for the scorer that produced a document's chunk scores.

    Stored per document and part of the 'unchanged' check, so switching scorers (e.g. setting
    INJECTION_MODEL_PATH) re-ingests already-ingested documents instead of keeping stale scores.
    Order: an explicit `fingerprint`; a combiner's `scorers` (joined); the scorer's `name`; its class.
    """
    if scorer is None:
        return "none"
    fp = getattr(scorer, "fingerprint", None)
    if isinstance(fp, str) and fp:
        return fp
    parts = getattr(scorer, "scorers", None)
    if isinstance(parts, (list, tuple)) and parts:
        return "max(" + ",".join(scorer_fingerprint(p) for p in parts) + ")"
    name = getattr(scorer, "name", None)
    if isinstance(name, str) and name:
        return name
    return f"{type(scorer).__module__}.{type(scorer).__qualname__}"


class JobDispatcher(Protocol):
    """Hands a recorded content job to a worker (worker/queue.py). Core never imports the queue library."""

    async def upsert(self, job_id: UUID, source_doc_id: str) -> None: ...


@dataclass
class SyncReport:
    upserted: list[str] = field(default_factory=list)  # content (re)ingested or queued
    acl_updated: list[str] = field(default_factory=list)  # ACL changed, content unchanged
    unchanged: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    in_flight: list[str] = field(default_factory=list)  # a content job for this exact state is already running
    failed: dict[str, str] = field(default_factory=dict)  # source_doc_id -> safe error message
    warnings: list[str] = field(default_factory=list)
    principal_writes: int = 0
    principal_deletes: int = 0
    revoked_tuples: int = 0


def safe_error(exc: BaseException) -> str:
    """Error text that can be stored and logged: our own exception messages never include document text."""
    if isinstance(exc, (UnsupportedDocument, AclValidationError, SourceUnavailable)):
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
        job_lease_s: int = DEFAULT_JOB_LEASE_S,
    ) -> None:
        self.store = store
        self.authz = authz
        self.embedder = embedder
        self.scorer = scorer
        self.chunk_target = chunk_target_tokens
        self.chunk_overlap = chunk_overlap_tokens
        self.job_lease_s = job_lease_s

    @property
    def scorer_fp(self) -> str:
        return scorer_fingerprint(self.scorer)

    # ================================================================ full sync
    async def sync(self, source: DocumentSource, dispatcher: JobDispatcher | None = None) -> SyncReport:
        """Bring the store and OpenFGA in line with the source. Raises LockBusy if a sync of the same
        source is running, AclValidationError/SourceUnavailable (changing nothing) if the source is unusable."""
        async with self.store.lock(f"sync:{source.name}", wait=False):
            snap = await asyncio.to_thread(source.snapshot)
            report = SyncReport(warnings=list(snap.warnings))
            await self._sync(source, snap, report, dispatcher)
            log.info(
                "sync_finished",
                source=source.name,
                upserted=len(report.upserted),
                acl_updated=len(report.acl_updated),
                deleted=len(report.deleted),
                failed=len(report.failed),
                in_flight=len(report.in_flight),
                warnings=len(report.warnings),
                revoked_tuples=report.revoked_tuples,
            )
            return report

    async def _sync(
        self, source: DocumentSource, snap: SourceSnapshot, report: SyncReport, dispatcher: JobDispatcher | None
    ) -> None:
        overrides = await self.store.list_overrides()
        existing = {d.source_doc_id: d for d in await self.store.list_documents(source.name)}

        # ---- phase 1a: principal revocations
        p_raw = principal_tuples(snap.principals)
        p_current: set[RelTuple] = set()
        for prefix in _PRINCIPAL_TYPES:
            p_current |= await self.authz.read_tuples(prefix)
        p_diff = diff(p_current, apply_overrides(p_raw, overrides))
        await self.authz.write(deletes=sorted(p_diff.to_delete))
        report.principal_deletes = len(p_diff.to_delete)

        # ---- phase 1b: documents gone from the source (and any earlier half-finished deletion)
        for source_doc_id, gone in existing.items():
            if source_doc_id in snap.entries:
                continue
            try:
                was_active = gone.status == "active"
                await self._remove(gone)
                if was_active:
                    report.deleted.append(source_doc_id)
            except AuthzUnavailable:
                raise
            except Exception as exc:
                report.failed[source_doc_id] = safe_error(exc)

        # ---- phase 1c: document revocations (no content needed)
        pending_grants: dict[str, frozenset[RelTuple]] = {}
        narrowed: set[str] = set()
        for source_doc_id, entry in snap.entries.items():
            rec = existing.get(source_doc_id)
            if rec is None or rec.status != "active":
                continue
            async with self.store.lock(_doc_lock(source.name, source_doc_id)):
                desired = apply_overrides(document_tuples(rec.id, entry.acl), overrides)
                current = await self.authz.read_tuples(document_object(rec.id))
                d = diff(current, desired)
                await self.authz.write(deletes=sorted(d.to_delete))
                report.revoked_tuples += len(d.to_delete)
                pending_grants[source_doc_id] = d.to_write
                if d.to_delete:
                    narrowed.add(source_doc_id)

        # ---- phase 2: principal grants
        await self._grant(sorted(p_diff.to_write))
        report.principal_writes = len(p_diff.to_write)
        principal_objects = {t.object for t in overrides if t.object.startswith(_PRINCIPAL_TYPES)}
        await self.store.remove_overrides(sorted(stale_overrides(p_raw, overrides, principal_objects)))

        # ---- phase 3: content and document grants
        for source_doc_id, entry in snap.entries.items():
            rec = existing.get(source_doc_id)
            try:
                doc = await asyncio.to_thread(source.fetch, entry)
                content_sha = hashlib.sha256(doc.data).hexdigest()
                if (
                    rec is not None
                    and rec.status == "active"
                    and rec.content_sha256 == content_sha
                    and rec.title == doc.title  # the manifest can rename a document without touching it
                    and rec.embedding_model == self.embedder.model_name
                    and rec.scorer_fingerprint == self.scorer_fp  # "" (pre-0003 rows) => rescored once
                ):
                    grants = pending_grants.get(source_doc_id, frozenset())
                    if grants or source_doc_id in narrowed:
                        async with self.store.lock(_doc_lock(source.name, source_doc_id)):
                            await self._grant(sorted(grants))
                            await self._finish_acl(rec.id, entry, overrides)
                        report.acl_updated.append(source_doc_id)
                    else:
                        report.unchanged.append(source_doc_id)
                    continue

                key = f"upsert:{source.name}:{source_doc_id}:{content_sha}:{self.embedder.model_name}:{self.scorer_fp}"
                job_id = await self.store.create_job(
                    "upsert", source.name, source_doc_id, key, lease_s=self.job_lease_s
                )
                if job_id is None:
                    report.in_flight.append(source_doc_id)
                    continue
                if dispatcher is None:
                    await self.run_upsert_job(job_id, source, source_doc_id, snap=snap)
                else:
                    try:
                        await dispatcher.upsert(job_id, source_doc_id)
                    except BaseException as exc:
                        await self.store.finish_job(job_id, "failed", f"dispatch: {safe_error(exc)}")
                        raise
                report.upserted.append(source_doc_id)
            except AuthzUnavailable:
                raise
            except Exception as exc:
                report.failed[source_doc_id] = safe_error(exc)
                log.warning("ingest_failed", source_doc_id=source_doc_id, error=safe_error(exc))

    # ================================================================ jobs
    async def run_upsert_job(
        self, job_id: UUID, source: DocumentSource, source_doc_id: str, *, snap: SourceSnapshot | None = None
    ) -> None:
        """Run one content job. The row always leaves 'queued'/'running', even on cancellation."""
        await self.store.start_job(job_id)
        try:
            await self.ingest_from_source(source, source_doc_id, snap=snap)
        except BaseException as exc:
            with contextlib.suppress(Exception):  # the original error matters more; the lease reclaims the row
                await self.store.finish_job(job_id, "failed", safe_error(exc))
            raise
        await self.store.finish_job(job_id, "succeeded")

    async def ingest_from_source(
        self, source: DocumentSource, source_doc_id: str, *, snap: SourceSnapshot | None = None
    ) -> UUID | None:
        """Ingest the *current* state of one document. The source is read under the document lock, so a
        job can never apply an ACL older than one a concurrent sync already applied."""
        async with self.store.lock(_doc_lock(source.name, source_doc_id)):
            if snap is None:  # a worker job: read the source only once we hold the lock
                snap = await asyncio.to_thread(source.snapshot)
            entry = snap.entries.get(source_doc_id)
            if entry is None:
                return None  # gone from the source: the next sync's phase 1b removes it
            doc = await asyncio.to_thread(source.fetch, entry)
            doc_id = await self.ingest_document(doc)
            # The source may have changed while we embedded, and a sync that started meanwhile may not have
            # seen this document yet. Re-read and apply the latest ACL before releasing the lock.
            latest = (await asyncio.to_thread(source.snapshot)).entries.get(source_doc_id)
            rec = await self.store.get_document(source.name, source_doc_id)
            if latest is None and rec is not None:
                await self._remove_locked(rec)
            elif latest is not None and latest.acl != entry.acl:
                await self.apply_acl(doc_id, latest)
            return doc_id

    async def apply_acl(self, doc_id: UUID, entry: SourceEntry) -> None:
        """Make one document's tuples match `entry`'s ACL: deletes, then grants. Callers hold its lock."""
        overrides = await self.store.list_overrides()
        desired = apply_overrides(document_tuples(doc_id, entry.acl), overrides)
        d = diff(await self.authz.read_tuples(document_object(doc_id)), desired)
        await self.authz.write(deletes=sorted(d.to_delete))
        await self._grant(sorted(d.to_write))
        await self._finish_acl(doc_id, entry, overrides)

    # ================================================================ one document
    async def ingest_document(self, doc: SourceDocument) -> UUID:
        """Revoke → compute → content → grant for one document. Callers hold its lock (or are tests)."""
        existing = await self.store.get_document(doc.ref.source, doc.ref.source_doc_id)
        doc_id = existing.id if existing else uuid4()
        obj = document_object(doc_id)

        # 1. revocations first, before anything that can fail on content (parse, embed)
        overrides = await self.store.list_overrides()
        desired = apply_overrides(document_tuples(doc_id, doc.acl), overrides)
        current = await self.authz.read_tuples(obj) if existing else set()
        d = diff(current, desired)
        await self.authz.write(deletes=sorted(d.to_delete))

        # 2. compute
        records = await self._embed(doc)

        # 3. content (one transaction)
        await self.store.replace_document(
            DocumentRecord(
                id=doc_id,
                source=doc.ref.source,
                source_doc_id=doc.ref.source_doc_id,
                title=doc.title,
                mime_type=doc.mime_type,
                content_sha256=hashlib.sha256(doc.data).hexdigest(),
                acl_sha256=existing.acl_sha256 if existing else "",
                embedding_model=self.embedder.model_name,
                scorer_fingerprint=self.scorer_fp,
            ),
            records,
        )
        # 4. grants last
        await self._grant(sorted(d.to_write))
        await self._finish_acl(doc_id, SourceEntry(ref=doc.ref, acl=doc.acl), overrides)
        log.info(
            "document_ingested",
            document_id=str(doc_id),
            chunks=len(records),
            tuple_writes=len(d.to_write),
            tuple_deletes=len(d.to_delete),
        )
        return doc_id

    async def _embed(self, doc: SourceDocument) -> list[ChunkRecord]:
        def compute() -> tuple[list[ChunkRecord], None]:
            parsed = parse(doc.data, doc.mime_type)
            chunks = chunk_text(parsed, self.chunk_target, self.chunk_overlap)
            vectors = self.embedder.embed_documents([c.text for c in chunks]) if chunks else []
            return [
                ChunkRecord(
                    chunk=c,
                    embedding=[float(x) for x in v],
                    embedding_model=self.embedder.model_name,
                    injection_score=self.scorer.score(c.text) if self.scorer else None,
                )
                for c, v in zip(chunks, vectors, strict=True)
            ], None

        # CPU-bound work off the event loop: parsing a hostile PDF must not stall queries (audit sources-parsing#4).
        records, _ = await asyncio.to_thread(compute)
        return records

    async def _grant(self, writes: list[RelTuple]) -> None:
        """Write grants, then drop any an admin revoked meanwhile (the override is written before the revoke)."""
        if not writes:
            return
        await self.authz.write(writes=writes)
        overrides = await self.store.list_overrides()
        undo = [t for t in writes if t in overrides]
        if undo:
            log.info("grant_undone_by_override", tuples=len(undo))
            await self.authz.write(deletes=undo)

    async def _finish_acl(self, doc_id: UUID, entry: SourceEntry, overrides: set[RelTuple]) -> None:
        raw = document_tuples(doc_id, entry.acl)
        await self.store.set_acl_hash(doc_id, acl_hash(apply_overrides(raw, overrides)))
        await self.store.remove_overrides(sorted(stale_overrides(raw, overrides, {document_object(doc_id)})))

    async def _remove(self, rec: DocumentRecord) -> None:
        async with self.store.lock(_doc_lock(rec.source, rec.source_doc_id)):
            await self._remove_locked(rec)

    async def _remove_locked(self, rec: DocumentRecord) -> None:
        """Hide → untuple → purge. Idempotent, so a half-finished removal is completed by the next sync."""
        if rec.status == "active":
            await self.store.mark_deleted(rec.id)  # retrieval excludes it from here on
        current = await self.authz.read_tuples(document_object(rec.id))
        if current:
            await self.authz.write(deletes=sorted(current))
        if rec.chunk_count or rec.status == "active":
            await self.store.purge_chunks(rec.id)
        log.info("document_removed", document_id=str(rec.id))

    async def delete_document(self, source: str, source_doc_id: str) -> None:
        rec = await self.store.get_document(source, source_doc_id)
        if rec is not None:
            await self._remove(rec)


def _doc_lock(source: str, source_doc_id: str) -> str:
    """Per-document lock name, keyed by source path so it exists before the document has an id."""
    return f"doc:{source}:{source_doc_id}"
