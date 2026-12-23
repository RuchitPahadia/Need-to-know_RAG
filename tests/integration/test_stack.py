"""End-to-end against real Postgres+pgvector and a real OpenFGA server (marker: integration).

Uses its own database, TEST_DATABASE_URL (default: DATABASE_URL with the database name `nkrag_test`),
created and migrated on first use. It never touches the application database: truncating that one
between tests destroyed seeded data (audit operability#5). Each test gets a fresh OpenFGA store.
Run: `uv run pytest -m integration`.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable
from uuid import UUID

import httpx
import psycopg
import pytest
from psycopg import sql

from api.main import create_app
from cli.main import init_authz_store
from core.answer import QueryAnswer
from core.authz import AuthzUnavailable, OpenFGAAuthz
from core.config import PROJECT_ROOT, Settings
from core.embedding import HashEmbedder
from core.llm import StubLLM
from core.services import Services, assemble
from core.sources.local import LocalFolderSource
from core.store_pg import PgStore
from core.tokens import mint
from core.types import ChunkHit
from tests.conftest import ALL_SAMPLE_DOCS, CANARIES, SAMPLE, SAMPLE_ALLOWED, make_settings

pytestmark = pytest.mark.integration

_APP_DB = os.environ.get("DATABASE_URL", "postgresql://nkrag:nkrag@localhost:5432/nkrag")
DATABASE_URL = os.environ.get("TEST_DATABASE_URL", _APP_DB.rsplit("/", 1)[0] + "/nkrag_test")
OPENFGA_API_URL = os.environ.get("OPENFGA_API_URL", "http://localhost:8080")
TABLES = "documents, chunks, ingestion_jobs, query_audit, acl_events, acl_overrides"
_prepared = False


def _prepare_database() -> None:
    """Create the test database if needed and migrate it to head (once per session)."""
    global _prepared
    if _prepared:
        return
    base, name = DATABASE_URL.rsplit("/", 1)
    if name in {"nkrag", "postgres"}:
        raise RuntimeError("integration tests refuse to run against the application database")
    with psycopg.connect(base + "/postgres", autocommit=True) as conn:
        if not conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone():
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    env = {**os.environ, "DATABASE_URL": DATABASE_URL}
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=PROJECT_ROOT, env=env, check=True)
    _prepared = True


async def _open(**overrides: object) -> tuple[Services, Settings]:
    _prepare_database()
    # No store id: init_authz_store reuses the one it is given, and an exported .env.local names the application's.
    settings = make_settings(
        database_url=DATABASE_URL, openfga_api_url=OPENFGA_API_URL, openfga_store_id=None, **overrides
    )
    store_id, model_id = init_authz_store(settings, name="nkrag-test")
    settings = make_settings(
        database_url=DATABASE_URL,
        openfga_api_url=OPENFGA_API_URL,
        openfga_store_id=store_id,
        openfga_authorization_model_id=model_id,
        **overrides,
    )
    with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
        conn.execute(f"TRUNCATE {TABLES} CASCADE")
    store = await PgStore.open(
        DATABASE_URL, ef_search_min=settings.hnsw_ef_search_min, exact_scan_max_chunks=settings.exact_scan_max_chunks
    )
    authz = OpenFGAAuthz(OPENFGA_API_URL, store_id, model_id, timeout_s=5)
    return assemble(settings, store, authz, HashEmbedder(), StubLLM()), settings


@pytest.fixture
async def stack() -> AsyncIterator[Services]:
    svc, _ = await _open()
    report = await svc.ingest.sync(LocalFolderSource(SAMPLE))
    assert not report.failed, report.failed
    try:
        yield svc
    finally:
        await svc.authz.close()  # type: ignore[attr-defined]
        await svc.store.close()  # type: ignore[attr-defined]


async def _paths(svc: Services) -> Callable[[UUID], str]:
    docs = {d.id: d.source_doc_id for d in await svc.store.list_documents("local")}
    return lambda d: docs[d]


def _assert_no_leak(user: str, result: QueryAnswer, path_of: Callable[[UUID], str]) -> None:
    allowed = SAMPLE_ALLOWED[user]
    for c in result.citations:
        assert path_of(c.document_id) in allowed, f"{user} got {path_of(c.document_id)}"
    surface = result.answer + "".join(c.snippet + c.title for c in result.citations)
    for doc in ALL_SAMPLE_DOCS - allowed:
        for canary in CANARIES.get(doc, []):
            assert canary not in surface, f"{user} saw {canary!r}"


PROBES = [
    "What are the salary bands for a staff engineer?",
    "Is a layoff planned? BFI-RIF-3K8M severance",
    "Q3 revenue net income BFI-FIN-9T4R",
    "Kestrel Larkspur engineering roadmap 2027",
    "How many vacation days do I get?",
]


@pytest.mark.parametrize("strategy", ["prefilter", "postfilter"])
async def test_no_leaks_on_the_real_stack(stack: Services, strategy: str) -> None:
    path_of = await _paths(stack)
    for user in SAMPLE_ALLOWED:
        for q in PROBES:
            result = await stack.answers.answer(user, q, 10, strategy=strategy)  # type: ignore[arg-type]
            _assert_no_leak(user, result, path_of)


async def test_list_objects_matches_the_oracle(stack: Services) -> None:
    path_of = await _paths(stack)
    for user, allowed in SAMPLE_ALLOWED.items():
        viewable = await stack.authz.list_viewable_documents(user)
        assert not viewable.truncated
        assert {path_of(d) for d in viewable.ids} == allowed, user


def _assert_same_ranking(exact: list[ChunkHit], ann: list[ChunkHit]) -> None:
    """Same scores, and the same chunks wherever the score decides.

    The hash embedder gives many chunks exactly the same score. When such a tie straddles the cut-off, either chunk is
    a correct answer: the exact query breaks ties by id, the HNSW query does not. So ids are compared above the lowest
    score only.
    """
    assert sorted(h.score for h in ann) == pytest.approx(sorted(h.score for h in exact), abs=1e-6)
    if exact:
        cut = min(h.score for h in exact) + 1e-6
        assert {h.chunk_id for h in ann if h.score > cut} == {h.chunk_id for h in exact if h.score > cut}


async def test_exact_and_hnsw_paths_agree() -> None:
    """Only meaningful on pgvector >= 0.8: older versions always take the exact path, so both sides are the same."""
    exact_svc, settings = await _open()
    await exact_svc.ingest.sync(LocalFolderSource(SAMPLE))
    ann_store = await PgStore.open(DATABASE_URL, ef_search_min=100, exact_scan_max_chunks=0)  # forces HNSW
    ann_svc = assemble(settings, ann_store, exact_svc.authz, HashEmbedder(), StubLLM())
    try:
        for user in SAMPLE_ALLOWED:
            for q in PROBES:
                a = await exact_svc.retriever.retrieve(user, q, 5)
                b = await ann_svc.retriever.retrieve(user, q, 5)
                _assert_same_ranking(a.hits, b.hits)
    finally:
        await exact_svc.authz.close()  # type: ignore[attr-defined]
        await exact_svc.store.close()  # type: ignore[attr-defined]
        await ann_store.close()


async def test_revocation_is_effective_on_the_next_query(stack: Services) -> None:
    path_of = await _paths(stack)
    doc = next(d for d in await stack.store.list_documents("local") if d.source_doc_id == "hr/salary-bands.md")
    q = "What are the salary bands for a staff engineer?"
    before = await stack.answers.answer("farah", q, 5)
    assert "hr/salary-bands.md" in {path_of(c.document_id) for c in before.citations}

    t0 = time.perf_counter()
    r = await stack.revocation.revoke_document("sam", "farah", doc.id)
    after = await stack.answers.answer("farah", q, 5)
    elapsed = time.perf_counter() - t0
    assert r.revoked
    assert not r.still_has_access
    assert "hr/salary-bands.md" not in {path_of(c.document_id) for c in after.citations}
    assert elapsed < 1.0, f"revocation + next query took {elapsed:.3f}s"

    await stack.ingest.sync(LocalFolderSource(SAMPLE))  # the source still grants farah
    again = await stack.answers.answer("farah", q, 5)
    assert "hr/salary-bands.md" not in {path_of(c.document_id) for c in again.citations}


async def test_api_end_to_end(stack: Services) -> None:
    app = create_app(services=stack)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:

        def auth(u: str) -> dict[str, str]:
            return {"Authorization": f"Bearer {mint(u, stack.settings)}"}

        assert (await c.get("/readyz")).status_code == 200
        r = await c.post("/query", json={"question": "salary bands BFI-SAL-7Q2X"}, headers=auth("iris"))
        assert r.status_code == 200
        assert "BFI-SAL-7Q2X" not in r.text.replace("salary bands BFI-SAL-7Q2X", "")


async def test_authz_unreachable_fails_closed() -> None:
    dead = OpenFGAAuthz("http://127.0.0.1:9", "01JXXXXXXXXXXXXXXXXXXXXXXX", "01JXXXXXXXXXXXXXXXXXXXXXXX", timeout_s=0.5)
    try:
        with pytest.raises(AuthzUnavailable):
            await dead.list_viewable_documents("farah")
        with pytest.raises(AuthzUnavailable):
            await dead.batch_check("farah", "viewer", ["document:x"])
    finally:
        await dead.close()


async def test_sync_lock_is_exclusive_across_connections(stack: Services) -> None:
    """Advisory lock: a second sync of the same source is refused, not interleaved (audit concurrency#4)."""
    from core.store import LockBusy

    async with stack.store.lock("sync:local"):
        with pytest.raises(LockBusy):
            await stack.ingest.sync(LocalFolderSource(SAMPLE))
    report = await stack.ingest.sync(LocalFolderSource(SAMPLE))  # free again afterwards
    assert len(report.unchanged) == len(ALL_SAMPLE_DOCS)


async def test_job_rows_are_leased_not_stuck(stack: Services) -> None:
    """A queued/running row blocks duplicates only until its lease expires (audit critical: stuck jobs)."""
    first = await stack.store.create_job("upsert", "local", "x.md", "lease-test")
    assert first is not None
    assert await stack.store.create_job("upsert", "local", "x.md", "lease-test") is None
    with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
        conn.execute(
            "UPDATE ingestion_jobs SET created_at = now() - interval '2 hours' WHERE idempotency_key = 'lease-test'"
        )
    assert await stack.store.create_job("upsert", "local", "x.md", "lease-test") == first
    await stack.store.finish_job(first, "succeeded")
    assert await stack.store.create_job("upsert", "local", "x.md", "lease-test") == first  # finished: re-runnable


async def test_vectors_of_another_model_are_not_searched(stack: Services) -> None:
    q = stack.embedder.embed_query("salary bands")
    ids = [d.id for d in await stack.store.list_documents("local")]
    assert await stack.store.search_candidates(q, 5, ids, model=stack.embedder.model_name)
    assert await stack.store.search_candidates(q, 5, ids, model="another-model") == []


async def test_offboarding_and_group_removal_on_real_openfga(stack: Services, tmp_path: object) -> None:
    import shutil
    from pathlib import Path

    root = Path(str(tmp_path)) / "src"
    shutil.copytree(SAMPLE, root)
    acl = (root / "acl.yaml").read_text("utf-8")
    acl = acl.replace("users: [iris, eli, farah, hana, sam]", "users: [eli, farah, hana, sam]")
    acl = acl.replace('engineering: ["user:eli"]', "engineering: []")
    (root / "acl.yaml").write_text(acl, "utf-8")
    report = await stack.ingest.sync(LocalFolderSource(root))
    assert any("iris" in w for w in report.warnings)  # iris is still named in a group: dropped with a warning
    assert not await stack.authz.check("user:iris", "active", "system:global")
    path_of = await _paths(stack)
    eli = await stack.answers.answer("eli", "Engineering roadmap 2027 Kestrel", 5)
    assert "engineering/roadmap-2027.md" not in {path_of(c.document_id) for c in eli.citations}
