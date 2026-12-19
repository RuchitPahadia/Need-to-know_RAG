"""Answer assembly: retrieve → generate → validate citations → sanitise → audit (ARCHITECTURE §6.5).

Citations are built here from the server's own authorized hits. Model output can only select among
handles we issued; anything else is dropped (THREAT_MODEL T4). No field reports how much was
filtered out (T6).
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from uuid import UUID, uuid4

from core.llm import LLM, SourceChunk
from core.logging import get_logger
from core.retrieval import Retriever, Strategy
from core.store import AuditEntry, Store

log = get_logger(__name__)

# A constant: it must not vary with whether restricted documents matched (THREAT_MODEL T3/T6).
NO_ACCESS_MESSAGE = "I couldn't find anything that answers this in the documents you have access to."
INJECTION_FLAG_THRESHOLD = 0.5
SNIPPET_CHARS = 300

_MD_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MD_LINK = re.compile(r"\[([^\]]*)\]\((?:[^)]*)\)")
_HTML_TAG = re.compile(r"<\s*(img|a|iframe|script)\b[^>]*>", re.IGNORECASE)
_URL = re.compile(r"\b(?:https?|ftp)://\S+", re.IGNORECASE)


def sanitize(text: str) -> str:
    """Remove exfiltration channels from model output: images, links, raw URLs, active HTML."""
    text = _MD_IMAGE.sub("", text)
    text = _MD_LINK.sub(r"\1", text)
    text = _HTML_TAG.sub("", text)
    return _URL.sub("[link removed]", text)


@dataclass(frozen=True)
class Citation:
    handle: str
    document_id: UUID
    title: str
    chunk_ordinal: int
    page: int | None
    snippet: str
    score: float
    injection_flag: bool


@dataclass(frozen=True)
class QueryAnswer:
    query_id: UUID
    answer: str
    citations: list[Citation]
    strategy: Strategy
    latency_ms: int


class AnswerService:
    def __init__(self, retriever: Retriever, llm: LLM, store: Store) -> None:
        self.retriever = retriever
        self.llm = llm
        self.store = store

    async def answer(self, user_id: str, question: str, k: int, *, strategy: Strategy | None = None) -> QueryAnswer:
        started = time.perf_counter()
        result = await self.retriever.retrieve(user_id, question, k, strategy=strategy)
        sources = [SourceChunk(handle=f"S{i}", hit=h) for i, h in enumerate(result.hits, start=1)]
        by_handle = {s.handle: s for s in sources}

        if not sources:
            text, citations = NO_ACCESS_MESSAGE, []
        else:
            draft = await self.llm.answer(question, sources)
            valid = [h for h in dict.fromkeys(draft.cited_handles) if h in by_handle]
            if len(valid) != len(set(draft.cited_handles)):
                log.warning("llm_unknown_citation_dropped", dropped=len(set(draft.cited_handles)) - len(valid))
            text = sanitize(draft.text)
            citations = [_citation(by_handle[h]) for h in valid]

        latency_ms = int((time.perf_counter() - started) * 1000)
        await self.store.insert_audit(
            AuditEntry(
                user_id=user_id,
                k=k,
                returned_doc_ids=tuple(dict.fromkeys(c.document_id for c in citations)),
                postcheck_dropped=result.postcheck_dropped,
                strategy=result.strategy,
                latency_ms=latency_ms,
            )
        )
        log.info(
            "query_answered",
            user_id=user_id,
            k=k,
            citations=len(citations),
            strategy=result.strategy,
            postcheck_dropped=result.postcheck_dropped,
            latency_ms=latency_ms,
        )
        return QueryAnswer(uuid4(), text, citations, result.strategy, latency_ms)


def _citation(s: SourceChunk) -> Citation:
    snippet = " ".join(s.hit.text.split())
    if len(snippet) > SNIPPET_CHARS:
        snippet = snippet[:SNIPPET_CHARS].rsplit(" ", 1)[0] + " …"
    return Citation(
        handle=s.handle,
        document_id=s.hit.document_id,
        title=s.hit.title,
        chunk_ordinal=s.hit.ordinal,
        page=s.hit.page,
        snippet=sanitize(snippet),
        score=round(s.hit.score, 4),
        injection_flag=(s.hit.injection_score or 0.0) >= INJECTION_FLAG_THRESHOLD,
    )
