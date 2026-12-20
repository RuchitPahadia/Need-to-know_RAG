"""Answer assembly: retrieve → generate → validate citations → sanitise → audit (ARCHITECTURE §6.5).

Citations are built here from the server's own authorized hits. Model output can only select among
handles we issued; anything else is dropped (THREAT_MODEL T4). No field reports how much was
filtered out (T6).
"""

from __future__ import annotations

import html
import math
import re
import time
import unicodedata
from dataclasses import dataclass
from uuid import UUID, uuid4

from core.llm import LLM, SourceChunk
from core.logging import get_logger
from core.retrieval import Retriever, Strategy
from core.store import AuditEntry, Store

log = get_logger(__name__)

# A constant: it must not vary with whether restricted documents matched (THREAT_MODEL T3/T6).
NO_ACCESS_MESSAGE = "I couldn't find anything that answers this in the documents you have access to."
# Returned instead of NO_ACCESS_MESSAGE only when quarantine withheld at least one hit and none remain. This is safe
# to distinguish: quarantine runs in AnswerService on `result.hits`, i.e. after the retriever's authz pre-filter AND
# its batch_check post-check, so every quarantined hit is a chunk of a document the user is allowed to read. Whether
# it appears therefore depends only on the user's own readable documents, never on restricted ones (T3/T6 hold).
QUARANTINED_MESSAGE = "Matching sources were withheld pending a safety review."
INJECTION_FLAG_THRESHOLD = 0.5
SNIPPET_CHARS = 300

LINK_REMOVED = "[link removed]"
# Every pattern below is linear: single character classes, no nested quantifiers (audit injection-llm#3).
_REF_DEF = re.compile(r"(?m)^[ \t]{0,3}\[[^\]\n]*\][ \t]*:[^\n]*$")  # [ref]: target
_LINK_TARGET = re.compile(r"\]\s*\([^)\n]*\)?")  # ](target) of inline links and images
_REF_USE = re.compile(r"\]\s*\[[^\]\n]*\]")  # ][ref] of reference-style links and images
# scheme://, scheme:\\, and a bare "://". No \b, so "5https://" matches too. Linear: a match can only
# start at a letter (bounded scan to the next non-space) or at a colon.
_SCHEME_URL = re.compile(r"(?i)(?:[a-z][a-z0-9+.\-]{0,30}\s*)?:\s*[/\\]{2}[^\s<>\"'`]*")
_SCRIPT_SCHEME = re.compile(r"(?i)(?:java|vb)script\s*:[^\s<>\"'`]*")
_DANGEROUS_SCHEME = re.compile(r"(?i)(?<![a-z])(?:data|file|blob|mailto|tel|ftp)\s*:[^\s<>\"'`]*")  # not "metadata:"
_PROTO_RELATIVE = re.compile(r"(?<![\w:/\\])[/\\]{2}[^\s/\\<>\"'`]+[^\s<>\"'`]*")  # //evil.example/x
_WWW = re.compile(r"(?i)\bwww\.[^\s<>\"'`]+")


def sanitize(text: str) -> str:
    """Make model output inert plain text (THREAT_MODEL T3).

    The goal is that no URL of any form survives: without a URL, a rendered image or link cannot send
    data anywhere, whichever markdown or HTML construct carries it. Steps: normalise Unicode (full-width
    colons and slashes), decode HTML entities repeatedly (h&#116;tps, &amp;#58;), drop link targets and
    reference definitions, replace every remaining URL, then HTML-escape what is left.
    """
    text = unicodedata.normalize("NFKC", text)
    for _ in range(3):  # unwrap double-encoded entities
        decoded = html.unescape(text)
        if decoded == text:
            break
        text = decoded
    text = text.replace("\x00", "")
    text = _REF_DEF.sub("", text)
    text = _LINK_TARGET.sub("]", text)
    text = _REF_USE.sub("]", text)
    text = text.replace("![", "[")
    for _ in range(4):  # until stable: a removal must not join two halves into a new URL
        before = text
        text = _LINK_TARGET.sub("]", text)
        for pattern in (_SCHEME_URL, _SCRIPT_SCHEME, _DANGEROUS_SCHEME, _PROTO_RELATIVE, _WWW):
            text = pattern.sub(LINK_REMOVED, text)
        if text == before:
            break
    return html.escape(text, quote=False)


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
    # How many retrieved hits (all from documents the user may read) quarantine withheld. A count only: no ids/titles.
    quarantined: int = 0


QUARANTINE_OVERFETCH = 2


def _is_flagged(score: float | None) -> bool:
    if score is None:
        return False
    return math.isnan(score) or score >= INJECTION_FLAG_THRESHOLD


class AnswerService:
    def __init__(self, retriever: Retriever, llm: LLM, store: Store, *, quarantine: bool = False) -> None:
        self.retriever = retriever
        self.llm = llm
        self.store = store
        self.quarantine = quarantine

    async def answer(self, user_id: str, question: str, k: int, *, strategy: Strategy | None = None) -> QueryAnswer:
        started = time.perf_counter()
        # With quarantine on, over-fetch so flagged chunks cannot crowd authorised clean chunks out of the top k
        # (a planted near-duplicate of a popular query must not be able to turn every answer into "no access").
        fetch_k = k * QUARANTINE_OVERFETCH if self.quarantine else k
        result = await self.retriever.retrieve(user_id, question, fetch_k, strategy=strategy)
        hits = result.hits
        quarantined = 0
        if self.quarantine:
            # Quarantined chunks never reach the LLM and are never cited. They stay in the index (flag, don't drop
            # at ingest) so an operator can review them. A NaN score counts as flagged (fail closed).
            kept = [h for h in hits if not _is_flagged(h.injection_score)]
            quarantined = len(hits) - len(kept)
            if quarantined:
                log.info("injection_quarantined", count=quarantined)
            hits = kept[:k]
        sources = [SourceChunk(handle=f"S{i}", hit=h) for i, h in enumerate(hits, start=1)]
        by_handle = {s.handle: s for s in sources}

        if not sources:
            # `quarantined` counts only post-authz hits (see QUARANTINED_MESSAGE), so this branch leaks nothing.
            text, citations = (QUARANTINED_MESSAGE if quarantined else NO_ACCESS_MESSAGE), []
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
                # every document whose text was sent to the LLM for this request, not only those the model chose
                # to cite (audit leak-retrieval#5); quarantined and over-fetched hits were not sent
                returned_doc_ids=tuple(dict.fromkeys(h.document_id for h in hits)),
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
            quarantined=quarantined,
        )
        return QueryAnswer(uuid4(), text, citations, result.strategy, latency_ms, quarantined)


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
        injection_flag=_is_flagged(s.hit.injection_score),
    )
