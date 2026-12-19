"""End-to-end against real Postgres+pgvector and a real OpenFGA server (marker: integration).

Requires DATABASE_URL (migrated with `nkrag migrate`) and OPENFGA_API_URL. Each test gets a fresh
OpenFGA store and empty tables. Run: `uv run pytest -m integration`.
"""

from __future__ import annotations

import os
import time
from collections.abc import AsyncIterator, Callable
from uuid import UUID

import httpx
import psycopg
import pytest

from api.main import create_app
from cli.main import init_authz_store
from core.answer import QueryAnswer
from core.authz import AuthzUnavailable, OpenFGAAuthz
from core.config import Settings
from core.embedding import HashEmbedder
from core.llm import StubLLM
from core.services import Services, assemble
from core.sources.local import LocalFolderSource
from core.store_pg import PgStore
from core.tokens import mint
from tests.conftest import ALL_SAMPLE_DOCS, CANARIES, SAMPLE, SAMPLE_ALLOWED, make_settings

pytestmark = pytest.mark.integration

DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql://nkrag:nkrag@localhost:5432/nkrag")
OPENFGA_API_URL = os.environ.get("OPENFGA_API_URL", "http://localhost:8080")
TABLES = "documents, chunks, ingestion_jobs, query_audit, acl_events, acl_overrides"


async def _open(**overrides: object) -> tuple[Services, Settings]:
    settings = make_settings(database_url=DATABASE_URL, openfga_api_url=OPENFGA_API_URL, **overrides)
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


async def test_exact_and_hnsw_paths_agree() -> None:
    exact_svc, settings = await _open()
    await exact_svc.ingest.sync(LocalFolderSource(SAMPLE))
    ann_store = await PgStore.open(DATABASE_URL, ef_search_min=100, exact_scan_max_chunks=0)  # forces HNSW
    ann_svc = assemble(settings, ann_store, exact_svc.authz, HashEmbedder(), StubLLM())
    try:
        for user in SAMPLE_ALLOWED:
            for q in PROBES:
                a = await exact_svc.retriever.retrieve(user, q, 5)
                b = await ann_svc.retriever.retrieve(user, q, 5)
                assert {h.chunk_id for h in a.hits} == {h.chunk_id for h in b.hits}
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
