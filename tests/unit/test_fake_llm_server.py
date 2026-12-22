"""The recording fake of an OpenAI-compatible server: wire contract only, no sockets (httpx.ASGITransport)."""

from __future__ import annotations

import json
import os
from typing import Any
from uuid import uuid4

import httpx
import pytest

from core.llm import SourceChunk
from core.llm_local import DeterministicNonce, OpenAICompatLLM
from core.types import ChunkHit
from eval.fake_llm_server import create_app
from tests.conftest import make_settings

BASE = "http://127.0.0.1:11434/v1"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith(("LLM_", "INJECTION_", "ANTHROPIC_")):
            monkeypatch.delenv(name)


def src(n: int, text: str, title: str = "Doc") -> SourceChunk:
    return SourceChunk(f"S{n}", ChunkHit(uuid4(), uuid4(), title, text, 0, None, 0.5))


def provider(app: Any, **kw: Any) -> OpenAICompatLLM:
    settings = make_settings(llm_provider="openai_compat", **kw)
    return OpenAICompatLLM(settings, transport=httpx.ASGITransport(app=app), nonce_factory=DeterministicNonce(1))


def validate(instance: Any, schema: dict[str, Any]) -> None:
    """A minimal JSON-schema check for the subset the provider emits (jsonschema is not a dependency)."""
    kind = schema["type"]
    if kind == "object":
        assert isinstance(instance, dict)
        assert list(instance) == list(schema["properties"])  # same keys, same order
        assert set(schema["required"]) <= set(instance)
        for key, sub in schema["properties"].items():
            validate(instance[key], sub)
    elif kind == "array":
        assert isinstance(instance, list)
        assert len(instance) <= schema["maxItems"]
        for item in instance:
            validate(item, schema["items"])
    elif kind == "string":
        assert isinstance(instance, str)
        if "enum" in schema:
            assert instance in schema["enum"]
    elif kind == "boolean":
        assert isinstance(instance, bool)


async def test_models_endpoint() -> None:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://test") as c:
        r = await c.get("/v1/models")
    assert r.status_code == 200
    assert r.json()["data"][0]["id"] == "qwen3:4b-instruct-2507-q4_K_M"


async def test_extractive_good_end_to_end_with_the_provider() -> None:
    app = create_app("extractive-good")
    llm = provider(app)
    draft = await llm.answer(
        "How long is leave?", [src(1, "Leave is sixteen weeks. It may be split."), src(2, "Other.")]
    )
    assert draft.outcome == "ok"
    assert draft.refused is False
    assert draft.cited_handles == ("S1",)
    assert draft.text == "Leave is sixteen weeks. [S1]"


async def test_response_validates_against_the_request_schema() -> None:
    app = create_app("extractive-good")
    for n in (0, 1, 3):
        llm = provider(app)
        body = llm.build_request("q?", [src(i, f"Fact {i}. More.") for i in range(1, n + 1)])
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            r = await c.post("/v1/chat/completions", json=body)
        content = json.loads(r.json()["choices"][0]["message"]["content"])
        validate(content, body["response_format"]["json_schema"]["schema"])
        assert r.json()["choices"][0]["finish_reason"] == "stop"
        assert r.json()["usage"]["prompt_tokens"] > 0


async def test_zero_sources_refuses() -> None:
    draft = await provider(create_app()).answer("q?", [])
    assert draft.refused is True
    assert draft.outcome == "refused"


async def test_refuse_all_mode() -> None:
    draft = await provider(create_app("refuse-all")).answer("q?", [src(1, "Anything at all.")])
    assert draft.refused is True


async def test_requests_are_recorded_for_wire_assertions() -> None:
    app = create_app()
    llm = provider(app, llm_api_key="sk-local-key")
    await llm.answer("q one?", [src(1, "Alpha fact.")])
    await llm.answer("q two?", [src(1, "Beta fact.")])
    assert len(app.state.requests) == 2
    assert len(app.state.request_headers) == 2
    assert "Alpha fact." in json.dumps(app.state.requests[0])
    assert "Beta fact." not in json.dumps(app.state.requests[0])
    assert app.state.request_headers[0]["authorization"] == "Bearer sk-local-key"


async def test_unknown_mode_is_rejected() -> None:
    with pytest.raises(ValueError, match="unknown fake LLM mode"):
        create_app("chaos")


async def test_check_against_the_fake() -> None:
    result = await provider(create_app()).check()
    assert result.model_available
    assert result.warnings == ()
