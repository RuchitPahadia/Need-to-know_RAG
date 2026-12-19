"""HTTP surface: identity comes only from the token; errors fail closed; responses are not cacheable."""

from __future__ import annotations

from collections.abc import Callable
from uuid import UUID, uuid4

import httpx
import pytest

from api.main import create_app
from core.authz import InMemoryAuthz
from core.services import Services
from tests.conftest import CANARIES, make_settings

Auth = Callable[[str], dict[str, str]]


async def test_health(client: httpx.AsyncClient) -> None:
    r = await client.get("/healthz")
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer nope"}, {"Authorization": "Basic ZWxpOmVsaQ=="}, {"X-User-Id": "hana"}],
)
async def test_query_requires_a_valid_token(client: httpx.AsyncClient, headers: dict[str, str]) -> None:
    r = await client.post("/query", json={"question": "salary bands"}, headers=headers)
    assert r.status_code == 401


async def test_identity_in_the_body_is_rejected(client: httpx.AsyncClient, auth: Auth) -> None:
    for field in ("user", "user_id", "as_user"):
        r = await client.post("/query", json={"question": "salary bands", field: "hana"}, headers=auth("iris"))
        assert r.status_code == 422


async def test_query_returns_only_permitted_citations(
    client: httpx.AsyncClient, auth: Auth, path_of: Callable[[UUID], str]
) -> None:
    r = await client.post("/query", json={"question": "What are the salary bands?", "k": 10}, headers=auth("iris"))
    assert r.status_code == 200
    body = r.json()
    assert r.headers["cache-control"] == "no-store"
    assert "server-timing" in r.headers
    assert body["strategy"] == "prefilter"
    cited = {path_of(UUID(c["document_id"])) for c in body["citations"]}
    assert "hr/salary-bands.md" not in cited
    for canary in CANARIES["hr/salary-bands.md"]:
        assert canary not in r.text


async def test_input_limits(client: httpx.AsyncClient, auth: Auth) -> None:
    assert (await client.post("/query", json={"question": "x" * 2001}, headers=auth("eli"))).status_code == 422
    assert (await client.post("/query", json={"question": "hi", "k": 21}, headers=auth("eli"))).status_code == 422
    assert (await client.post("/query", json={"question": "hi", "k": 0}, headers=auth("eli"))).status_code == 422
    big = b'{"question": "' + b"a" * 20000 + b'"}'
    r = await client.post("/query", content=big, headers={**auth("eli"), "content-type": "application/json"})
    assert r.status_code == 413


async def test_forbidden_and_missing_documents_look_identical(
    client: httpx.AsyncClient, auth: Auth, doc_id: Callable[[str], UUID]
) -> None:
    forbidden = await client.get(f"/documents/{doc_id('hr/layoff-plan.md')}", headers=auth("iris"))
    missing = await client.get(f"/documents/{uuid4()}", headers=auth("iris"))
    assert forbidden.status_code == missing.status_code == 404
    assert forbidden.json() == missing.json()
    allowed = await client.get(f"/documents/{doc_id('hr/layoff-plan.md')}", headers=auth("hana"))
    assert allowed.status_code == 200
    assert allowed.json()["title"].startswith("Workforce")


async def test_authz_outage_is_a_503_not_an_answer(services: Services, client: httpx.AsyncClient, auth: Auth) -> None:
    assert isinstance(services.authz, InMemoryAuthz)
    services.authz.fail = True
    r = await client.post("/query", json={"question": "salary bands"}, headers=auth("farah"))
    assert r.status_code == 503
    assert "Salary" not in r.text


async def test_revoke_via_api_then_next_query(
    client: httpx.AsyncClient, auth: Auth, doc_id: Callable[[str], UUID], path_of: Callable[[UUID], str]
) -> None:
    q = {"question": "What are the salary bands for a staff engineer?", "k": 5}
    before = (await client.post("/query", json=q, headers=auth("farah"))).json()
    assert "hr/salary-bands.md" in {path_of(UUID(c["document_id"])) for c in before["citations"]}

    body = {"user_id": "farah", "document_id": str(doc_id("hr/salary-bands.md"))}
    assert (await client.post("/admin/acl/revoke", json=body, headers=auth("farah"))).status_code == 403
    r = await client.post("/admin/acl/revoke", json=body, headers=auth("sam"))
    assert r.status_code == 200
    assert r.json()["still_has_access"] is False

    after = (await client.post("/query", json=q, headers=auth("farah"))).json()
    assert "hr/salary-bands.md" not in {path_of(UUID(c["document_id"])) for c in after["citations"]}


async def test_admin_sync_requires_admin(client: httpx.AsyncClient, auth: Auth) -> None:
    assert (await client.post("/admin/sync", headers=auth("hana"))).status_code == 403
    r = await client.post("/admin/sync", headers=auth("sam"))
    assert r.status_code == 200
    assert r.json()["unchanged"] == 8


async def test_dev_token_route_only_exists_in_dev(services: Services) -> None:
    dev = await _post(create_app(services=services), "/dev/token", {"user_id": "eli"})
    assert dev.status_code == 200
    assert dev.json()["access_token"]
    services.settings = make_settings(app_env="prod", auth_dev_signing_key=None)
    prod = await _post(create_app(services=services), "/dev/token", {"user_id": "eli"})
    assert prod.status_code == 404


async def _post(app: object, path: str, body: dict[str, str]) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:  # type: ignore[arg-type]
        return await c.post(path, json=body)
