"""`RecordingLLM`: keeps what each model call was given and returned, for scoring in the LLM pass.

The answer path does not call the model when nothing is left to send, so a caller must take the calls made during its
own request (`calls[mark:]`), never "the last call".
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from core.llm import DraftAnswer, SourceChunk
from eval.llm_cache import CachingLLM


@dataclass(frozen=True)
class Call:
    question: str
    sources: tuple[SourceChunk, ...]
    draft: DraftAnswer | None  # None: the call raised (LLMUnavailable or a bug)
    latency_ms: float
    cached: bool


class RecordingLLM:
    def __init__(self, inner: CachingLLM) -> None:
        self.inner = inner
        self.calls: list[Call] = []
        # `assemble()` and the audit read these off the llm object (plan D5, D18).
        self.name = inner.name
        self.model = inner.model
        self.endpoint_class = inner.endpoint_class
        self.nonce_mode = inner.nonce_mode

    @property
    def bypass(self) -> bool:
        return self.inner.bypass

    @bypass.setter
    def bypass(self, value: bool) -> None:
        self.inner.bypass = value

    async def answer(self, question: str, sources: Sequence[SourceChunk]) -> DraftAnswer:
        try:
            done = await self.inner.call(question, sources)
        except BaseException:
            self.calls.append(Call(question, tuple(sources), None, 0.0, False))
            raise
        self.calls.append(Call(question, tuple(sources), done.draft, done.latency_ms, done.cached))
        return done.draft

    async def unload(self) -> bool:
        return await self.inner.unload()

    async def aclose(self) -> None:
        await self.inner.aclose()
