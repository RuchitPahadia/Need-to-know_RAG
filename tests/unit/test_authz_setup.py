"""Finding and deleting OpenFGA stores, against a scripted HTTP transport."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from core.authz_setup import delete_store, find_stores


def _serve(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))


def test_find_stores_reads_every_page_and_returns_every_exact_match(monkeypatch: pytest.MonkeyPatch) -> None:
    pages = {
        "": {"stores": [{"id": "1", "name": "a"}, {"id": "2", "name": "a-b"}], "continuation_token": "next"},
        "next": {"stores": [{"id": "3", "name": "a"}], "continuation_token": ""},
    }
    _serve(monkeypatch, lambda r: httpx.Response(200, json=pages[r.url.params.get("continuation_token", "")]))
    assert find_stores("http://fga", "a") == ["1", "3"]


def test_deleting_a_store_that_is_gone_is_fine_and_other_errors_are_not(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, lambda r: httpx.Response(404 if r.url.path == "/stores/gone" else 500))
    delete_store("http://fga", "gone")
    with pytest.raises(httpx.HTTPStatusError):
        delete_store("http://fga", "broken")
