"""Ingestion ordering, idempotency and job lifecycle (ARCHITECTURE §5; audit package 1).

The rule under test: at no point may the system be more permissive than the source. Several tests
check that at *every intermediate state*, not only at the end (`WatchingAuthz`).
"""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from core.authz import InMemoryAuthz
from core.config import Settings
from core.revocation import RevocationService
from core.services import Services
from core.sources.base import SourceSnapshot
from core.sources.local import LocalFolderSource
from core.store import LockBusy, MemoryStore
from core.types import ChunkRecord, DocumentRecord, RelTuple, document_object
from tests.conftest import SAMPLE, memory_services

ROADMAP_VIEWERS = 'engineering/roadmap-2027.md: { viewers: ["group:engineering"] }'


class RecordingAuthz(InMemoryAuthz):
    def __init__(self, log: list[str]) -> None:
        super().__init__()
        self.log = log

    async def write(self, *, writes: Sequence[RelTuple] = (), deletes: Sequence[RelTuple] = ()) -> None:
        if deletes:
            self.log.append("authz.delete")
        if writes:
            self.log.append("authz.write")
        await super().write(writes=writes, deletes=deletes)


class RecordingStore(MemoryStore):
    def __init__(self, log: list[str]) -> None:
        super().__init__()
        self.log = log

    async def replace_document(self, doc: DocumentRecord, chunks: Sequence[ChunkRecord]) -> None:
        self.log.append("store.replace")
        await super().replace_document(doc, chunks)

    async def mark_deleted(self, doc_id: Any) -> None:
        self.log.append("store.mark_deleted")
        await super().mark_deleted(doc_id)

    async def purge_chunks(self, doc_id: Any) -> None:
        self.log.append("store.purge")
        await super().purge_chunks(doc_id)


class WatchingAuthz(InMemoryAuthz):
    """Asserts after every write that `user` cannot view `path`, once `armed`."""

    def __init__(self, store: MemoryStore, user: str, path: str) -> None:
        super().__init__()
        self.store, self.user, self.path = store, user, path
        self.armed = False
        self.violations = 0

    async def write(self, *, writes: Sequence[RelTuple] = (), deletes: Sequence[RelTuple] = ()) -> None:
        await super().write(writes=writes, deletes=deletes)
        if self.armed:
            rec = await self.store.get_document("local", self.path)
            if rec is not None and self._check(f"user:{self.user}", "viewer", document_object(rec.id)):
                self.violations += 1


class FakeDispatcher:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.sent: list[tuple[UUID, str]] = []

    async def upsert(self, job_id: UUID, source_doc_id: str) -> None:
        if self.fail:
            raise ConnectionError("redis down")
        self.sent.append((job_id, source_doc_id))


@pytest.fixture
def source_dir(tmp_path: Path) -> Path:
    shutil.copytree(SAMPLE, tmp_path / "src")
    return tmp_path / "src"


def _edit_acl(source_dir: Path, old: str, new: str) -> None:
    acl = (source_dir / "acl.yaml").read_text("utf-8")
    assert old in acl, old
    (source_dir / "acl.yaml").write_text(acl.replace(old, new), "utf-8")


def _recording(settings: Settings) -> tuple[Services, list[str]]:
    log: list[str] = []
    return memory_services(settings, store=RecordingStore(log), authz=RecordingAuthz(log)), log


async def _can_view(svc: Services, user: str, path: str) -> bool:
    rec = await svc.store.get_document("local", path)
    assert rec is not None
    return await svc.authz.check(f"user:{user}", "viewer", document_object(rec.id))


# ------------------------------------------------------------------ ordering


async def test_new_document_content_lands_before_any_grant(settings: Settings, source_dir: Path) -> None:
    svc, log = _recording(settings)
    src = LocalFolderSource(source_dir)
    doc = src.fetch(src.snapshot().entries["hr/salary-bands.md"])
    await svc.ingest.ingest_document(doc)
    assert log == ["store.replace", "authz.write"]


async def test_acl_narrowing_revokes_before_content_or_grants(settings: Settings, source_dir: Path) -> None:
    svc, log = _recording(settings)
    src = LocalFolderSource(source_dir)
    await svc.ingest.sync(src)
    _edit_acl(
        source_dir, 'hr/salary-bands.md: { viewers: ["user:farah"] }', 'hr/salary-bands.md: { viewers: ["user:eli"] }'
    )
    (source_dir / "docs/hr/salary-bands.md").write_text("# Salary Bands 2027\n\nrevised", "utf-8")
    log.clear()
    await svc.ingest.ingest_document(src.fetch(src.snapshot().entries["hr/salary-bands.md"]))
    assert log == ["authz.delete", "store.replace", "authz.write"]


async def test_principal_grants_never_open_a_document_before_its_revocation(
    settings: Settings, source_dir: Path
) -> None:
    """Audit critical #1: iris joins engineering in the same edit that takes the roadmap away from
    engineering. Granting the membership first would have let iris read the roadmap in between."""
    store = MemoryStore()
    authz = WatchingAuthz(store, "iris", "engineering/roadmap-2027.md")
    svc = memory_services(settings, store=store, authz=authz)
    src = LocalFolderSource(source_dir)
    await svc.ingest.sync(src)
    _edit_acl(source_dir, 'engineering: ["user:eli"]', 'engineering: ["user:eli", "user:iris"]')
    _edit_acl(source_dir, ROADMAP_VIEWERS, 'engineering/roadmap-2027.md: { viewers: ["user:eli"] }')
    authz.armed = True
    report = await svc.ingest.sync(src)
    assert authz.violations == 0
    assert report.acl_updated == ["engineering/roadmap-2027.md"]
    assert not await _can_view(svc, "iris", "engineering/roadmap-2027.md")
    assert await _can_view(svc, "iris", "engineering/onboarding.md")


async def test_revocation_survives_a_content_failure(settings: Settings, source_dir: Path) -> None:
    """Audit critical #2: a document whose new content cannot be parsed or embedded still loses access."""
    svc = memory_services(settings)
    src = LocalFolderSource(source_dir)
    await svc.ingest.sync(src)
    _edit_acl(source_dir, ROADMAP_VIEWERS, "engineering/roadmap-2027.md: { viewers: [] }")
    (source_dir / "docs/engineering/roadmap-2027.md").write_text("# Roadmap\n\nnew", "utf-8")

    async def boom(_: Any) -> list[ChunkRecord]:
        raise RuntimeError("embedder crashed")

    svc.ingest._embed = boom  # type: ignore[method-assign,assignment]
    report = await svc.ingest.sync(src)
    assert set(report.failed) == {"engineering/roadmap-2027.md"}
    assert not await _can_view(svc, "eli", "engineering/roadmap-2027.md")


async def test_group_member_removal_in_the_source_revokes(settings: Settings, source_dir: Path) -> None:
    """Audit mutation survivor: removing a user from a group in acl.yaml was untested."""
    svc = memory_services(settings)
    src = LocalFolderSource(source_dir)
    await svc.ingest.sync(src)
    assert await _can_view(svc, "eli", "engineering/roadmap-2027.md")
    _edit_acl(source_dir, 'engineering: ["user:eli"]', "engineering: []")
    report = await svc.ingest.sync(src)
    assert report.principal_deletes == 1
    assert not await _can_view(svc, "eli", "engineering/roadmap-2027.md")


async def test_acl_only_narrowing_revokes_without_reembedding(settings: Settings, source_dir: Path) -> None:
    svc, log = _recording(settings)
    src = LocalFolderSource(source_dir)
    await svc.ingest.sync(src)
    _edit_acl(source_dir, ROADMAP_VIEWERS, "engineering/roadmap-2027.md: { viewers: [] }")
    log.clear()
    report = await svc.ingest.sync(src)
    assert report.acl_updated == ["engineering/roadmap-2027.md"]
    assert log == ["authz.delete"]
    assert not await _can_view(svc, "eli", "engineering/roadmap-2027.md")


async def test_acl_only_widening_skips_reembedding(settings: Settings, source_dir: Path) -> None:
    svc, log = _recording(settings)
    src = LocalFolderSource(source_dir)
    await svc.ingest.sync(src)
    _edit_acl(
        source_dir,
        ROADMAP_VIEWERS,
        'engineering/roadmap-2027.md: { viewers: ["group:engineering", "user:farah"] }',
    )
    log.clear()
    report = await svc.ingest.sync(src)
    assert report.acl_updated == ["engineering/roadmap-2027.md"]
    assert report.upserted == []
    assert log == ["authz.write"]


async def test_resync_is_idempotent(settings: Settings, source_dir: Path) -> None:
    svc, log = _recording(settings)
    src = LocalFolderSource(source_dir)
    first = await svc.ingest.sync(src)
    assert len(first.upserted) == 8
    assert not first.failed
    log.clear()
    second = await svc.ingest.sync(src)
    assert second.upserted == []
    assert len(second.unchanged) == 8
    assert "store.replace" not in log
    assert "authz.write" not in log


async def test_a_new_embedding_model_reembeds(settings: Settings, source_dir: Path) -> None:
    svc = memory_services(settings)
    src = LocalFolderSource(source_dir)
    await svc.ingest.sync(src)
    svc.embedder.model_name = "hash-embedder-v2"
    report = await svc.ingest.sync(src)
    assert len(report.upserted) == 8


# ------------------------------------------------------------------ deletion


async def test_deleted_file_is_hidden_then_untupled_then_purged(settings: Settings, source_dir: Path) -> None:
    svc, log = _recording(settings)
    src = LocalFolderSource(source_dir)
    await svc.ingest.sync(src)
    (source_dir / "docs/engineering/roadmap-2027.md").unlink()
    log.clear()
    report = await svc.ingest.sync(src)
    assert report.deleted == ["engineering/roadmap-2027.md"]
    assert log == ["store.mark_deleted", "authz.delete", "store.purge"]
    rec = await svc.store.get_document("local", "engineering/roadmap-2027.md")
    assert rec is not None
    assert rec.status == "deleted"
    assert isinstance(svc.authz, InMemoryAuthz)
    assert not any(t.object == f"document:{rec.id}" for t in svc.authz.tuples)


async def test_a_half_finished_deletion_is_completed_by_the_next_sync(settings: Settings, source_dir: Path) -> None:
    """Audit: a crash after mark_deleted left the tuples and chunks forever."""
    svc = memory_services(settings)
    src = LocalFolderSource(source_dir)
    await svc.ingest.sync(src)
    rec = await svc.store.get_document("local", "engineering/roadmap-2027.md")
    assert rec is not None
    await svc.store.mark_deleted(rec.id)  # crash right here
    (source_dir / "docs/engineering/roadmap-2027.md").unlink()
    await svc.ingest.sync(src)
    assert isinstance(svc.authz, InMemoryAuthz)
    assert not any(t.object == document_object(rec.id) for t in svc.authz.tuples)
    assert isinstance(svc.store, MemoryStore)
    assert not svc.store.chunks.get(rec.id)


async def test_a_missing_docs_dir_deletes_nothing(settings: Settings, source_dir: Path) -> None:
    from core.sources.base import SourceUnavailable

    svc = memory_services(settings)
    src = LocalFolderSource(source_dir)
    await svc.ingest.sync(src)
    shutil.rmtree(source_dir / "docs")
    with pytest.raises(SourceUnavailable):
        await svc.ingest.sync(src)
    rec = await svc.store.get_document("local", "handbook.md")
    assert rec is not None
    assert rec.status == "active"


# ------------------------------------------------------------------ failures


async def test_a_bad_document_does_not_block_the_rest(settings: Settings, source_dir: Path) -> None:
    svc, _ = _recording(settings)
    (source_dir / "docs" / "broken.pdf").write_bytes(b"%PDF-1.4 not really a pdf")
    report = await svc.ingest.sync(LocalFolderSource(source_dir))
    assert set(report.failed) == {"broken.pdf"}
    assert "Unsupported" in report.failed["broken.pdf"]
    assert len(report.upserted) == 8


async def test_injection_scores_are_recorded(services: Services) -> None:
    store = services.store
    assert isinstance(store, MemoryStore)
    tips = next(d for d in store.docs.values() if d.source_doc_id == "wiki/team-tips.md")
    hand = next(d for d in store.docs.values() if d.source_doc_id == "handbook.md")
    assert max(r.injection_score or 0 for _, r in store.chunks[tips.id]) >= 0.5
    assert max(r.injection_score or 0 for _, r in store.chunks[hand.id]) < 0.5


# ------------------------------------------------------------------ concurrency and jobs


async def test_concurrent_syncs_are_refused(settings: Settings, source_dir: Path) -> None:
    svc = memory_services(settings)
    async with svc.store.lock("sync:local"):
        with pytest.raises(LockBusy):
            await svc.ingest.sync(LocalFolderSource(source_dir))


async def test_an_admin_revoke_during_ingest_wins(settings: Settings, source_dir: Path) -> None:
    """Audit high: ingest read the overrides, an admin revoked, then ingest wrote the grant back."""

    class RevokingStore(MemoryStore):
        async def replace_document(self, doc: DocumentRecord, chunks: Sequence[ChunkRecord]) -> None:
            await super().replace_document(doc, chunks)
            # The admin acts between the ingest's override read and its grant write.
            await RevocationService(self, authz).revoke_document("sam", "farah", doc.id, check_admin=False)

    authz = InMemoryAuthz()
    svc = memory_services(settings, store=RevokingStore(), authz=authz)
    src = LocalFolderSource(source_dir)
    await svc.ingest.ingest_document(src.fetch(src.snapshot().entries["hr/salary-bands.md"]))
    rec = await svc.store.get_document("local", "hr/salary-bands.md")
    assert rec is not None
    assert RelTuple("user:farah", "viewer", document_object(rec.id)) not in authz.tuples


async def test_dispatch_failure_marks_the_job_failed_and_the_next_sync_retries(
    settings: Settings, source_dir: Path
) -> None:
    """Audit critical: a failed enqueue left the row 'queued', so the document was never ingested."""
    svc = memory_services(settings)
    store = svc.store
    assert isinstance(store, MemoryStore)
    src = LocalFolderSource(source_dir)
    down = await svc.ingest.sync(src, FakeDispatcher(fail=True))
    assert len(down.failed) == 8  # reported per document; revocations already ran
    assert {s for _, s, _ in store.jobs.values()} == {"failed"}
    ok = FakeDispatcher()
    report = await svc.ingest.sync(src, ok)
    assert len(ok.sent) == 8
    assert len(report.upserted) == 8


async def test_a_running_job_is_reported_in_flight_until_its_lease_expires(
    settings: Settings, source_dir: Path
) -> None:
    svc = memory_services(settings)
    store = svc.store
    assert isinstance(store, MemoryStore)
    now = [1000.0]
    store.clock = lambda: now[0]
    src = LocalFolderSource(source_dir)
    first = FakeDispatcher()
    await svc.ingest.sync(src, first)
    assert len(first.sent) == 8
    again = await svc.ingest.sync(src, FakeDispatcher())
    assert len(again.in_flight) == 8
    now[0] += svc.ingest.job_lease_s + 1  # the worker died; the lease expires
    retry = FakeDispatcher()
    await svc.ingest.sync(src, retry)
    assert len(retry.sent) == 8
    assert {j for j, _ in retry.sent} == {j for j, _ in first.sent}  # same rows, reclaimed


async def test_a_cancelled_job_does_not_stay_queued(settings: Settings, source_dir: Path) -> None:
    """Audit critical: CancelledError (worker timeout, Ctrl-C) skipped finish_job."""
    svc = memory_services(settings)
    store = svc.store
    assert isinstance(store, MemoryStore)
    src = LocalFolderSource(source_dir)
    job_id = await store.create_job("upsert", "local", "handbook.md", "k1")
    assert job_id is not None

    async def hang(_: Any) -> list[ChunkRecord]:
        await asyncio.sleep(10)
        return []

    svc.ingest._embed = hang  # type: ignore[method-assign,assignment]
    task = asyncio.create_task(svc.ingest.run_upsert_job(job_id, src, "handbook.md"))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert store.job_status(job_id) == "failed"


async def test_a_job_applies_the_acl_current_when_it_finishes(settings: Settings, source_dir: Path) -> None:
    """A queued job must not apply an ACL older than the source's current one: the source is re-read
    after embedding, under the document lock."""

    class FlippingSource(LocalFolderSource):
        calls = 0

        def snapshot(self) -> SourceSnapshot:
            FlippingSource.calls += 1
            if FlippingSource.calls == 2:  # the ACL changes while the job is embedding
                _edit_acl(source_dir, ROADMAP_VIEWERS, "engineering/roadmap-2027.md: { viewers: [] }")
            return super().snapshot()

    svc = memory_services(settings)
    src = FlippingSource(source_dir)
    await svc.ingest.ingest_from_source(src, "engineering/roadmap-2027.md")
    rec = await svc.store.get_document("local", "engineering/roadmap-2027.md")
    assert rec is not None
    assert isinstance(svc.authz, InMemoryAuthz)
    assert not [t for t in svc.authz.tuples if t.object == document_object(rec.id) and t.relation == "viewer"]
