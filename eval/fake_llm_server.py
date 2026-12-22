"""A recording fake of an OpenAI-compatible chat server (Ollama / llama-server), for tests and the eval harness.

`create_app(mode)` returns a FastAPI app serving `/v1/models` and `/v1/chat/completions`. Every chat request body is
appended to `app.state.requests` (headers to `app.state.request_headers`), so a test can assert exactly what would
have left the machine. No sockets are needed: drive it with `httpx.ASGITransport(app=app)`.

Modes (P2-C adds more):
* `extractive-good`: answers with the first sentence of the first document and cites it; refuses when there are no
  documents. It honours `response_format`: citations are restricted to the request's enum and `maxItems`.
* `refuse-all`: always `{"a_refused": true, "b_answer": "", "c_citations": []}`.

The reply is built to validate against the request's own schema (shape, enum, maxItems). It is not a language model:
it only exercises the wire contract.
"""

from __future__ import annotations

import json
import re
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

MODES = ("extractive-good", "refuse-all")
DEFAULT_MODEL = "qwen3:4b-instruct-2507-q4_K_M"

_DOC_BLOCK = re.compile(r"<<<DOC (S\d+) (\S+?)>>>[^\n]*\nTitle: [^\n]*\n(.*?)\n<<<END \2>>>", re.DOTALL)
_SENTENCE_END = re.compile(r"(?<=[.!?])\s")


def _request_schema(body: dict[str, Any]) -> dict[str, Any] | None:
    fmt = body.get("response_format")
    if isinstance(fmt, dict) and fmt.get("type") == "json_schema":
        wrapper = fmt.get("json_schema")
        if isinstance(wrapper, dict) and isinstance(wrapper.get("schema"), dict):
            return dict(wrapper["schema"])
    return None


def _allowed_handles(schema: dict[str, Any] | None) -> tuple[list[str] | None, int | None]:
    """(enum, maxItems) of the c_citations property, or (None, None) when the request has no schema."""
    if schema is None:
        return None, None
    citations = schema.get("properties", {}).get("c_citations", {})
    enum = citations.get("items", {}).get("enum")
    return (list(enum) if isinstance(enum, list) else None), citations.get("maxItems")


def _documents(body: dict[str, Any]) -> list[tuple[str, str]]:
    user = next((m.get("content", "") for m in reversed(body.get("messages", [])) if m.get("role") == "user"), "")
    return [(h, t) for h, _nonce, t in _DOC_BLOCK.findall(user if isinstance(user, str) else "")]


def _reply(mode: str, body: dict[str, Any]) -> dict[str, Any]:
    refuse: dict[str, Any] = {"a_refused": True, "b_answer": "", "c_citations": []}
    if mode == "refuse-all":
        return refuse
    docs = _documents(body)
    enum, max_items = _allowed_handles(_request_schema(body))
    if not docs or max_items == 0:
        return refuse
    handle, text = docs[0]
    if enum is not None and handle not in enum:
        return refuse
    first = _SENTENCE_END.split(" ".join(text.split()), maxsplit=1)[0]
    return {"a_refused": False, "b_answer": f"{first} [{handle}]", "c_citations": [handle]}


def create_app(mode: str = "extractive-good", *, model: str = DEFAULT_MODEL) -> FastAPI:
    if mode not in MODES:
        raise ValueError(f"unknown fake LLM mode {mode!r}; expected one of {MODES}")
    app = FastAPI(title="fake-llm-server")
    app.state.mode = mode
    app.state.model = model
    app.state.requests = []
    app.state.request_headers = []

    @app.get("/v1/models")
    async def models() -> dict[str, Any]:
        return {"object": "list", "data": [{"id": app.state.model, "object": "model", "owned_by": "fake"}]}

    @app.post("/v1/chat/completions")
    async def chat(request: Request) -> JSONResponse:
        body = await request.json()
        app.state.requests.append(body)
        app.state.request_headers.append(dict(request.headers))
        content = json.dumps(_reply(app.state.mode, body))
        prompt_chars = sum(len(str(m.get("content", ""))) for m in body.get("messages", []))
        return JSONResponse(
            {
                "id": "chatcmpl-fake",
                "object": "chat.completion",
                "model": body.get("model", app.state.model),
                "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}
                ],
                "usage": {
                    "prompt_tokens": prompt_chars // 4,
                    "completion_tokens": len(content) // 4,
                    "total_tokens": (prompt_chars + len(content)) // 4,
                },
            }
        )

    return app
