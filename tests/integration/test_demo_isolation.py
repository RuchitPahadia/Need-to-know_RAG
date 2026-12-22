"""Two companies of the demo on real Postgres and OpenFGA, through HTTP (marker: integration).

Everything is in the namespace `nkragtest`. Another application's store is exported the way `.env.local` exports it,
and has to stay untouched. The application database named in DATABASE_URL is never opened.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from api.demo import create_demo_app, demo_settings
from core.authz import OpenFGAAuthz
from core.authz_setup import delete_store, find_stores, init_authz_store
from core.company_stack import CompanyStacks, store_name
from core.config import Settings
from core.embedding import HashEmbedder
from core.llm import StubLLM
from core.types import RelTuple
from tests.api.test_companies import (
    SAMPLE,
    allowed,
    assert_isolated,
    bearer,
    board,
    bundled_sides,
    check,
    copy_bundled_theatre,
    doc_of,
    item,
    load,
)
from tests.conftest import SAMPLE_ALLOWED, make_settings
from tests.unit.test_bundled_companies import THEATRE_ACCESS as ORACLE
from tests.unit.test_bundled_companies import THEATRE_SLUG as THEATRE

pytestmark = pytest.mark.integration

DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql://nkrag:nkrag@localhost:5432/nkrag")
OPENFGA_API_URL = os.environ.get("OPENFGA_API_URL", "http://localhost:8080")
NAMESPACE = "nkragtest"
FOREIGN = f"{NAMESPACE}-foreign-demo"


def _foreign_state(store_id: str) -> Any:
    with httpx.Client(base_url=OPENFGA_API_URL, timeout=10) as http:
        models = http.get(f"/stores/{store_id}/authorization-models").json()["authorization_models"]
        tuples = http.post(f"/stores/{store_id}/read", json={}).json()["tuples"]
    return [m["id"] for m in models], [t["key"] for t in tuples]


@pytest.fixture
async def foreign() -> AsyncIterator[tuple[str, str]]:
    store_id, model_id = init_authz_store(
        make_settings(openfga_api_url=OPENFGA_API_URL, openfga_store_id=None), name=FOREIGN
    )
    authz = OpenFGAAuthz(OPENFGA_API_URL, store_id, model_id, timeout_s=5)
    await authz.write(writes=[RelTuple("user:sam", "active", "system:global")])
    await authz.close()
    try:
        yield store_id, model_id
    finally:
        delete_store(OPENFGA_API_URL, store_id)


@pytest.fixture
async def settings(
    foreign: tuple[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Settings]:
    """What `nkrag demo` would build, with the application's store ids exported."""
    monkeypatch.delenv("APP_ENV", raising=False)
    for name, value in {
        "DATABASE_URL": DATABASE_URL,
        "OPENFGA_API_URL": OPENFGA_API_URL,
        "OPENFGA_STORE_ID": foreign[0],
        "OPENFGA_AUTHORIZATION_MODEL_ID": foreign[1],
        "OPENFGA_TIMEOUT_S": "10",
        "COMPANIES_NAMESPACE": NAMESPACE,
        "COMPANIES_DIR": str(tmp_path),
        "EMBEDDER": "hash",
        "LLM_PROVIDER": "stub",
        "CHUNK_TARGET_TOKENS": "60",
        "CHUNK_OVERLAP_TOKENS": "10",
    }.items():
        monkeypatch.setenv(name, value)
    built = demo_settings(env_file=None)
    backend = CompanyStacks(built)
    for slug in (SAMPLE, THEATRE):
        await backend.delete(slug)
    try:
        yield built
    finally:
        for slug in (SAMPLE, THEATRE):
            await backend.delete(slug)


@asynccontextmanager
async def running(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    """The demo as `nkrag demo` runs it: the sample is opened, and everything is closed at the end."""
    llm = StubLLM()
    app = create_demo_app(settings, CompanyStacks(settings, embedder=HashEmbedder(), llm=llm), llm)
    try:
        await app.state.host.start()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8000", timeout=60
        ) as client:
            yield client
    finally:
        await app.state.host.close()


async def _revoke(client: httpx.AsyncClient, slug: str, admin: str, user: str, path: str) -> None:
    doc_id = doc_of(await board(client, slug, admin), path)
    r = await client.post(
        f"/c/{slug}/admin/acl/revoke",
        json={"user_id": user, "document_id": doc_id},
        headers=await bearer(client, slug, admin),
    )
    assert r.status_code == 200, r.text


def _stores(slug: str) -> list[str]:
    return find_stores(OPENFGA_API_URL, store_name(NAMESPACE, slug))


async def test_two_companies_stay_apart_through_revoke_restart_and_delete(
    settings: Settings, foreign: tuple[str, str], tmp_path: Path
) -> None:
    folder = copy_bundled_theatre(tmp_path)
    before = _foreign_state(foreign[0])

    async with running(settings) as client:
        checked = await check(client, THEATRE)
        assert allowed(checked) == ORACLE
        assert (await load(client, THEATRE))["state"] == "open"
        assert allowed(await board(client, THEATRE, "nora")) == ORACLE
        assert allowed(await board(client, SAMPLE, "sam")) == SAMPLE_ALLOWED
        await assert_isolated(client, *await bundled_sides(client, folder))
        await _revoke(client, THEATRE, "nora", "ada", "office/funding.md")  # her only way in
        await _revoke(client, SAMPLE, "sam", "farah", "hr/salary-bands.md")

    # As after a restart of an in-memory OpenFGA: the databases stay, the stores are new and empty.
    first = {slug: _stores(slug) for slug in (SAMPLE, THEATRE)}
    for ids in first.values():
        assert len(ids) == 1
        delete_store(OPENFGA_API_URL, ids[0])

    async with running(settings) as client:
        assert (await item(client, THEATRE))["stored"] is True
        await load(client, THEATRE)
        assert _stores(THEATRE) != first[THEATRE]
        assert allowed(await board(client, THEATRE, "nora")) == {**ORACLE, "ada": ORACLE["ada"] - {"office/funding.md"}}
        sample = allowed(await board(client, SAMPLE, "sam"))
        assert sample == {**SAMPLE_ALLOWED, "farah": SAMPLE_ALLOWED["farah"] - {"hr/salary-bands.md"}}

        old = await bearer(client, THEATRE, "nora")
        r = await client.delete(f"/companies/{THEATRE}/data")
        assert r.status_code == 200, r.text
        assert (await client.delete(f"/companies/{THEATRE}/data")).status_code == 200
        assert (await item(client, THEATRE))["stored"] is False
        assert _stores(THEATRE) == []
        assert await CompanyStacks(settings).stored_slugs() == {SAMPLE}
        assert (folder / "acl.yaml").is_file()
        assert allowed(await board(client, SAMPLE, "sam")) == sample

        await load(client, THEATRE)
        assert (await client.get(f"/c/{THEATRE}/board", headers=old)).status_code == 401
        assert allowed(await board(client, THEATRE, "nora")) == ORACLE  # the revocation went with the data

    assert _foreign_state(foreign[0]) == before
