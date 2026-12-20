"""Permission-aware retrieval (ADR-0005, ARCHITECTURE §6).

Gate 1 (recall): pre-filter the vector search to documents the user can view (ListObjects).
Gate 2 (guarantee): BatchCheck every document about to leave the process; anything that fails is
dropped and counted as a bug (`postcheck_dropped`). Either gate alone would be enough to stop a leak.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from core.authz import AuthzClient
from core.embedding import Embedder, Vector
from core.logging import get_logger
from core.store import Store
from core.types import Candidate, ChunkHit, document_object

log = get_logger(__name__)

Strategy = Literal["prefilter", "postfilter"]


@dataclass(frozen=True)
class RetrievalResult:
    hits: list[ChunkHit]
    strategy: Strategy
    postcheck_dropped: int = 0


class Retriever:
    def __init__(
        self,
        store: Store,
        authz: AuthzClient,
        embedder: Embedder,
        *,
        strategy: Strategy = "prefilter",
        postfilter_multiplier: int = 4,
        postfilter_max_candidates: int = 2_000,
    ) -> None:
        self.store = store
        self.authz = authz
        self.embedder = embedder
        if postfilter_multiplier < 2:
            raise ValueError("postfilter_multiplier must be >= 2, or the deepening loop cannot terminate")
        self.strategy = strategy
        self.mult = postfilter_multiplier
        self.max_candidates = postfilter_max_candidates

    async def retrieve(
        self, user_id: str, question: str, k: int, *, strategy: Strategy | None = None
    ) -> RetrievalResult:
        strategy = strategy or self.strategy
        if strategy == "postfilter":
            q = await self._embed(question)
            return await self._postfilter(user_id, q, k)

        viewable = await self.authz.list_viewable_documents(user_id)
        if viewable.truncated:
            # The allowed set may be incomplete; post-filtering is still fully checked (ARCHITECTURE §6.4).
            log.info("prefilter_truncated_fallback", user_id=user_id)
            q = await self._embed(question)
            return await self._postfilter(user_id, q, k)
        if not viewable.ids:
            return RetrievalResult(hits=[], strategy="prefilter")

        q = await self._embed(question)
        candidates = await self.store.search_candidates(q, k, sorted(viewable.ids), model=self.embedder.model_name)
        hits, dropped = await self._gate2(user_id, candidates)
        return RetrievalResult(hits=hits, strategy="prefilter", postcheck_dropped=dropped)

    async def _embed(self, question: str) -> Vector:
        return await asyncio.to_thread(self.embedder.embed_query, question)

    async def _postfilter(self, user_id: str, q: Vector, k: int) -> RetrievalResult:
        n = min(k * self.mult, max(self.max_candidates, k))  # the cap is a hard cap (audit config#6)
        while True:
            candidates = await self.store.search_candidates(q, n, None, unfiltered=True, model=self.embedder.model_name)
            allowed = await self.authz.batch_check(
                user_id, "viewer", [document_object(c.document_id) for c in candidates]
            )
            kept = [c for c in candidates if allowed.get(document_object(c.document_id), False)]
            exhausted = len(candidates) < n or n >= max(self.max_candidates, k)
            if len(kept) >= k or exhausted:
                # Text is loaded only for candidates that passed the check.
                hits, dropped = await self._gate2(user_id, kept[:k])
                return RetrievalResult(hits=hits, strategy="postfilter", postcheck_dropped=dropped)
            n = min(n * self.mult, max(self.max_candidates, k))

    async def _gate2(self, user_id: str, candidates: Sequence[Candidate]) -> tuple[list[ChunkHit], int]:
        if not candidates:
            return [], 0
        objects = [document_object(c.document_id) for c in candidates]
        allowed = await self.authz.batch_check(user_id, "viewer", objects)
        kept = [c for c in candidates if allowed.get(document_object(c.document_id), False)]
        dropped = len(candidates) - len(kept)
        if dropped:
            # Gate 1 let something through that gate 2 rejected: a bug, or a revocation mid-request.
            log.error("postcheck_dropped", user_id=user_id, dropped=dropped)
        return await self.store.load_hits(kept), dropped
