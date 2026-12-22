"""Company names, URLs and settings, and the guard that keeps every create and drop inside the namespace."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from core import company_stack
from core.companies import CheckedSource, Company, check
from core.company_stack import (
    CompanyStackError,
    CompanyStacks,
    company_database_url,
    company_settings,
    database_name,
    drop_database,
    store_name,
)
from core.tokens import InvalidToken, mint, verify
from tests.company_fakes import MemoryCompanyBackend
from tests.conftest import SAMPLE, make_settings

APP_URL = "postgresql://nkrag:p%40ss@127.0.0.1:51337/nkrag?sslmode=disable"


def test_names_come_from_the_namespace_and_the_slug() -> None:
    assert database_name("nkrag", "marlow-street-theatre") == "nkrag_co_marlow_street_theatre"
    assert store_name("nkrag", "marlow-street-theatre") == "nkrag-company-marlow-street-theatre"
    # The longest names the servers accept: 63 characters for Postgres, 64 for OpenFGA.
    assert len(database_name("n" * 15, "s" * 40)) <= 63
    assert len(store_name("n" * 15, "s" * 40)) <= 64
    with pytest.raises(ValueError, match="companies_namespace"):
        make_settings(companies_namespace="n" * 16)


@pytest.mark.parametrize(
    ("namespace", "slug"),
    [
        ("nkrag", ""),
        ("nkrag", "Acme"),
        ("nkrag", "a_b"),
        ("nkrag", "a--b"),
        ("nkrag", "a\n"),
        ("nkrag", "a" * 41),
        ("nkrag", 'a"; drop database nkrag; --'),
        ("", "acme"),
        ("nk_rag", "acme"),
        ("nkrag\n", "acme"),
    ],
)
async def test_a_bad_name_reaches_no_server(namespace: str, slug: str, monkeypatch: pytest.MonkeyPatch) -> None:
    def used(*args: object, **kwargs: object) -> None:
        pytest.fail("reached a server")

    for name in ("find_stores", "delete_store", "init_authz_store"):
        monkeypatch.setattr(company_stack, name, used)
    monkeypatch.setattr("psycopg.connect", used)
    stacks = CompanyStacks(make_settings().model_copy(update={"companies_namespace": namespace}))
    for call in (lambda: stacks.delete(slug), lambda: stacks.open(slug, SAMPLE)):
        with pytest.raises(CompanyStackError):
            await call()
    with pytest.raises(CompanyStackError):
        drop_database(APP_URL, namespace, slug)


def test_only_the_database_name_of_the_url_is_replaced() -> None:
    assert company_database_url(APP_URL, "nkrag_co_a") == (
        "postgresql://nkrag:p%40ss@127.0.0.1:51337/nkrag_co_a?sslmode=disable"
    )
    assert company_database_url("postgres:///nkrag?host=/tmp", "x") == "postgres:///x?host=/tmp"


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://u:secret@h/nkrag?dbname=nkrag",
        "host=h dbname=nkrag password=secret",
        "mysql://h/nkrag",
        "postgresql://u:secret@[h/nkrag",
    ],
)
def test_a_url_that_would_still_reach_another_database_is_refused(url: str) -> None:
    with pytest.raises(CompanyStackError) as caught:
        company_database_url(url, "nkrag_co_a")
    assert "secret" not in str(caught.value)


def test_company_settings_use_nothing_of_the_application(tmp_path: Path) -> None:
    base = make_settings(database_url=APP_URL, openfga_store_id="app-store", openfga_authorization_model_id="app")
    own = company_settings(base, "acme", tmp_path, store_id="S1", model_id="M1")
    assert own.database_url == company_database_url(APP_URL, "nkrag_co_acme")
    assert (own.openfga_store_id, own.openfga_authorization_model_id) == ("S1", "M1")
    assert (own.local_source_root, own.job_lease_s, own.ingest_mode) == (str(tmp_path), 60, "inline")
    other = company_settings(base, "other", tmp_path, store_id="S2", model_id="M1")
    again = company_settings(base, "acme", tmp_path, store_id="S3", model_id="M1")
    token = mint("sam", own)
    assert verify(token, own) == "sam"
    for settings in (base, other, again):
        with pytest.raises(InvalidToken):
            verify(token, settings)


async def test_each_open_uses_only_the_companys_own_store(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def init(settings: Any, *, name: str) -> tuple[str, str]:
        seen["given"] = (settings.openfga_store_id, name)
        return "own-store", "own-model"

    class Context:
        def __init__(self, settings: Any, **kwargs: Any) -> None:
            seen.update(settings=settings, kwargs=kwargs, closed=False)

        async def __aenter__(self) -> str:
            return "services"

        async def __aexit__(self, *args: object) -> None:
            seen["closed"] = True

    monkeypatch.setattr(company_stack, "create_database", lambda *a: None)
    monkeypatch.setattr(company_stack, "migrate_database", lambda url: seen.update(migrated=url))
    monkeypatch.setattr(company_stack, "find_stores", lambda url, name: [])
    monkeypatch.setattr(company_stack, "init_authz_store", init)
    monkeypatch.setattr(company_stack, "open_services", Context)
    base = make_settings(database_url=APP_URL, openfga_store_id="app-store", openfga_authorization_model_id="app")
    opened = await CompanyStacks(base).open("acme", SAMPLE)
    assert seen["given"] == (None, "nkrag-company-acme")
    assert seen["settings"].openfga_store_id == "own-store"
    assert seen["migrated"] == seen["settings"].database_url
    assert seen["kwargs"]["pool_max_size"] == 6
    await opened.close()
    assert seen["closed"]


async def test_the_memory_backend_keeps_data_until_delete(tmp_path: Path) -> None:
    backend = MemoryCompanyBackend(make_settings())
    result = await check(Company("acme", "Acme", SAMPLE))
    assert result.checked is not None
    opened = await backend.open("acme", SAMPLE)
    assert not (await opened.services.ingest.sync(CheckedSource(result.checked))).failed
    first_audience = opened.services.settings.auth_audience
    await opened.close()
    assert backend.open_slugs == []
    assert await backend.stored_slugs() == {"acme"}
    backend.forget_authz("acme")
    again = await backend.open("acme", SAMPLE)
    assert len(await again.services.store.list_documents("local")) == 8
    assert await again.services.authz.read_tuples("document:") == set()
    assert again.services.settings.auth_audience != first_audience
    await backend.delete("acme")
    assert await backend.stored_slugs() == set()
