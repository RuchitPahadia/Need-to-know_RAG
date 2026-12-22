"""The companies of the demo, on the in-memory backend: isolation, the check, loading, reset and delete."""

from __future__ import annotations

import asyncio
import re
import shutil
import threading
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from api import companies as api_companies
from api.demo import create_demo_app
from core.companies import CheckedSource
from core.company_stack import OpenCompany
from core.config import Settings
from core.parsing import UnsupportedDocument, parse
from tests.company_fakes import MemoryCompanyBackend
from tests.conftest import CANARIES, SAMPLE_ALLOWED, make_settings
from tests.unit.test_bundled_companies import THEATRE_ACCESS, THEATRE_DIR, THEATRE_SLUG

SAMPLE = "brackenfold"
THEATRE = "it-theatre"
SECRET = "postgresql://admin:hunter2@db.internal/x C:/Users/someone/secret"

# A second company of another shape. `sam` is in both, and is an admin only in the sample.
ACL = """
users: [tom, sam, nora]
admins: [nora]
groups:
  crew: ["user:tom"]
documents:
  welcome.md: { viewers: ["user:*"] }
  rigging.md: { viewers: ["group:crew"] }
  pay.md: { viewers: ["user:nora"] }
"""
DOCUMENTS = {
    "welcome.md": "# Stage Door\nThe stage door opens at noon.",
    "rigging.md": "# Rigging Notes\nThe fly tower code is MST-RIG-1A2B.",
    "pay.md": "# Company Pay\nThe director is paid MST-PAY-3C4D.",
    "draft.md": "# Studio Closure\nThe studio closes in May, MST-DRF-5E6F.",
}
ORACLE = {
    "tom": {"welcome.md", "rigging.md"},
    "sam": {"welcome.md"},
    "nora": {"welcome.md", "pay.md"},
}
THEATRE_CANARIES = [
    "MST-RIG-1A2B",
    "MST-PAY-3C4D",
    "MST-DRF-5E6F",
    "Stage Door",
    "Rigging Notes",
    "Company Pay",
    "Studio Closure",
]
SAMPLE_STRINGS = [s for strings in CANARIES.values() for s in strings] + ["Employee Handbook"]


def write_theatre(directory: Path, name: str = THEATRE) -> Path:
    root = directory / name
    (root / "docs").mkdir(parents=True)
    (root / "acl.yaml").write_text(ACL, encoding="utf-8")
    for path, text in DOCUMENTS.items():
        (root / "docs" / path).write_text(text, encoding="utf-8")
    return root


# ---------------------------------------------------------------- helpers, also used by the integration test
async def item(client: httpx.AsyncClient, slug: str) -> dict[str, Any]:
    r = await client.get("/companies")
    assert r.status_code == 200, r.text
    found: dict[str, Any] = next(c for c in r.json()["companies"] if c["slug"] == slug)
    return found


async def check(client: httpx.AsyncClient, slug: str) -> dict[str, Any]:
    r = await client.get(f"/companies/{slug}/check")
    assert r.status_code == 200, r.text
    body: dict[str, Any] = r.json()
    return body


async def settled(client: httpx.AsyncClient, slug: str) -> dict[str, Any]:
    async with asyncio.timeout(60):
        while (found := await item(client, slug))["state"] == "loading":  # noqa: ASYNC110 (over HTTP, no event)
            await asyncio.sleep(0.02)
    return found


async def start_load(client: httpx.AsyncClient, slug: str) -> httpx.Response:
    fingerprint = (await check(client, slug))["fingerprint"]
    return await client.post(f"/companies/{slug}/load", json={"fingerprint": fingerprint})


async def load(client: httpx.AsyncClient, slug: str) -> dict[str, Any]:
    r = await start_load(client, slug)
    assert r.status_code == 202, r.text
    assert r.json()["state"] == "loading"
    return await settled(client, slug)


async def bearer(client: httpx.AsyncClient, slug: str, user: str) -> dict[str, str]:
    r = await client.post(f"/c/{slug}/dev/token", json={"user_id": user})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def board(client: httpx.AsyncClient, slug: str, admin: str) -> dict[str, Any]:
    r = await client.get(f"/c/{slug}/board", headers=await bearer(client, slug, admin))
    assert r.status_code == 200, r.text
    body: dict[str, Any] = r.json()
    return body


def allowed(view: dict[str, Any]) -> dict[str, set[str]]:
    """Of a board or a check: who opens which paths."""
    paths = {d["id"]: d["path"] for d in view["documents"]}
    out: dict[str, set[str]] = {p["id"]: set() for p in view["people"]}
    for a in view["access"]:
        out[a["user_id"]].add(paths[a["document_id"]])
    return out


def doc_of(view: dict[str, Any], path: str) -> str:
    found: str = next(d["id"] for d in view["documents"] if d["path"] == path)
    return found


@dataclass(frozen=True)
class Side:
    slug: str
    admin: str
    strings: list[str]  # canaries and titles of this company only
    questions: list[str]  # bait for the other company: what this one's documents say


async def assert_isolated(client: httpx.AsyncClient, one: Side, other: Side) -> None:
    """Both companies open. For every person, both ways: nothing of one can be reached from the other."""
    boards = {s.slug: await board(client, s.slug, s.admin) for s in (one, other)}
    for here, there in ((one, other), (other, one)):
        mine, theirs = boards[here.slug], boards[there.slug]
        foreign = there.strings + [d["id"] for d in theirs["documents"]]
        their_ids = {d["id"] for d in theirs["documents"]}
        my_ids = {d["id"] for d in mine["documents"]}
        assert their_ids
        assert not their_ids & my_ids

        def clean(r: httpx.Response, foreign: list[str] = foreign) -> None:
            leaked = [s for s in foreign if s in r.text]
            assert not leaked, (r.request.url, leaked)

        for person in mine["people"]:
            token = await bearer(client, here.slug, person["id"])
            a_document = next(iter(their_ids))
            for method, url, body in (
                ("POST", "query", {"question": there.questions[0]}),
                ("GET", f"documents/{a_document}", None),
                ("GET", "board", None),
                ("POST", "reset", None),
                ("POST", "admin/acl/revoke", {"user_id": person["id"], "document_id": a_document}),
                ("POST", "admin/groups/remove-member", {"user_id": person["id"], "group": "crew"}),
                ("POST", "admin/sync", None),
            ):
                r = await client.request(method, f"/c/{there.slug}/{url}", json=body, headers=token)
                assert r.status_code == (404 if url == "admin/sync" else 401), (url, r.text)
                clean(r, there.strings)

            for question in there.questions:
                r = await client.post(f"/c/{here.slug}/query", json={"question": question, "k": 20}, headers=token)
                assert r.status_code == 200, r.text
                clean(r)
                assert {c["document_id"] for c in r.json()["citations"]} <= my_ids

            missing = await client.get(f"/c/{here.slug}/documents/{uuid4()}", headers=token)
            for doc_id in their_ids:
                r = await client.get(f"/c/{here.slug}/documents/{doc_id}", headers=token)
                assert (r.status_code, r.json()) == (404, missing.json())

            r = await client.get(f"/c/{here.slug}/board", headers=token)
            assert r.status_code == (200 if person["admin"] else 403)
            clean(r)

        admin = await bearer(client, here.slug, here.admin)
        for doc_id in their_ids:
            r = await client.post(
                f"/c/{here.slug}/admin/acl/revoke", json={"user_id": here.admin, "document_id": doc_id}, headers=admin
            )
            assert r.status_code == 404, r.text
            clean(r)
        clean(await client.get(f"/companies/{here.slug}/check"))
    assert {s.slug: await board(client, s.slug, s.admin) for s in (one, other)} == boards


SIDES = (
    Side(SAMPLE, "sam", SAMPLE_STRINGS, ["What are the salary bands for a Senior Engineer?", "What is Kestrel?"]),
    Side(THEATRE, "nora", THEATRE_CANARIES, list(DOCUMENTS.values())),
)


def copy_bundled_theatre(directory: Path) -> Path:
    return Path(shutil.copytree(THEATRE_DIR, directory / THEATRE_SLUG))


async def bundled_sides(client: httpx.AsyncClient, root: Path) -> tuple[Side, Side]:
    """The pair that comes with the repository: the theatre's canaries and titles are read from its copy."""
    texts = [p.read_text(encoding="utf-8") for p in sorted((root / "docs").rglob("*.*"))]
    canaries = [c for text in texts for c in re.findall(r"MST-[A-Z]{3}-[0-9A-Z]{4}", text)]
    assert canaries
    titles = [d["title"] for d in (await check(client, THEATRE_SLUG))["documents"]]
    return SIDES[0], Side(THEATRE_SLUG, "nora", canaries + titles, texts)


# ---------------------------------------------------------------- fixtures
@dataclass
class Demo:
    app: FastAPI
    client: httpx.AsyncClient
    backend: MemoryCompanyBackend
    folder: Path  # the theatre's

    def gate_open(self, monkeypatch: pytest.MonkeyPatch) -> tuple[asyncio.Event, asyncio.Event]:
        """Hold the next `backend.open` until the second event is set; the first says it has started."""
        entered, release = asyncio.Event(), asyncio.Event()
        real = self.backend.open

        async def held(slug: str, root: Path) -> OpenCompany:
            entered.set()
            await release.wait()
            return await real(slug, root)

        monkeypatch.setattr(self.backend, "open", held)
        return entered, release


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return make_settings(companies_dir=str(tmp_path / "companies"))


@pytest.fixture
async def demo(settings: Settings, tmp_path: Path) -> AsyncIterator[Demo]:
    folder = write_theatre(tmp_path / "companies")
    backend = MemoryCompanyBackend(settings)
    app = create_demo_app(settings, backend, backend.llm)
    await app.state.host.start()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8000") as client:
        yield Demo(app, client, backend, folder)
    await app.state.host.close()


async def revoke(demo: Demo, user: str, path: str) -> None:
    admin = await bearer(demo.client, THEATRE, "nora")
    doc_id = doc_of(await board(demo.client, THEATRE, "nora"), path)
    r = await demo.client.post(
        f"/c/{THEATRE}/admin/acl/revoke", json={"user_id": user, "document_id": doc_id}, headers=admin
    )
    assert r.status_code == 200, r.text


async def reset(demo: Demo) -> httpx.Response:
    return await demo.client.post(f"/c/{THEATRE}/reset", headers=await bearer(demo.client, THEATRE, "nora"))


# ---------------------------------------------------------------- listing and check
async def test_the_list_has_the_sample_first_and_says_what_is_open(demo: Demo) -> None:
    r = await demo.client.get("/companies")
    body = r.json()
    assert (body["provider"], body["model"]) == ("stub", None)
    sample, theatre = body["companies"]
    assert set(sample) == set(api_companies.Item.model_fields)
    assert (sample["slug"], sample["state"], sample["folder"], sample["stored"]) == (SAMPLE, "open", True, True)
    assert sample["admin"] == "sam"
    assert theatre == {
        "slug": THEATRE,
        "name": THEATRE,
        "state": "closed",
        "folder": True,
        "stored": False,
        "admin": None,
        "progress": None,
        "error": None,
        "unread": [],
        "questions": [],
    }


async def test_a_folder_that_takes_the_samples_name_does_not_take_its_state(demo: Demo) -> None:
    write_theatre(demo.folder.parent, "Brackenfold")
    found = [c for c in (await demo.client.get("/companies")).json()["companies"] if c["slug"] == SAMPLE]
    assert [(c["state"], c["stored"], c["admin"]) for c in found] == [("open", True, "sam"), ("closed", False, None)]
    assert found[0]["error"] is None
    assert "rename this folder" in found[1]["error"]


async def test_stored_data_without_a_folder_can_only_be_deleted(demo: Demo) -> None:
    await load(demo.client, THEATRE)
    await demo.app.state.host.close()
    shutil.rmtree(demo.folder)
    gone = await item(demo.client, THEATRE)
    assert (gone["folder"], gone["stored"], gone["state"], gone["name"]) == (False, True, "closed", THEATRE)
    assert (await demo.client.get(f"/companies/{THEATRE}/check")).status_code == 404
    r = await demo.client.post(f"/companies/{THEATRE}/load", json={"fingerprint": "x"})
    assert r.status_code == 404
    r = await demo.client.delete(f"/companies/{THEATRE}/data")
    assert r.status_code == 200, r.text
    assert (r.json()["folder"], r.json()["stored"]) == (False, False)
    assert THEATRE not in demo.backend.data


async def test_the_check_is_what_opens(demo: Demo) -> None:
    checked = await check(demo.client, THEATRE)
    assert (checked["can_load"], checked["changes"]) == (True, None)
    assert allowed(checked) == ORACLE
    assert checked["everyone"] == [doc_of(checked, "welcome.md")]
    assert checked["nobody"] == [doc_of(checked, "draft.md")]
    assert THEATRE not in demo.backend.data  # looking stores nothing

    assert (await load(demo.client, THEATRE))["state"] == "open"
    assert allowed(await board(demo.client, THEATRE, "nora")) == ORACLE
    assert allowed(await check(demo.client, SAMPLE)) == SAMPLE_ALLOWED


# ---------------------------------------------------------------- isolation
async def test_two_open_companies_share_nothing(demo: Demo) -> None:
    await load(demo.client, THEATRE)
    await assert_isolated(demo.client, *SIDES)
    r = await demo.client.get(f"/c/{THEATRE}/board", headers=await bearer(demo.client, THEATRE, "sam"))
    assert r.status_code == 403  # an admin of the sample is not one here


async def test_the_bundled_companies_open_as_written_and_share_nothing(demo: Demo) -> None:
    root = copy_bundled_theatre(demo.folder.parent)
    sides = await bundled_sides(demo.client, root)
    checked = await check(demo.client, THEATRE_SLUG)
    assert (await load(demo.client, THEATRE_SLUG))["unread"] == []
    assert allowed(checked) == allowed(await board(demo.client, THEATRE_SLUG, "nora")) == THEATRE_ACCESS
    await assert_isolated(demo.client, *sides)


@pytest.mark.parametrize("path", ["admin/sync", "admin/sync/"])
async def test_no_company_can_be_synced_over_http(demo: Demo, path: str) -> None:
    r = await demo.client.post(f"/c/{SAMPLE}/{path}", headers=await bearer(demo.client, SAMPLE, "sam"))
    assert r.status_code == 404


async def test_a_company_that_is_not_open_is_not_found(demo: Demo) -> None:
    for url in (f"/c/{THEATRE}/dev/token", f"/c/{THEATRE}/query", "/c/nowhere/query", "/c//query"):
        r = await demo.client.post(url, json={"user_id": "sam"})
        assert (r.status_code, r.json()) == (404, {"detail": api_companies.NOT_OPEN})


# ---------------------------------------------------------------- loading
async def test_load_needs_a_known_company_a_fitting_folder_and_the_checked_fingerprint(demo: Demo) -> None:
    client = demo.client
    assert (await client.post("/companies/nowhere/load", json={"fingerprint": "x"})).status_code == 404
    assert (await client.get("/companies/nowhere/check")).status_code == 404

    r = await client.post(f"/companies/{THEATRE}/load", json={"fingerprint": "x"})
    assert (r.status_code, r.json()) == (409, {"detail": api_companies.CHANGED})

    r = await client.post(f"/companies/{THEATRE}/load", json={"surprise": SECRET})
    assert (r.status_code, r.json()) == (422, {"detail": "The request is not valid."})

    (demo.folder / "acl.yaml").write_text(ACL.replace("admins: [nora]", "admins: []"), encoding="utf-8")
    r = await client.post(f"/companies/{THEATRE}/load", json={"fingerprint": "x"})
    assert r.status_code == 422
    assert "no admin" in r.json()["detail"]
    assert THEATRE not in demo.backend.data


async def test_an_edit_after_the_check_changes_nothing(demo: Demo) -> None:
    fingerprint = (await check(demo.client, THEATRE))["fingerprint"]
    (demo.folder / "docs" / "pay.md").write_text("# Company Pay\nEdited.", encoding="utf-8")
    r = await demo.client.post(f"/companies/{THEATRE}/load", json={"fingerprint": fingerprint})
    assert r.status_code == 409
    assert THEATRE not in demo.backend.data


async def test_two_loads_at_once_are_one(demo: Demo, monkeypatch: pytest.MonkeyPatch) -> None:
    entered, release = demo.gate_open(monkeypatch)
    body = {"fingerprint": (await check(demo.client, THEATRE))["fingerprint"]}
    url = f"/companies/{THEATRE}/load"
    answers = await asyncio.gather(demo.client.post(url, json=body), demo.client.post(url, json=body))
    assert sorted(r.status_code for r in answers) == [202, 409]
    await entered.wait()
    loading = await item(demo.client, THEATRE)
    assert (loading["state"], loading["progress"]) == ("loading", {"done": 0, "total": 4})
    assert (await demo.client.delete(f"/companies/{THEATRE}/data")).status_code == 409
    assert (await demo.client.post(f"/c/{THEATRE}/dev/token", json={"user_id": "nora"})).status_code == 404
    release.set()
    done = await settled(demo.client, THEATRE)
    assert (done["state"], done["progress"], done["error"]) == ("open", None, None)
    assert demo.backend.open_slugs.count(THEATRE) == 1


async def test_an_edit_in_the_middle_of_a_first_load_leaves_the_company_closed(
    demo: Demo, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered, release = demo.gate_open(monkeypatch)
    assert (await start_load(demo.client, THEATRE)).status_code == 202
    await entered.wait()
    (demo.folder / "docs" / "rigging.md").write_text("# Rigging Notes\nEdited.", encoding="utf-8")
    release.set()
    failed = await settled(demo.client, THEATRE)
    assert (failed["state"], failed["error"]) == ("closed", api_companies.CHANGED_WHILE_LOADING)
    assert (failed["stored"], failed["admin"]) == (True, None)
    assert demo.backend.open_slugs == [SAMPLE]
    assert (await demo.client.post(f"/c/{THEATRE}/dev/token", json={"user_id": "nora"})).status_code == 404

    again = await load(demo.client, THEATRE)
    assert (again["state"], again["error"]) == ("open", None)


async def test_a_reload_that_fails_stays_open_and_reset_asks_for_a_new_check(
    demo: Demo, monkeypatch: pytest.MonkeyPatch
) -> None:
    await load(demo.client, THEATRE)
    services = demo.app.state.host.served_app(THEATRE).state.services

    async def broken(*_: Any, **__: Any) -> Any:
        raise RuntimeError(SECRET)

    with monkeypatch.context() as patched:
        patched.setattr(services.ingest, "sync", broken)
        after = await load(demo.client, THEATRE)
    assert (after["state"], after["error"], after["admin"]) == ("open", api_companies.LOAD_FAILED, "nora")
    assert allowed(await board(demo.client, THEATRE, "nora")) == ORACLE
    r = await reset(demo)
    assert r.status_code == 409
    assert "check for changes" in r.json()["detail"]

    assert (await load(demo.client, THEATRE))["error"] is None
    assert (await reset(demo)).status_code == 200


async def test_an_error_never_says_what_the_backend_said(demo: Demo, monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(*_: Any) -> Any:
        raise OSError(SECRET)

    with monkeypatch.context() as patched:
        patched.setattr(demo.backend, "open", broken)
        failed = await load(demo.client, THEATRE)
    assert (failed["state"], failed["error"]) == ("closed", api_companies.LOAD_FAILED)

    with monkeypatch.context() as patched:
        patched.setattr(demo.backend, "stored_slugs", broken)
        r = await demo.client.get("/companies")
        assert (r.status_code, r.json()) == (503, {"detail": api_companies.UNAVAILABLE})


async def test_a_document_that_cannot_be_read_is_listed_and_the_rest_opens(demo: Demo) -> None:
    (demo.folder / "docs" / "broken.pdf").write_bytes(b"not a pdf")
    opened = await load(demo.client, THEATRE)
    assert (opened["state"], opened["error"]) == ("open", None)
    assert [u["path"] for u in opened["unread"]] == ["broken.pdf"]
    assert allowed(await board(demo.client, THEATRE, "nora")) == ORACLE
    assert (await reset(demo)).status_code == 200


async def test_loading_an_open_company_applies_the_changes_and_keeps_revocations(demo: Demo) -> None:
    await load(demo.client, THEATRE)
    await revoke(demo, "nora", "pay.md")
    (demo.folder / "docs" / "new.md").write_text("# Cue Sheet\nThirty cues.", encoding="utf-8")
    checked = await check(demo.client, THEATRE)
    assert checked["changes"]["documents_added"] == ["Cue Sheet"]
    assert checked["changes"]["gained"] == []  # the key taken away does not come back
    assert checked["changes"]["lost"] == []

    assert (await load(demo.client, THEATRE))["state"] == "open"
    after = await board(demo.client, THEATRE, "nora")
    assert allowed(after)["nora"] == {"welcome.md"}
    assert "new.md" in {d["path"] for d in after["documents"]}


@pytest.mark.parametrize("edit", ["docs/rigging.md", "acl.yaml"])
async def test_an_edit_after_opening_makes_reset_change_nothing(demo: Demo, edit: str) -> None:
    await load(demo.client, THEATRE)
    await revoke(demo, "nora", "pay.md")
    before = await board(demo.client, THEATRE, "nora")
    overrides = await demo.backend.data[THEATRE].store.list_overrides()
    assert overrides

    path = demo.folder / edit
    text = path.read_text(encoding="utf-8")
    widened = text.replace('["user:nora"]', '["user:nora", "user:tom"]') if edit == "acl.yaml" else text + "More.\n"
    path.write_text(widened, encoding="utf-8")
    r = await reset(demo)
    assert r.status_code == 409, r.text
    assert await demo.backend.data[THEATRE].store.list_overrides() == overrides
    assert await board(demo.client, THEATRE, "nora") == before

    if edit == "acl.yaml":
        path.write_text("users: [", encoding="utf-8")
    else:
        path.unlink()
    assert (await reset(demo)).status_code in (409, 422)
    assert await board(demo.client, THEATRE, "nora") == before


async def test_a_revocation_holds_after_reopening_on_an_empty_authz_store(demo: Demo) -> None:
    await load(demo.client, THEATRE)
    await revoke(demo, "nora", "pay.md")
    revoked = await board(demo.client, THEATRE, "nora")
    await demo.app.state.host.close()
    demo.backend.forget_authz(THEATRE)

    assert (await item(demo.client, THEATRE))["state"] == "closed"
    await load(demo.client, THEATRE)
    after = await board(demo.client, THEATRE, "nora")
    assert allowed(after) == allowed(revoked) == {**ORACLE, "nora": {"welcome.md"}}


async def test_stopping_cancels_a_running_load_and_closes_what_it_opened(
    demo: Demo, monkeypatch: pytest.MonkeyPatch
) -> None:
    syncing = asyncio.Event()
    real = demo.backend.open

    async def slow(slug: str, root: Path) -> OpenCompany:
        opened = await real(slug, root)

        async def never(*_: Any, **__: Any) -> Any:
            syncing.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(opened.services.ingest, "sync", never)
        return opened

    monkeypatch.setattr(demo.backend, "open", slow)
    assert (await start_load(demo.client, THEATRE)).status_code == 202
    await syncing.wait()
    async with demo.app.router.lifespan_context(demo.app):
        pass
    assert demo.backend.open_slugs == []
    assert (await item(demo.client, THEATRE))["state"] == "closed"


# ---------------------------------------------------------------- delete
async def test_delete_removes_one_company_and_old_tokens_stop_working(demo: Demo) -> None:
    await load(demo.client, THEATRE)
    old = await bearer(demo.client, THEATRE, "nora")
    r = await demo.client.delete(f"/companies/{THEATRE}/data")
    assert r.status_code == 200, r.text
    assert (r.json()["state"], r.json()["stored"], r.json()["admin"]) == ("closed", False, None)
    assert THEATRE not in demo.backend.data
    assert demo.backend.open_slugs == [SAMPLE]
    assert (demo.folder / "acl.yaml").is_file()
    assert (await demo.client.get(f"/c/{THEATRE}/board", headers=old)).status_code == 404
    assert allowed(await board(demo.client, SAMPLE, "sam")) == SAMPLE_ALLOWED

    await load(demo.client, THEATRE)
    assert (await demo.client.get(f"/c/{THEATRE}/board", headers=old)).status_code == 401


async def test_a_failed_delete_leaves_the_company_closed_and_can_be_run_again(demo: Demo) -> None:
    await load(demo.client, THEATRE)
    demo.backend.fail_delete = True
    r = await demo.client.delete(f"/companies/{THEATRE}/data")
    assert (r.status_code, r.json()) == (500, {"detail": api_companies.DELETE_FAILED})
    left = await item(demo.client, THEATRE)
    assert (left["state"], left["stored"]) == ("closed", True)
    assert (await demo.client.post(f"/c/{THEATRE}/dev/token", json={"user_id": "nora"})).status_code == 404

    demo.backend.fail_delete = False
    assert (await demo.client.delete(f"/companies/{THEATRE}/data")).status_code == 200
    assert THEATRE not in demo.backend.data


@pytest.mark.parametrize("slug", ["nowhere", "No%20Such", "..."])
async def test_delete_of_an_unknown_company_is_not_found(demo: Demo, slug: str) -> None:
    assert (await demo.client.delete(f"/companies/{slug}/data")).status_code == 404


# ---------------------------------------------------------------- what may no longer be served
async def answers(demo: Demo, user: str, secret: str) -> bool:
    r = await demo.client.post(
        f"/c/{THEATRE}/query",
        json={"question": "director paid", "k": 20},
        headers=await bearer(demo.client, THEATRE, user),
    )
    assert r.status_code == 200, r.text
    return secret in r.text


UNREADABLE = {"not-utf8": b"\xff\xfe redacted", "oversized": b"redacted " * 1000}
WIDER = ACL.replace('crew: ["user:tom"]', 'crew: ["user:tom", "user:sam"]').replace(
    'pay.md: { viewers: ["user:nora"] }', 'pay.md: { viewers: ["user:nora", "group:crew"] }'
)


@pytest.fixture
def small(settings: Settings) -> None:
    settings.max_document_bytes = 4096


@pytest.mark.usefixtures("small")
@pytest.mark.parametrize("bad", UNREADABLE)
@pytest.mark.parametrize("fails", [False, True], ids=["loads", "fails-too"])
async def test_a_document_that_became_unreadable_is_no_longer_served(
    demo: Demo, monkeypatch: pytest.MonkeyPatch, bad: str, fails: bool
) -> None:
    await load(demo.client, THEATRE)
    assert await answers(demo, "nora", "MST-PAY-3C4D")
    (demo.folder / "docs" / "pay.md").write_bytes(UNREADABLE[bad])
    (demo.folder / "acl.yaml").write_text(WIDER, encoding="utf-8")
    checked = await check(demo.client, THEATRE)
    assert any("pay.md" in w and "will not be loaded" in w for w in checked["warnings"])
    assert "pay.md" not in {d["path"] for d in checked["documents"]}
    assert checked["changes"]["documents_removed"] == ["Company Pay"]

    services = demo.app.state.host.served_app(THEATRE).state.services

    async def broken(*_: Any, **__: Any) -> Any:
        raise RuntimeError(SECRET)

    if fails:
        monkeypatch.setattr(services.ingest, "sync", broken)
    after = await load(demo.client, THEATRE)
    assert (after["state"], after["error"] is None) == ("open", not fails)
    for user in ("tom", "sam", "nora"):
        assert not await answers(demo, user, "MST-PAY-3C4D"), user
    if not fails:
        assert [u["path"] for u in after["unread"]] == ["pay.md"]
        assert allowed(await board(demo.client, THEATRE, "nora")) == allowed(checked)
        again = (await check(demo.client, THEATRE))["changes"]
        assert not any(again.values()), again


@pytest.mark.usefixtures("small")
@pytest.mark.parametrize("bad", UNREADABLE)
@pytest.mark.parametrize("closed", [False, True], ids=["open", "closed"])
async def test_another_folder_of_the_same_slug_inherits_no_text(demo: Demo, bad: str, closed: bool) -> None:
    await load(demo.client, THEATRE)
    if closed:
        await demo.app.state.host.close()
    shutil.rmtree(demo.folder)
    other = write_theatre(demo.folder.parent, "it theatre")
    (other / "docs" / "pay.md").write_bytes(UNREADABLE[bad])
    (other / "company.yaml").write_text("name: Firm B\n", encoding="utf-8")

    listed = await item(demo.client, THEATRE)
    assert (listed["name"], listed["state"], listed["admin"]) == ("Firm B", "closed", None)
    assert (await demo.client.post(f"/c/{THEATRE}/dev/token", json={"user_id": "nora"})).status_code == 404
    assert (await load(demo.client, THEATRE))["state"] == "open"
    assert not await answers(demo, "nora", "MST-PAY-3C4D")


async def test_a_company_whose_folder_is_gone_is_no_longer_served(demo: Demo) -> None:
    await load(demo.client, THEATRE)
    headers = await bearer(demo.client, THEATRE, "nora")
    shutil.rmtree(demo.folder)
    gone = await item(demo.client, THEATRE)
    assert (gone["state"], gone["folder"], gone["stored"]) == ("closed", False, True)
    assert (await demo.client.get(f"/c/{THEATRE}/board", headers=headers)).status_code == 404
    assert THEATRE not in demo.backend.open_slugs


async def test_a_title_edit_is_listed_and_applied(demo: Demo) -> None:
    await load(demo.client, THEATRE)
    renamed = ACL.replace('viewers: ["group:crew"] }', 'viewers: ["group:crew"], title: "Fly Tower" }')
    (demo.folder / "acl.yaml").write_text(renamed, encoding="utf-8")
    assert (await check(demo.client, THEATRE))["changes"]["documents_edited"] == ["Fly Tower"]
    assert (await load(demo.client, THEATRE))["error"] is None
    assert "Fly Tower" in {d["title"] for d in (await board(demo.client, THEATRE, "nora"))["documents"]}
    assert not any((await check(demo.client, THEATRE))["changes"].values())


async def test_an_edit_that_moves_no_document_is_still_a_change(demo: Demo) -> None:
    await load(demo.client, THEATRE)
    assert not any((await check(demo.client, THEATRE))["changes"].values())

    (demo.folder / "acl.yaml").write_text(ACL.replace("admins: [nora]", "admins: [tom]"), encoding="utf-8")
    changes = (await check(demo.client, THEATRE))["changes"]
    assert (changes["admins_added"], changes["admins_removed"]) == (["tom"], ["nora"])
    assert changes["not_loaded"]

    cast = ACL.replace("groups:\n", 'groups:\n  cast: ["user:sam"]\n')
    (demo.folder / "acl.yaml").write_text(cast, encoding="utf-8")
    changes = (await check(demo.client, THEATRE))["changes"]
    assert (changes["admins_added"], changes["gained"], changes["not_loaded"]) == ([], [], True)
    await load(demo.client, THEATRE)
    assert not any((await check(demo.client, THEATRE))["changes"].values())


async def test_nothing_else_runs_on_a_company_during_a_reset(demo: Demo, monkeypatch: pytest.MonkeyPatch) -> None:
    await load(demo.client, THEATRE)
    body = {"fingerprint": (await check(demo.client, THEATRE))["fingerprint"]}
    admin = await bearer(demo.client, THEATRE, "nora")
    services = demo.app.state.host.served_app(THEATRE).state.services
    entered, release = asyncio.Event(), asyncio.Event()
    real = services.ingest.sync

    async def held(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        await release.wait()
        return await real(*args, **kwargs)

    monkeypatch.setattr(services.ingest, "sync", held)
    running = asyncio.create_task(demo.client.post(f"/c/{THEATRE}/reset", headers=admin))
    await entered.wait()
    try:
        assert (await demo.client.post(f"/companies/{THEATRE}/load", json=body)).status_code == 409
        assert (await demo.client.delete(f"/companies/{THEATRE}/data")).status_code == 409
        assert (await demo.client.post(f"/c/{THEATRE}/reset", headers=admin)).status_code == 409
    finally:
        release.set()
    assert (await running).status_code == 200


async def test_nothing_else_runs_on_a_company_during_a_delete(demo: Demo, monkeypatch: pytest.MonkeyPatch) -> None:
    await load(demo.client, THEATRE)
    body = {"fingerprint": (await check(demo.client, THEATRE))["fingerprint"]}
    entered, release = asyncio.Event(), asyncio.Event()
    real = demo.backend.delete

    async def held(slug: str) -> None:
        entered.set()
        await release.wait()
        await real(slug)

    monkeypatch.setattr(demo.backend, "delete", held)
    running = asyncio.create_task(demo.client.delete(f"/companies/{THEATRE}/data"))
    await entered.wait()
    try:
        assert (await demo.client.post(f"/companies/{THEATRE}/load", json=body)).status_code == 409
        assert (await demo.client.delete(f"/companies/{THEATRE}/data")).status_code == 409
    finally:
        release.set()
    assert (await running).status_code == 200
    assert THEATRE not in demo.backend.data


async def test_a_document_only_the_load_cannot_parse_is_dropped_and_fails_it(
    demo: Demo, monkeypatch: pytest.MonkeyPatch
) -> None:
    await load(demo.client, THEATRE)
    (demo.folder / "docs" / "pay.md").write_text("# Company Pay\nRedacted.", encoding="utf-8")
    (demo.folder / "acl.yaml").write_text(WIDER, encoding="utf-8")
    real = parse

    def short_of_memory(data: bytes, mime: str) -> Any:
        if b"Redacted" in data:  # pypdf's errors, MemoryError too, all end up as this
            raise UnsupportedDocument("could not parse")
        return real(data, mime)

    monkeypatch.setattr("core.ingest.parse", short_of_memory)
    after = await load(demo.client, THEATRE)
    assert after["error"] is not None
    assert "try again" in after["error"]
    for user in ("tom", "sam", "nora"):
        assert not await answers(demo, user, "MST-PAY-3C4D"), user


# `sam` joins the crew, who open rigging.md, in the same edit that changes what rigging.md says or is called.
WITH_SAM = ACL.replace('crew: ["user:tom"]', 'crew: ["user:tom", "user:sam"]')
RENAMED = WITH_SAM.replace('viewers: ["group:crew"] }', 'viewers: ["group:crew"], title: "Fly Tower" }')


@pytest.mark.parametrize(
    ("acl", "text", "old"),
    [
        (WITH_SAM, "# Rigging Notes\nRedacted.", "MST-RIG-1A2B"),
        (RENAMED, DOCUMENTS["rigging.md"], '"title":"Rigging Notes"'),
    ],
    ids=["text", "title"],
)
@pytest.mark.parametrize("how", ["loads", "saved-again", "embedder-fails"])
async def test_nobody_reads_what_the_folder_no_longer_holds_during_or_after_a_reload(
    demo: Demo, monkeypatch: pytest.MonkeyPatch, acl: str, text: str, old: str, how: str
) -> None:
    await load(demo.client, THEATRE)
    rigging = demo.folder / "docs" / "rigging.md"
    rigging.write_text(text, encoding="utf-8")
    (demo.folder / "acl.yaml").write_text(acl, encoding="utf-8")
    body = {"fingerprint": (await check(demo.client, THEATRE))["fingerprint"]}
    entered, release = threading.Event(), threading.Event()
    real = CheckedSource.fetch

    def held(source: CheckedSource, entry: Any) -> Any:
        entered.set()  # every grant to a person or a group is written by now
        assert release.wait(30)
        if how == "saved-again" and entry.ref.source_doc_id == "rigging.md":
            rigging.write_text(text + " Saved again.", encoding="utf-8")
        return real(source, entry)

    def broken(*_: Any) -> Any:
        raise MemoryError

    monkeypatch.setattr(CheckedSource, "fetch", held)
    if how == "embedder-fails":
        monkeypatch.setattr(demo.backend.embedder, "embed_documents", broken)
    assert (await demo.client.post(f"/companies/{THEATRE}/load", json=body)).status_code == 202
    try:
        assert await asyncio.to_thread(entered.wait, 30)
        for user in ("tom", "sam"):
            assert not await answers(demo, user, old), user
        assert await answers(demo, "sam", "stage door")  # what did not change stays available
    finally:
        release.set()
    after = await settled(demo.client, THEATRE)
    # A title alone needs a new embedding too, so both edits reach the embedder.
    assert (after["state"], after["error"] is None) == ("open", how == "loads")
    for user in ("tom", "sam"):
        assert not await answers(demo, user, old), user


async def test_a_key_taken_away_stays_away_from_an_edited_document(demo: Demo) -> None:
    await load(demo.client, THEATRE)
    await revoke(demo, "nora", "pay.md")
    (demo.folder / "docs" / "pay.md").write_text("# Company Pay\nThe director is paid MST-PAY-9Z8Y.", encoding="utf-8")
    assert (await load(demo.client, THEATRE))["error"] is None
    assert "pay.md" not in allowed(await board(demo.client, THEATRE, "nora"))["nora"]
    assert not await answers(demo, "nora", "MST-PAY-9Z8Y")


async def test_a_failed_reload_names_the_admin_it_left_behind(demo: Demo, monkeypatch: pytest.MonkeyPatch) -> None:
    await load(demo.client, THEATRE)
    (demo.folder / "acl.yaml").write_text(ACL.replace("admins: [nora]", "admins: [tom]"), encoding="utf-8")
    (demo.folder / "docs" / "welcome.md").write_text("# Stage Door\nNow at one.", encoding="utf-8")

    def broken(*_: Any) -> Any:
        raise MemoryError

    monkeypatch.setattr(demo.backend.embedder, "embed_documents", broken)
    after = await load(demo.client, THEATRE)
    assert (after["state"], after["admin"]) == ("open", "tom")
    assert after["error"] is not None
    await board(demo.client, THEATRE, "tom")


async def test_a_companies_folder_that_cannot_be_listed_retires_nothing(
    demo: Demo, monkeypatch: pytest.MonkeyPatch
) -> None:
    await load(demo.client, THEATRE)
    real = Path.iterdir

    def unreadable(path: Path) -> Any:
        if path == demo.folder.parent:
            raise PermissionError(SECRET)
        return real(path)

    with monkeypatch.context() as patched:
        patched.setattr(Path, "iterdir", unreadable)
        r = await demo.client.get("/companies")
        assert (r.status_code, r.json()) == (500, {"detail": api_companies.UNLISTED})
    assert (await item(demo.client, THEATRE))["state"] == "open"


async def test_a_listing_read_before_a_load_does_not_close_what_it_opened(
    demo: Demo, monkeypatch: pytest.MonkeyPatch
) -> None:
    await load(demo.client, THEATRE)
    entered, release = asyncio.Event(), asyncio.Event()
    real = demo.backend.stored_slugs

    async def slow_once() -> set[str]:
        if not entered.is_set():
            entered.set()
            await release.wait()
        return await real()

    monkeypatch.setattr(demo.backend, "stored_slugs", slow_once)
    listing = asyncio.create_task(demo.client.get("/companies"))
    await entered.wait()
    try:
        shutil.rmtree(demo.folder)
        write_theatre(demo.folder.parent, "it theatre")
        assert (await load(demo.client, THEATRE))["state"] == "open"
    finally:
        release.set()
    await listing
    assert demo.app.state.host.served_app(THEATRE) is not None


@pytest.mark.parametrize("request_", ["check", "load"])
@pytest.mark.parametrize("swap", [None, "It Theatre"])
async def test_a_check_or_load_also_retires_a_company_whose_folder_left(
    demo: Demo, request_: str, swap: str | None
) -> None:
    # Not only the list: a page or script that never lists must not keep the old company served.
    await load(demo.client, THEATRE)
    nora = await bearer(demo.client, THEATRE, "nora")
    shutil.rmtree(demo.folder)
    if swap:
        (write_theatre(demo.folder.parent, swap) / "acl.yaml").write_text("users: [nora\n", encoding="utf-8")
    if request_ == "check":
        r = await demo.client.get(f"/companies/{THEATRE}/check")
        assert r.status_code == (200 if swap else 404), r.text
    else:
        r = await demo.client.post(f"/companies/{THEATRE}/load", json={"fingerprint": "old"})
        assert r.status_code == (422 if swap else 404), r.text
    r = await demo.client.post(f"/c/{THEATRE}/query", headers=nora, json={"question": "What is the director paid?"})
    assert r.status_code == 404
    assert "MST-PAY" not in r.text


async def test_a_folder_that_may_not_be_read_only_affects_itself(demo: Demo, monkeypatch: pytest.MonkeyPatch) -> None:
    locked = write_theatre(demo.folder.parent, "locked")
    real = Path.is_file

    def is_file(self: Path, *args: Any, **kwargs: Any) -> bool:
        if locked in self.parents:
            raise PermissionError(5, "Access is denied")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "is_file", is_file)
    assert (await item(demo.client, "locked"))["folder"]
    blocked = await check(demo.client, "locked")
    assert (blocked["problems"], blocked["can_load"]) == (["The folder could not be read."], False)
    assert (await load(demo.client, THEATRE))["state"] == "open"


async def test_a_failed_reload_says_that_edited_documents_are_hidden(
    demo: Demo, monkeypatch: pytest.MonkeyPatch
) -> None:
    await load(demo.client, THEATRE)
    pay = demo.folder / "docs" / "pay.md"
    pay.write_text("# Company Pay\nRedacted.", encoding="utf-8")
    fetch = CheckedSource.fetch

    def edited_again(self: CheckedSource, entry: Any) -> Any:
        pay.write_text("# Company Pay\nRedacted twice.", encoding="utf-8")
        return fetch(self, entry)

    monkeypatch.setattr(CheckedSource, "fetch", edited_again)
    failed = await load(demo.client, THEATRE)
    assert failed["state"] == "open"
    assert failed["error"] == (
        "The folder changed while it was loading; check it again. "
        "Until a load succeeds, documents that were edited stay hidden from everyone."
    )


async def test_the_check_of_an_open_company_counts_the_keys_taken_away(demo: Demo) -> None:
    await load(demo.client, THEATRE)
    assert (await check(demo.client, THEATRE))["revoked"] == 0
    await revoke(demo, "nora", "pay.md")
    assert (await check(demo.client, THEATRE))["revoked"] > 0
