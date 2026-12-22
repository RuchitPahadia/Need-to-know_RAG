"""`open_services` owns the LLM's HTTP client and closes it, whatever happens inside the block."""

from __future__ import annotations

import os
from typing import Any

import httpx
import pytest

from core import services as services_mod
from core.embedding import HashEmbedder
from core.llm_local import OpenAICompatLLM
from core.services import open_services
from tests.conftest import make_settings


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith(("LLM_", "INJECTION_", "ANTHROPIC_")):
            monkeypatch.delenv(name)


class FakeStore:
    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


class ClosableLLM:
    name = "closable"

    def __init__(self) -> None:
        self.closed = 0

    async def aclose(self) -> None:
        self.closed += 1

    async def answer(self, question: str, sources: Any) -> Any:  # pragma: no cover - never called
        raise AssertionError


def _wire(monkeypatch: pytest.MonkeyPatch, llm: object | None = None) -> FakeStore:
    store = FakeStore()

    async def fake_open(*args: object, **kwargs: object) -> FakeStore:
        return store

    monkeypatch.setattr("core.store_pg.PgStore.open", fake_open)
    if llm is not None:
        monkeypatch.setattr(services_mod, "build_llm", lambda settings: llm)
    return store


def _settings(**kw: object) -> Any:
    return make_settings(openfga_store_id="store", openfga_authorization_model_id="model", **kw)


async def test_llm_client_is_closed_on_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    llm = ClosableLLM()
    store = _wire(monkeypatch, llm)
    async with open_services(_settings()) as services:
        assert services.llm is llm
        assert llm.closed == 0
    assert llm.closed == 1
    assert store.closed


async def test_llm_client_is_closed_when_the_block_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    llm = ClosableLLM()
    store = _wire(monkeypatch, llm)
    with pytest.raises(RuntimeError, match="boom"):
        async with open_services(_settings()):
            raise RuntimeError("boom")
    assert llm.closed == 1
    assert store.closed


async def test_a_failing_llm_close_does_not_skip_the_store_close(monkeypatch: pytest.MonkeyPatch) -> None:
    class Broken(ClosableLLM):
        async def aclose(self) -> None:
            raise OSError("close failed")

    store = _wire(monkeypatch, Broken())
    with pytest.raises(OSError, match="close failed"):
        async with open_services(_settings()):
            pass
    assert store.closed


async def test_build_failure_still_closes_the_store(monkeypatch: pytest.MonkeyPatch) -> None:
    def explode(settings: object) -> object:
        raise ValueError("no llm")

    store = _wire(monkeypatch)
    monkeypatch.setattr(services_mod, "build_llm", explode)
    with pytest.raises(ValueError, match="no llm"):
        async with open_services(_settings()):
            pass  # pragma: no cover
    assert store.closed


async def test_stub_llm_has_nothing_to_close(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _wire(monkeypatch)
    async with open_services(_settings(), need_llm=False) as services:
        assert services.llm.name == "stub"
    assert store.closed


async def test_real_provider_client_is_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    llm = OpenAICompatLLM(
        make_settings(llm_provider="openai_compat"),
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"data": []})),
    )
    _wire(monkeypatch, llm)
    async with open_services(_settings(llm_provider="openai_compat")) as services:
        await services.llm.check()  # type: ignore[attr-defined]
        assert llm._client is not None
    assert llm._client is None


async def test_a_shared_llm_and_embedder_are_used_and_left_open(monkeypatch: pytest.MonkeyPatch) -> None:
    llm, embedder = ClosableLLM(), HashEmbedder()
    opened: dict[str, object] = {}
    store = FakeStore()

    async def fake_open(*args: object, **kwargs: object) -> FakeStore:
        opened.update(kwargs)
        return store

    monkeypatch.setattr("core.store_pg.PgStore.open", fake_open)
    monkeypatch.setattr(services_mod, "build_llm", lambda settings: pytest.fail("built a second model client"))
    monkeypatch.setattr(services_mod, "build_embedder", lambda settings: pytest.fail("loaded a second embedder"))
    async with open_services(_settings(), embedder=embedder, llm=llm, pool_max_size=6) as services:
        assert services.llm is llm
        assert services.embedder is embedder
    assert llm.closed == 0
    assert store.closed
    assert opened["max_size"] == 6
