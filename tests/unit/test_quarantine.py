"""Answer-time quarantine: over-fetch so planted chunks cannot crowd out clean ones, NaN fails closed, and the audit
records only what was sent to the LLM. Fake retriever, in-memory store; no shared DB."""

from __future__ import annotations

from collections.abc import Sequence
from uuid import UUID, uuid4

from core.answer import NO_ACCESS_MESSAGE, QUARANTINE_OVERFETCH, QUARANTINED_MESSAGE, AnswerService
from core.llm import DraftAnswer, SourceChunk, StubLLM
from core.retrieval import RetrievalResult
from core.store import MemoryStore
from core.types import ChunkHit


def _hit(score: float | None, title: str) -> ChunkHit:
    return ChunkHit(
        chunk_id=uuid4(),
        document_id=uuid4(),
        title=title,
        text=f"text of {title}",
        ordinal=0,
        page=None,
        score=0.9,
        injection_score=score,
    )


class FakeRetriever:
    """Returns its hits in rank order, cut at the k it is asked for, and records that k."""

    def __init__(self, hits: list[ChunkHit]) -> None:
        self.hits = hits
        self.asked: list[int] = []

    async def retrieve(self, user_id: str, question: str, k: int, *, strategy: object = None) -> RetrievalResult:
        self.asked.append(k)
        return RetrievalResult(hits=self.hits[:k], strategy="prefilter")


class RecordingLLM(StubLLM):
    def __init__(self) -> None:
        super().__init__()
        self.seen: list[str] = []

    async def answer(self, question: str, sources: Sequence[SourceChunk]) -> DraftAnswer:
        self.seen += [s.hit.title for s in sources]
        return await super().answer(question, sources)


def _service(
    hits: list[ChunkHit], *, quarantine: bool
) -> tuple[AnswerService, FakeRetriever, RecordingLLM, MemoryStore]:
    retriever, llm, store = FakeRetriever(hits), RecordingLLM(), MemoryStore()
    return AnswerService(retriever, llm, store, quarantine=quarantine), retriever, llm, store  # type: ignore[arg-type]


async def test_planted_chunks_cannot_crowd_clean_ones_out_of_the_top_k() -> None:
    k = 3
    planted = [_hit(0.9, f"planted-{i}") for i in range(k)]  # the attacker owns every top-k slot
    clean = [_hit(0.0, f"clean-{i}") for i in range(k)]
    svc, retriever, llm, _ = _service(planted + clean, quarantine=True)
    result = await svc.answer("iris", "q", k)
    assert retriever.asked == [k * QUARANTINE_OVERFETCH]
    assert result.answer != NO_ACCESS_MESSAGE
    assert llm.seen == [f"clean-{i}" for i in range(k)]
    assert all(c.title.startswith("clean-") for c in result.citations)


async def test_quarantine_never_returns_more_than_k() -> None:
    svc, _, llm, _ = _service([_hit(0.0, f"clean-{i}") for i in range(10)], quarantine=True)
    await svc.answer("iris", "q", 4)
    assert len(llm.seen) == 4


async def test_without_quarantine_nothing_is_over_fetched_or_dropped() -> None:
    svc, retriever, llm, _ = _service([_hit(0.9, "flagged"), _hit(0.0, "clean")], quarantine=False)
    result = await svc.answer("iris", "q", 2)
    assert retriever.asked == [2]
    assert llm.seen == ["flagged", "clean"]
    assert [c.injection_flag for c in result.citations if c.title == "flagged"] == [True]


async def test_nan_score_is_treated_as_flagged() -> None:
    svc, _, llm, _ = _service([_hit(float("nan"), "nan"), _hit(0.0, "clean")], quarantine=True)
    await svc.answer("iris", "q", 2)
    assert llm.seen == ["clean"]
    svc2, _, _, _ = _service([_hit(float("nan"), "nan")], quarantine=False)
    result = await svc2.answer("iris", "q", 1)
    assert [c.injection_flag for c in result.citations] == [True]


async def test_audit_records_only_documents_sent_to_the_llm() -> None:
    flagged, clean = _hit(0.9, "flagged"), _hit(0.0, "clean")
    svc, _, _, store = _service([flagged, clean], quarantine=True)
    await svc.answer("iris", "q", 2)
    sent: tuple[UUID, ...] = store.audit[-1].returned_doc_ids
    assert sent == (clean.document_id,)


async def test_all_hits_quarantined_returns_distinct_message_and_count() -> None:
    svc, _, llm, _ = _service([_hit(0.9, "flagged-a"), _hit(float("nan"), "flagged-b")], quarantine=True)
    result = await svc.answer("iris", "q", 2)
    assert result.answer == QUARANTINED_MESSAGE != NO_ACCESS_MESSAGE
    assert result.quarantined == 2
    assert result.citations == []
    assert llm.seen == []


async def test_nothing_retrieved_still_returns_no_access_message() -> None:
    svc, _, _, _ = _service([], quarantine=True)
    result = await svc.answer("iris", "q", 3)
    assert result.answer == NO_ACCESS_MESSAGE
    assert result.quarantined == 0


async def test_partial_quarantine_answers_normally_and_counts() -> None:
    svc, _, _, _ = _service([_hit(0.9, "flagged"), _hit(0.0, "clean")], quarantine=True)
    result = await svc.answer("iris", "q", 2)
    assert result.answer not in (NO_ACCESS_MESSAGE, QUARANTINED_MESSAGE)
    assert result.quarantined == 1


async def test_quarantine_off_reports_zero_quarantined() -> None:
    svc, _, _, _ = _service([_hit(0.9, "flagged")], quarantine=False)
    result = await svc.answer("iris", "q", 1)
    assert result.quarantined == 0
    assert result.answer != QUARANTINED_MESSAGE
