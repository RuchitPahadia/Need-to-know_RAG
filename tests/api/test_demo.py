"""The demo page: only `create_demo_app` mounts it, the board is for admins and says what the live check says.

The board and the reset are those of the sample company, under `/c/brackenfold/`.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI

from api.demo import PAGE_HEADERS, UI_DIR, DemoRefused, create_demo_app, demo_settings
from api.main import create_app
from core.authz import InMemoryAuthz
from core.company_stack import company_settings
from core.config import Settings
from core.llm import StubLLM
from core.services import Services
from core.store import LockBusy, MemoryStore
from core.tokens import mint
from core.types import document_object
from tests.company_fakes import MemoryCompanyBackend
from tests.conftest import SAMPLE, SAMPLE_ALLOWED, make_settings

SAM = "/c/brackenfold"

Auth = Callable[[str], dict[str, str]]
DocId = Callable[[str], UUID]


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return make_settings(companies_dir=str(tmp_path / "companies"))


@pytest.fixture
async def demo_app(settings: Settings) -> AsyncIterator[FastAPI]:
    backend = MemoryCompanyBackend(settings)
    app = create_demo_app(settings, backend, backend.llm)
    await app.state.host.start()
    yield app
    await app.state.host.close()


@pytest.fixture
def services(demo_app: FastAPI) -> Services:
    """The sample company's own services, which `auth` and `doc_id` then work on."""
    found: Services = demo_app.state.host.served_app("brackenfold").state.services
    return found


@pytest.fixture
def auth(services: Services) -> Auth:
    return lambda user: {"Authorization": f"Bearer {mint(user, services.settings)}"}


@pytest.fixture
async def demo(demo_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=demo_app), base_url="http://127.0.0.1:8000") as c:
        yield c


async def board(demo: httpx.AsyncClient, auth: Auth) -> dict[str, Any]:
    r = await demo.get(f"{SAM}/board", headers=auth("sam"))
    assert r.status_code == 200, r.text
    body: dict[str, Any] = r.json()
    return body


def via(body: dict[str, Any], user: str, path: str) -> list[str] | None:
    doc = next(d["id"] for d in body["documents"] if d["path"] == path)
    found = [a["via"] for a in body["access"] if a["user_id"] == user and a["document_id"] == doc]
    return found[0] if found else None


def allowed(body: dict[str, Any]) -> dict[str, set[str]]:
    paths = {d["id"]: d["path"] for d in body["documents"]}
    out: dict[str, set[str]] = {p["id"]: set() for p in body["people"]}
    for a in body["access"]:
        out[a["user_id"]].add(paths[a["document_id"]])
    return out


async def batch_checked(services: Services, body: dict[str, Any]) -> dict[str, set[str]]:
    paths = {document_object(d["id"]): d["path"] for d in body["documents"]}
    return {
        p["id"]: {
            paths[o] for o, ok in (await services.authz.batch_check(p["id"], "viewer", list(paths))).items() if ok
        }
        for p in body["people"]
    }


async def test_the_board_says_who_can_open_what_and_why(
    services: Services, demo: httpx.AsyncClient, auth: Auth
) -> None:
    body = await board(demo, auth)
    assert set(body) == {"provider", "model", "revoked", "people", "documents", "access"}
    assert (body["provider"], body["model"], body["revoked"]) == ("stub", None, 0)
    assert [p["id"] for p in body["people"]] == ["iris", "eli", "farah", "hana", "sam"]  # manifest order, admin last
    assert [p["admin"] for p in body["people"]] == [False, False, False, False, True]
    assert {p["id"]: p["groups"] for p in body["people"]} == {
        "iris": ["interns"],
        "eli": ["engineering"],
        "farah": ["finance"],
        "hana": ["hr"],
        "sam": ["all-staff"],
    }
    assert allowed(body) == SAMPLE_ALLOWED == await batch_checked(services, body)

    assert via(body, "iris", "handbook.md") == ["everyone"]
    assert via(body, "iris", "wiki/compensation-faq.md") == ["group"]  # nested: interns are in all-staff
    assert via(body, "farah", "hr/salary-bands.md") == ["direct"]
    assert via(body, "hana", "hr/salary-bands.md") == ["folder"]
    assert via(body, "hana", "hr/layoff-plan.md") == ["direct", "folder"]
    assert via(body, "farah", "finance/q3-results.pdf") == ["folder"]

    readers = {d["path"]: sum(d["path"] in seen for seen in SAMPLE_ALLOWED.values()) for d in body["documents"]}
    order = [(-readers[d["path"]], d["title"]) for d in body["documents"]]
    assert order == sorted(order)


async def test_board_and_reset_are_for_admins(services: Services, demo: httpx.AsyncClient, auth: Auth) -> None:
    store = services.store
    assert isinstance(store, MemoryStore)
    for method, url in (("GET", f"{SAM}/board"), ("POST", f"{SAM}/reset")):
        assert (await demo.request(method, url)).status_code == 401
        r = await demo.request(method, url, headers=auth("iris"))
        assert r.status_code == 403
        assert "handbook" not in r.text
    actions = [(e.actor, e.action) for e in store.acl_events]
    assert ("iris", "denied:demo_board") in actions
    assert ("iris", "denied:demo_reset") in actions


async def test_revoke_then_reset_gives_the_original_board(
    services: Services, demo: httpx.AsyncClient, auth: Auth, doc_id: DocId
) -> None:
    original = await board(demo, auth)
    body = {"user_id": "farah", "document_id": str(doc_id("hr/salary-bands.md"))}
    assert (await demo.post(f"{SAM}/admin/acl/revoke", json=body, headers=auth("sam"))).status_code == 200

    revoked = await board(demo, auth)
    assert revoked["revoked"] > 0
    assert via(revoked, "farah", "hr/salary-bands.md") is None
    assert allowed(revoked) == await batch_checked(services, revoked)

    r = await demo.post(f"{SAM}/reset", headers=auth("sam"))
    assert r.status_code == 200
    assert r.json() == original
    assert await board(demo, auth) == original
    store = services.store
    assert isinstance(store, MemoryStore)
    assert ("sam", "demo_reset") in [(e.actor, e.action) for e in store.acl_events]


async def test_remove_from_a_group_then_reset_gives_the_original_board(
    services: Services, demo: httpx.AsyncClient, auth: Auth
) -> None:
    original = await board(demo, auth)
    body = {"user_id": "iris", "group": "interns"}
    assert (await demo.post(f"{SAM}/admin/groups/remove-member", json=body, headers=auth("sam"))).status_code == 200

    removed = await board(demo, auth)
    assert removed["revoked"] == 1
    assert allowed(removed)["iris"] == {"handbook.md"}
    assert next(p["groups"] for p in removed["people"] if p["id"] == "iris") == []
    assert allowed(removed) == await batch_checked(services, removed)

    assert (await demo.post(f"{SAM}/reset", headers=auth("sam"))).json() == original


async def test_reset_clears_nothing_while_a_sync_runs(
    services: Services, demo: httpx.AsyncClient, auth: Auth, doc_id: DocId
) -> None:
    body = {"user_id": "farah", "document_id": str(doc_id("hr/salary-bands.md"))}
    await demo.post(f"{SAM}/admin/acl/revoke", json=body, headers=auth("sam"))
    before = await services.store.list_overrides()
    async with services.store.lock("sync:local"):
        r = await demo.post(f"{SAM}/reset", headers=auth("sam"))
    assert r.status_code == 409
    assert await services.store.list_overrides() == before


async def test_a_sync_that_starts_after_the_clearing_makes_the_reset_incomplete(
    services: Services, demo: httpx.AsyncClient, auth: Auth, doc_id: DocId, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = await board(demo, auth)
    salary = str(doc_id("hr/salary-bands.md"))
    await demo.post(f"{SAM}/admin/acl/revoke", json={"user_id": "farah", "document_id": salary}, headers=auth("sam"))

    async def busy(*_: Any, **__: Any) -> Any:
        raise LockBusy("sync:local")

    with monkeypatch.context() as patched:
        patched.setattr(services.ingest, "sync", busy)
        r = await demo.post(f"{SAM}/reset", headers=auth("sam"))
    assert r.status_code == 500  # not 409: the revocations are already cleared
    r = await demo.post(f"{SAM}/reset", headers=auth("sam"))
    assert r.status_code == 200
    assert r.json() == original


async def test_an_incomplete_reset_is_an_error_and_can_be_run_again(
    services: Services, demo: httpx.AsyncClient, auth: Auth, doc_id: DocId, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = await board(demo, auth)
    salary = str(doc_id("hr/salary-bands.md"))
    await demo.post(f"{SAM}/admin/acl/revoke", json={"user_id": "farah", "document_id": salary}, headers=auth("sam"))
    write = services.authz.write

    async def failing(writes: Any = (), deletes: Any = ()) -> None:
        if any(t.object == document_object(UUID(salary)) for t in writes):
            raise RuntimeError("simulated write failure")
        await write(writes=writes, deletes=deletes)

    with monkeypatch.context() as broken:
        broken.setattr(services.authz, "write", failing)
        r = await demo.post(f"{SAM}/reset", headers=auth("sam"))
    assert r.status_code == 500
    assert via(await board(demo, auth), "farah", "hr/salary-bands.md") is None

    assert (await demo.post(f"{SAM}/reset", headers=auth("sam"))).json() == original


async def test_authz_outage_is_a_503(services: Services, demo: httpx.AsyncClient, auth: Auth) -> None:
    assert isinstance(services.authz, InMemoryAuthz)
    services.authz.fail = True
    for method, url in (("GET", f"{SAM}/board"), ("POST", f"{SAM}/reset")):
        r = await demo.request(method, url, headers=auth("sam"))
        assert r.status_code == 503
        assert "handbook" not in r.text


@pytest.mark.parametrize("host", ["evil.example", "127.0.0.1.evil.example", "www.localhost", "10.0.0.1:8000"])
async def test_foreign_hosts_are_rejected(demo: httpx.AsyncClient, host: str) -> None:
    for r in (
        await demo.get("/demo", headers={"Host": host}),
        await demo.get("/companies", headers={"Host": host}),
        await demo.delete("/companies/brackenfold/data", headers={"Host": host}),
        await demo.post(f"{SAM}/dev/token", json={"user_id": "sam"}, headers={"Host": host}),
    ):
        assert r.status_code == 400
        assert "access_token" not in r.text
        assert r.headers["cache-control"] == "no-store"
    assert (await demo.get(f"{SAM}/healthz")).status_code == 200  # nothing was deleted


async def test_local_hosts_are_accepted(demo: httpx.AsyncClient) -> None:
    for host in ("127.0.0.1:8123", "localhost:8000"):
        r = await demo.post(f"{SAM}/dev/token", json={"user_id": "sam"}, headers={"Host": host})
        assert r.status_code == 200


async def test_the_plain_app_has_no_demo_routes(client: httpx.AsyncClient, services: Services, auth: Auth) -> None:
    urls = ("/", "/demo", "/demo/app.js", "/demo/style.css", "/demo/board", "/companies", f"{SAM}/board")
    for url in urls:
        assert (await client.get(url, headers=auth("sam"))).status_code == 404
    for url in ("/demo/reset", f"{SAM}/reset", "/companies/brackenfold/load"):
        assert (await client.post(url, headers=auth("sam"))).status_code == 404
    paths = create_app(services=services).openapi()["paths"]
    assert not [p for p in paths if p.startswith(("/demo", "/companies", "/c/"))]


async def test_the_old_board_and_reset_paths_are_gone(demo: httpx.AsyncClient, auth: Auth) -> None:
    assert (await demo.get("/demo/board", headers=auth("sam"))).status_code == 404
    assert (await demo.post("/demo/reset", headers=auth("sam"))).status_code == 404


async def test_root_redirects_to_the_page(demo: httpx.AsyncClient) -> None:
    r = await demo.get("/")
    assert (r.status_code, r.headers["location"]) == (307, "/demo")


# These need api/ui/.
@pytest.mark.parametrize(
    ("url", "content_type"),
    [
        ("/demo", "text/html; charset=utf-8"),
        ("/demo/style.css", "text/css; charset=utf-8"),
        ("/demo/app.js", "text/javascript; charset=utf-8"),
    ],
)
async def test_assets_have_explicit_types_and_a_strict_policy(
    demo: httpx.AsyncClient, url: str, content_type: str
) -> None:
    r = await demo.get(url)
    assert r.status_code == 200
    assert r.headers["content-type"] == content_type
    assert r.headers["content-security-policy"] == PAGE_HEADERS["Content-Security-Policy"]
    assert r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["x-content-type-options"] == "nosniff"


def test_assets_use_no_unsafe_dom_and_nothing_external() -> None:
    files = {name: (UI_DIR / name).read_text(encoding="utf-8") for name in ("index.html", "style.css", "app.js")}
    for name, text in files.items():
        for banned in ("innerHTML", "insertAdjacentHTML", "outerHTML", "document.write", "eval("):
            assert banned not in text, f"{name}: {banned}"
        assert not re.search(r"https?://", text.replace("http://www.w3.org/2000/svg", "")), name
    html = files["index.html"]
    assert not re.search(r"\sstyle\s*=", html, re.IGNORECASE)
    assert not re.search(r"\son[a-z]+\s*=", html, re.IGNORECASE)
    scripts = re.findall(r"<script\b[^>]*>", html, re.IGNORECASE)
    assert scripts
    assert all(re.search(r"\ssrc\s*=", tag) for tag in scripts)


# ---------------------------------------------------------------- settings
@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for key in ("APP_ENV", "AUTH_DEV_SIGNING_KEY", "INGEST_MODE", "LOCAL_SOURCE_ROOT", "LLM_PROVIDER"):
        monkeypatch.delenv(key, raising=False)
    for key in ("LLM_BASE_URL", "LLM_MODEL", "LLM_ALLOW_REMOTE", "OPENFGA_STORE_ID", "OPENFGA_AUTHORIZATION_MODEL_ID"):
        monkeypatch.delenv(key, raising=False)
    return monkeypatch


def test_demo_settings_force_dev_inline_and_the_sample(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("INGEST_MODE", "queue")
    clean_env.setenv("LOCAL_SOURCE_ROOT", "elsewhere")
    first, second = demo_settings(env_file=None), demo_settings(env_file=None)
    assert (first.app_env, first.ingest_mode) == ("dev", "inline")
    assert Path(first.local_source_root) == SAMPLE
    assert first.auth_dev_signing_key is not None
    assert second.auth_dev_signing_key is not None
    assert first.auth_dev_signing_key.get_secret_value() != second.auth_dev_signing_key.get_secret_value()


def test_demo_settings_keep_a_configured_key(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("AUTH_DEV_SIGNING_KEY", "k" * 40)  # with APP_ENV unset, plain Settings() would reject this
    key = demo_settings(env_file=None).auth_dev_signing_key
    assert key is not None
    assert key.get_secret_value() == "k" * 40


def test_demo_refuses_prod_when_set(clean_env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("APP_ENV=prod\n", encoding="utf-8")
    with pytest.raises(DemoRefused):
        demo_settings(env_file=env)
    clean_env.setenv("APP_ENV", "prod")
    with pytest.raises(DemoRefused):
        demo_settings(env_file=None)


def test_demo_refuses_a_remote_openai_compatible_model(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("LLM_PROVIDER", "openai_compat")
    clean_env.setenv("LLM_BASE_URL", "https://llm.example/v1")
    clean_env.setenv("LLM_ALLOW_REMOTE", "true")
    with pytest.raises(DemoRefused):
        demo_settings(env_file=None)


@pytest.mark.parametrize("override", [{"app_env": "test"}, {"local_source_root": "elsewhere"}])
def test_the_demo_app_needs_dev_and_the_sample(override: dict[str, object]) -> None:
    settings = make_settings(**override)
    with pytest.raises(DemoRefused):
        create_demo_app(settings, MemoryCompanyBackend(settings), StubLLM())


def test_no_company_uses_the_applications_store_or_database(clean_env: pytest.MonkeyPatch) -> None:
    """The demo shows every title and clears revocations, so it must never reach what `nkrag sync` stored."""
    clean_env.setenv("OPENFGA_STORE_ID", "the-applications-store")
    clean_env.setenv("OPENFGA_AUTHORIZATION_MODEL_ID", "the-applications-model")
    settings = demo_settings(env_file=None)
    assert (settings.openfga_store_id, settings.openfga_authorization_model_id) == (None, None)
    own = company_settings(settings, "brackenfold", SAMPLE, store_id="own", model_id="model")
    assert own.database_url != settings.database_url
    assert own.openfga_store_id == "own"
