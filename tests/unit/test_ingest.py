"""Ingestion ordering and idempotency (ARCHITECTURE §5)."""

from __future__ import annotations

import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from core.authz import InMemoryAuthz
from core.config import Settings
from core.services import Services
from core.sources.local import LocalFolderSource
from core.store import MemoryStore
from core.types import ChunkRecord, DocumentRecord, RelTuple, SourceDocumentRef
from tests.conftest import SAMPLE, memory_services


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


@pytest.fixture
def source_dir(tmp_path: Path) -> Path:
    shutil.copytree(SAMPLE, tmp_path / "src")
    return tmp_path / "src"


def _recording(settings: Settings) -> tuple[Services, list[str]]:
    log: list[str] = []
    return memory_services(settings, store=RecordingStore(log), authz=RecordingAuthz(log)), log


async def test_new_document_content_lands_before_any_grant(settings: Settings, source_dir: Path) -> None:
    svc, log = _recording(settings)
    src = LocalFolderSource(source_dir)
    await svc.ingest.sync_principals(src)
    log.clear()
    await svc.ingest.ingest_document(src.fetch(SourceDocumentRef("local", "hr/salary-bands.md")))
    assert log == ["store.replace", "authz.write"]


async def test_acl_narrowing_revokes_before_content_or_grants(settings: Settings, source_dir: Path) -> None:
    svc, log = _recording(settings)
    src = LocalFolderSource(source_dir)
    await svc.ingest.sync(src)
    acl = (source_dir / "acl.yaml").read_text("utf-8")
    acl = acl.replace(
        'hr/salary-bands.md: { viewers: ["user:farah"] }', 'hr/salary-bands.md: { viewers: ["user:eli"] }'
    )
    (source_dir / "acl.yaml").write_text(acl, "utf-8")
    (source_dir / "docs/hr/salary-bands.md").write_text("# Salary Bands 2027\n\nrevised", "utf-8")
    log.clear()
    await svc.ingest.ingest_document(src.fetch(SourceDocumentRef("local", "hr/salary-bands.md")))
    assert log == ["authz.delete", "store.replace", "authz.write"]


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


async def test_acl_only_change_skips_reembedding(settings: Settings, source_dir: Path) -> None:
    svc, log = _recording(settings)
    src = LocalFolderSource(source_dir)
    await svc.ingest.sync(src)
    acl = (source_dir / "acl.yaml").read_text("utf-8")
    (source_dir / "acl.yaml").write_text(
        acl.replace(
            'engineering/roadmap-2027.md: { viewers: ["group:engineering"] }',
            'engineering/roadmap-2027.md: { viewers: ["group:engineering", "user:farah"] }',
        ),
        "utf-8",
    )
    log.clear()
    report = await svc.ingest.sync(src)
    assert report.upserted == ["engineering/roadmap-2027.md"]
    assert log == ["authz.write"]


async def test_deleted_file_is_hidden_then_untupled_then_purged(settings: Settings, source_dir: Path) -> None:
    svc, log = _recording(settings)
    src = LocalFolderSource(source_dir)
    await svc.ingest.sync(src)
    (source_dir / "docs/engineering/roadmap-2027.md").unlink()
    log.clear()
    report = await svc.ingest.sync(src)
    assert report.deleted == ["engineering/roadmap-2027.md"]
    assert log == ["store.mark_deleted", "authz.delete", "store.purge"]
    store = svc.store
    assert isinstance(store, MemoryStore)
    assert isinstance(svc.authz, InMemoryAuthz)
    rec = await store.get_document("local", "engineering/roadmap-2027.md")
    assert rec is not None
    assert rec.status == "deleted"
    assert not any(t.object == f"document:{rec.id}" for t in svc.authz.tuples)


async def test_a_bad_document_does_not_block_the_rest(settings: Settings, source_dir: Path) -> None:
    svc, _ = _recording(settings)
    (source_dir / "docs" / "broken.pdf").write_bytes(b"%PDF-1.4 not really a pdf")
    report = await svc.ingest.sync(LocalFolderSource(source_dir))
    assert set(report.failed) == {"broken.pdf"}
    assert "Error" in report.failed["broken.pdf"] or "Unsupported" in report.failed["broken.pdf"]
    assert len(report.upserted) == 8


async def test_injection_scores_are_recorded(services: Services) -> None:
    store = services.store
    assert isinstance(store, MemoryStore)
    tips = next(d for d in store.docs.values() if d.source_doc_id == "wiki/team-tips.md")
    hand = next(d for d in store.docs.values() if d.source_doc_id == "handbook.md")
    assert max(r.injection_score or 0 for _, r in store.chunks[tips.id]) >= 0.5
    assert max(r.injection_score or 0 for _, r in store.chunks[hand.id]) < 0.5
