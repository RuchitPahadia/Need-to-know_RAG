"""Company databases and stores on real Postgres and OpenFGA (marker: integration).

Everything is in the namespace `nkragtest`, which is also where the names are cleaned up before and after. Only the
server of DATABASE_URL is used: the application database named there is never opened.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from api.companies import CompanyHost
from core.authz import OpenFGAAuthz
from core.authz_setup import delete_store, find_stores, init_authz_store
from core.companies import CheckedSource, Company, check, load_outcome
from core.company_stack import CompanyStacks, OpenCompany, store_name
from core.embedding import HashEmbedder
from core.llm import StubLLM
from core.services import Services
from core.tokens import InvalidToken, mint, verify
from core.types import RelTuple, document_object
from tests.conftest import make_settings

pytestmark = pytest.mark.integration

DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql://nkrag:nkrag@localhost:5432/nkrag")
OPENFGA_API_URL = os.environ.get("OPENFGA_API_URL", "http://localhost:8080")
NAMESPACE = "nkragtest"
SLUGS = ("it-alpha", "it-beta")
FOREIGN = f"{NAMESPACE}-foreign"
ACL = """
users: [ada, bo, sam]
admins: [sam]
groups:
  team: ["user:ada", "user:bo"]
documents:
  all.md: {{ viewers: ["user:*"] }}
  plan.md: {{ viewers: ["group:team"] }}
  secret.md: {{ viewers: ["user:{reader}"] }}
"""


def _folder(root: Path, slug: str, reader: str) -> Company:
    (root / slug / "docs").mkdir(parents=True)
    (root / slug / "acl.yaml").write_text(ACL.format(reader=reader), encoding="utf-8")
    for name in ("all", "plan", "secret"):
        (root / slug / "docs" / f"{name}.md").write_text(f"# {name}\n{slug} {name} text", encoding="utf-8")
    return Company(slug, slug, root / slug)


def _foreign_state(store_id: str) -> Any:
    with httpx.Client(base_url=OPENFGA_API_URL, timeout=10) as http:
        models = http.get(f"/stores/{store_id}/authorization-models").json()["authorization_models"]
        tuples = http.post(f"/stores/{store_id}/read", json={}).json()["tuples"]
    return [m["id"] for m in models], [t["key"] for t in tuples]


@pytest.fixture
async def foreign(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    """Another application's store, exported the way .env.local exports the application's."""
    store_id, model_id = init_authz_store(
        make_settings(openfga_api_url=OPENFGA_API_URL, openfga_store_id=None), name=FOREIGN
    )
    authz = OpenFGAAuthz(OPENFGA_API_URL, store_id, model_id, timeout_s=5)
    await authz.write(writes=[RelTuple("user:ada", "active", "system:global")])
    await authz.close()
    monkeypatch.setenv("OPENFGA_STORE_ID", store_id)
    monkeypatch.setenv("OPENFGA_AUTHORIZATION_MODEL_ID", model_id)
    try:
        yield store_id
    finally:
        delete_store(OPENFGA_API_URL, store_id)


@pytest.fixture
async def stacks(foreign: str) -> AsyncIterator[CompanyStacks]:
    settings = make_settings(
        database_url=DATABASE_URL,
        openfga_api_url=OPENFGA_API_URL,
        openfga_timeout_s=10,
        companies_namespace=NAMESPACE,
    )
    assert settings.openfga_store_id == foreign  # the exported id did reach the settings
    backend = CompanyStacks(settings, embedder=HashEmbedder(), llm=StubLLM())
    for slug in SLUGS:
        await backend.delete(slug)
    try:
        yield backend
    finally:
        for slug in SLUGS:
            await backend.delete(slug)


async def _load(backend: CompanyStacks, company: Company) -> OpenCompany:
    opened = await backend.open(company.slug, company.root)
    result = await check(company)
    assert result.checked is not None, result.report.problems
    outcome = load_outcome(await opened.services.ingest.sync(CheckedSource(result.checked)))
    assert outcome.ok, outcome
    return opened


async def _opens(services: Services) -> dict[str, set[str]]:
    docs = {document_object(d.id): d.source_doc_id for d in await services.store.list_documents("local")}
    return {
        user: {docs[o] for o, ok in (await services.authz.batch_check(user, "viewer", list(docs))).items() if ok}
        for user in ("ada", "bo", "sam")
    }


async def test_revocation_survives_a_new_store_and_delete_removes_only_its_company(
    stacks: CompanyStacks, foreign: str, tmp_path: Path
) -> None:
    alpha, beta = _folder(tmp_path, "it-alpha", "ada"), _folder(tmp_path, "it-beta", "bo")
    before = _foreign_state(foreign)
    a, b = await _load(stacks, alpha), await _load(stacks, beta)
    opened = [a, b]
    try:
        assert await stacks.stored_slugs() == set(SLUGS)
        full = {"ada": {"all.md", "plan.md", "secret.md"}, "bo": {"all.md", "plan.md"}, "sam": {"all.md"}}
        assert await _opens(a.services) == full
        beta_opens = await _opens(b.services)
        assert beta_opens["bo"] == {"all.md", "plan.md", "secret.md"}
        old_token = mint("sam", a.services.settings)
        with pytest.raises(InvalidToken):
            verify(old_token, b.services.settings)

        secret = await a.services.store.get_document("local", "secret.md")
        assert secret is not None
        await a.services.revocation.revoke_document("sam", "ada", secret.id)
        revoked = {**full, "ada": {"all.md", "plan.md"}}
        assert await _opens(a.services) == revoked

        # As after a restart of an in-memory OpenFGA: the database stays, the store is new and empty.
        first_store = a.services.settings.openfga_store_id
        assert first_store is not None
        await a.close()
        opened.remove(a)
        delete_store(OPENFGA_API_URL, first_store)
        a = await _load(stacks, alpha)
        opened.append(a)
        assert a.services.settings.openfga_store_id != first_store
        assert await _opens(a.services) == revoked

        await a.close()
        opened.remove(a)
        await stacks.delete("it-alpha")
        await stacks.delete("it-alpha")  # safe to run again
        assert await stacks.stored_slugs() == {"it-beta"}
        assert find_stores(OPENFGA_API_URL, store_name(NAMESPACE, "it-alpha")) == []
        assert (alpha.root / "acl.yaml").is_file()
        assert await _opens(b.services) == beta_opens
        assert (await b.services.answers.answer("bo", "secret text", 5)).citations

        a = await _load(stacks, alpha)
        opened.append(a)
        with pytest.raises(InvalidToken):
            verify(old_token, a.services.settings)
        assert await _opens(a.services) == full  # the stored revocation went with the data
    finally:
        for company in opened:
            await company.close()
    assert _foreign_state(foreign) == before


async def test_a_reload_drops_unreadable_text_and_applies_a_new_title(stacks: CompanyStacks, tmp_path: Path) -> None:
    company = _folder(tmp_path, "it-alpha", "ada")
    stacks.settings.companies_dir = str(tmp_path)
    host = CompanyHost(stacks.settings, stacks, StubLLM())

    async def load() -> Services:
        await host.load("it-alpha", (await host.check("it-alpha")).fingerprint)
        while (app := host.served_app("it-alpha")) is None or host._entries["it-alpha"].task:
            assert host._entries["it-alpha"].error is None
            await asyncio.sleep(0.1)
        assert host._entries["it-alpha"].error is None
        services: Services = app.state.services
        return services

    try:
        await load()
        (company.root / "docs" / "secret.md").write_bytes(b"\xff\xfe redacted")
        acl = company.root / "acl.yaml"
        renamed = acl.read_text(encoding="utf-8").replace('["group:team"] }', '["group:team"], title: "Notice" }')
        acl.write_text(renamed, encoding="utf-8")
        services = await load()

        assert (await _opens(services))["ada"] == {"all.md", "plan.md"}
        titles = {d.title for d in await services.store.list_documents("local") if d.status == "active"}
        assert titles == {"all", "Notice"}
        citations = (await services.answers.answer("ada", "it-alpha secret text", 20)).citations
        assert "secret" not in {c.title for c in citations}
        changes = (await host.check("it-alpha")).changes
        assert changes is not None
        assert not any(changes.model_dump().values()), changes
    finally:
        await host.close()
