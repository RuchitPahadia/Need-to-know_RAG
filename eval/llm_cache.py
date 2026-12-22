"""Disk cache of model replies for the LLM pass, so a run is resumable and a repeat costs no calls.

The key is `sha256(exact request JSON + RunContext)`: the request comes from `OpenAICompatLLM.build_request` (model,
prompt, schema, seed, max_tokens, ...) and the context holds what the request cannot show (model digest, server
version, `num_ctx`, KV-cache type, prompt version, nonce mode). The endpoint URL is deliberately not part of it.
Entries hold replies to synthetic corpus data only. `LLMUnavailable` is never cached.

An unknown model digest disables the cache: the key would not identify the weights, so a fake server and a real model
behind the same tag would share entries.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from core.config import PROJECT_ROOT
from core.llm import DraftAnswer, SourceChunk
from core.llm_local import PROMPT_VERSION, OpenAICompatLLM

UNKNOWN = "unknown"
CACHE_DIR_ENV = "NKRAG_CACHE_DIR"


@dataclass(frozen=True)
class RunContext:
    """What the harness knows about the server and model. Recorded in the report header and hashed into every key."""

    model_digest: str = UNKNOWN
    ollama_version: str = UNKNOWN
    num_ctx: int | None = None
    kv_cache_type: str = UNKNOWN
    prompt_version: str = PROMPT_VERSION
    nonce_mode: str = "deterministic"


@dataclass(frozen=True)
class Completion:
    draft: DraftAnswer
    latency_ms: float  # of the original provider call, also for a cache hit
    cached: bool


def default_cache_dir() -> Path:
    env = os.environ.get(CACHE_DIR_ENV)
    return Path(env) if env else PROJECT_ROOT / ".cache" / "eval-llm"


def cache_key(body: dict[str, Any], context: RunContext) -> str:
    payload = json.dumps({"request": body, "context": asdict(context)}, separators=(",", ":"))
    return hashlib.sha256(payload.encode("ascii")).hexdigest()


class DiskCache:
    """One JSON file per key. A missing or damaged entry is a miss."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def get(self, key: str) -> Completion | None:
        try:
            data = json.loads((self.directory / f"{key}.json").read_text(encoding="utf-8"))
            draft = DraftAnswer(
                text=str(data["text"]),
                cited_handles=tuple(str(h) for h in data["cited_handles"]),
                refused=bool(data["refused"]),
                outcome=str(data["outcome"]),
                completion_tokens=None if data["completion_tokens"] is None else int(data["completion_tokens"]),
            )
            return Completion(draft, float(data["latency_ms"]), cached=True)
        except (OSError, ValueError, TypeError, KeyError):
            return None

    def put(self, key: str, completion: Completion) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        entry = {**asdict(completion.draft), "latency_ms": completion.latency_ms}
        # Write then rename, so an interrupted run never leaves half an entry under the final name.
        handle, temp = tempfile.mkstemp(dir=self.directory, suffix=".tmp")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as f:
                json.dump(entry, f)
            os.replace(temp, self.directory / f"{key}.json")
        finally:
            Path(temp).unlink(missing_ok=True)


class CachingLLM:
    """`OpenAICompatLLM` behind the disk cache. Set `bypass` to call the provider without reading or writing."""

    def __init__(self, inner: OpenAICompatLLM, context: RunContext, cache: DiskCache | None) -> None:
        if inner.nonce_mode != context.nonce_mode:
            raise ValueError("the provider's nonce mode differs from the run context")
        if cache is not None and inner.nonce_mode != "deterministic":
            raise ValueError("caching needs the deterministic nonce factory: random nonces never repeat a request")
        self.inner = inner
        self.context = context
        # `assemble()` and the audit read these off the llm object (plan D5, D18).
        self.name = inner.name
        self.model = inner.model
        self.endpoint_class = inner.endpoint_class
        self.nonce_mode = inner.nonce_mode
        self.cache = cache if context.model_digest != UNKNOWN else None
        self.bypass = False

    async def call(self, question: str, sources: Sequence[SourceChunk]) -> Completion:
        cache = None if self.bypass else self.cache
        key = ""
        if cache is not None:
            key = cache_key(self.inner.build_request(question, sources), self.context)
            hit = cache.get(key)
            if hit is not None:
                return hit
        started = time.perf_counter()
        draft = await self.inner.answer(question, sources)
        completion = Completion(draft, (time.perf_counter() - started) * 1000, cached=False)
        if cache is not None:
            cache.put(key, completion)
        return completion

    async def answer(self, question: str, sources: Sequence[SourceChunk]) -> DraftAnswer:
        return (await self.call(question, sources)).draft

    async def unload(self) -> bool:
        return await self.inner.unload()

    async def aclose(self) -> None:
        await self.inner.aclose()
