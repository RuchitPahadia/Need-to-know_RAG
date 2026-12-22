"""The answer path around a real LLM: fail closed with an audit row, trim before handles, refusal == zero sources,
citation rules (plan D5-D7, D18). Fake retriever and in-memory store; no sockets."""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest

from core.answer import NO_ACCESS_MESSAGE, AnswerService
from core.authz import InMemoryAuthz
from core.config import Settings
from core.embedding import HashEmbedder
from core.llm import (
    LLM_INVALID_TEXT,
    TRUNCATED_TEXT,
    UNGROUNDED_MESSAGE,
    DraftAnswer,
    LLMUnavailable,
    SourceChunk,
    StubLLM,
)
from core.llm_local import OpenAICompatLLM
from core.retrieval import RetrievalResult
from core.services import DEFAULT_LLM_MAX_SOURCES, Services, answer_limits, assemble
from core.store import AuditEntry, MemoryStore
from core.types import ChunkHit
from tests.conftest import make_settings

QUESTION = "What is the parental leave policy QQQ-ASKED?"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith(("LLM_", "INJECTION_", "ANTHROPIC_")):
            monkeypatch.delenv(name)


def _hit(title: str, injection: float | None = 0.0) -> ChunkHit:
    return ChunkHit(uuid4(), uuid4(), title, f"text of {title}", 0, None, 0.9, injection)


class FakeRetriever:
    def __init__(self, hits: list[ChunkHit]) -> None:
        self.hits = hits

    async def retrieve(self, user_id: str, question: str, k: int, *, strategy: object = None) -> RetrievalResult:
        return RetrievalResult(hits=self.hits[:k], strategy="prefilter", postcheck_dropped=3)


class ScriptedLLM:
    """Returns a fixed draft (or raises), and records what it was sent."""

    name = "scripted"

    def __init__(self, draft: DraftAnswer | Exception, **attrs: Any) -> None:
        self.draft = draft
        self.sent: list[list[str]] = []
        for key, value in attrs.items():
            setattr(self, key, value)

    async def answer(self, question: str, sources: Sequence[SourceChunk]) -> DraftAnswer:
        self.sent.append([s.hit.title for s in sources])
        if isinstance(self.draft, Exception):
            raise self.draft
        return self.draft


def service(
    llm: Any, hits: list[ChunkHit] | None = None, store: MemoryStore | None = None, **kw: Any
) -> tuple[AnswerService, MemoryStore, list[ChunkHit]]:
    hits = hits if hits is not None else [_hit("doc-a")]
    store = store or MemoryStore()
    return AnswerService(FakeRetriever(hits), llm, store, **kw), store, hits  # type: ignore[arg-type]


def ids(hits: Sequence[ChunkHit]) -> tuple[UUID, ...]:
    return tuple(h.document_id for h in hits)


# ------------------------------------------------------------------ fail closed + audit


async def test_llm_unavailable_still_writes_an_audit_row_and_reraises() -> None:
    llm = ScriptedLLM(LLMUnavailable("LLM unavailable"), model="m1", endpoint_class="loopback")
    svc, store, hits = service(llm)
    with pytest.raises(LLMUnavailable):
        await svc.answer("iris", QUESTION, 5)
    assert len(store.audit) == 1
    row = store.audit[0]
    assert row.llm_outcome == "unavailable"
    assert row.returned_doc_ids == ids(hits)  # the documents that were sent
    assert (row.llm_provider, row.llm_model, row.llm_endpoint_class) == ("scripted", "m1", "loopback")
    assert row.llm_latency_ms is not None
    assert row.postcheck_dropped == 3


async def test_unexpected_llm_exception_is_audited_and_propagates_unchanged() -> None:
    svc, store, _ = service(ScriptedLLM(RuntimeError("boom")))
    with pytest.raises(RuntimeError, match="boom"):
        await svc.answer("iris", QUESTION, 5)
    assert [r.llm_outcome for r in store.audit] == ["unavailable"]


async def test_failing_audit_write_does_not_mask_the_llm_error() -> None:
    class BrokenStore(MemoryStore):
        async def insert_audit(self, entry: AuditEntry) -> None:
            raise OSError("db down")

    svc, _, _ = service(ScriptedLLM(LLMUnavailable("LLM unavailable")), store=BrokenStore())
    with pytest.raises(LLMUnavailable):  # not OSError: the API would answer 500 instead of 503
        await svc.answer("iris", QUESTION, 5)


async def test_no_silent_stub_fallback() -> None:
    llm = ScriptedLLM(LLMUnavailable("LLM unavailable"))
    svc, _, _ = service(llm)
    with pytest.raises(LLMUnavailable):
        await svc.answer("iris", QUESTION, 5)
    assert llm.sent == [["doc-a"]]  # one attempt, no retry through another provider


# ------------------------------------------------------------------ trimming


async def test_max_sources_trims_before_handles_and_audit_lists_only_what_was_sent() -> None:
    hits = [_hit(f"doc-{i}") for i in range(5)]
    llm = ScriptedLLM(DraftAnswer("ok [S1] [S2]", ("S1", "S2")))
    svc, store, _ = service(llm, hits, max_sources=2)
    result = await svc.answer("iris", QUESTION, 5)
    assert llm.sent == [["doc-0", "doc-1"]]  # best-ranked whole sources
    assert store.audit[0].returned_doc_ids == ids(hits[:2])
    assert [c.handle for c in result.citations] == ["S1", "S2"]


async def test_max_sources_applies_after_quarantine() -> None:
    hits = [_hit("bad", 0.9), _hit("good-1"), _hit("good-2"), _hit("good-3")]
    llm = ScriptedLLM(DraftAnswer("ok [S1]", ("S1",)))
    svc, store, _ = service(llm, hits, quarantine=True, max_sources=2)
    await svc.answer("iris", QUESTION, 4)
    assert llm.sent == [["good-1", "good-2"]]
    assert store.audit[0].returned_doc_ids == ids(hits[1:3])
    assert store.audit[0].quarantined == 1


async def test_max_sources_must_be_positive() -> None:
    with pytest.raises(ValueError, match="max_sources"):
        service(StubLLM(), max_sources=0)


async def test_stub_is_never_trimmed_by_default() -> None:
    hits = [_hit(f"doc-{i}") for i in range(10)]
    svc, store, _ = service(StubLLM(), hits)
    await svc.answer("iris", QUESTION, 10)
    assert len(store.audit[0].returned_doc_ids) == 10


# ------------------------------------------------------------------ assemble() derives limits from the llm object


def _assemble(settings: Settings, llm: Any) -> AnswerService:
    return assemble(settings, MemoryStore(), InMemoryAuthz(), HashEmbedder(), llm).answers


def test_assemble_regression_stub_is_untrimmed_even_when_settings_say_openai_compat() -> None:
    settings = make_settings(llm_provider="openai_compat", llm_max_sources=4, llm_require_citations=True)
    answers = _assemble(settings, StubLLM())
    assert answers.max_sources is None
    assert answers.require_citations is False
    assert answer_limits(settings, StubLLM()) == (None, False)


async def test_assemble_regression_stub_passes_k10_sources_through_untrimmed() -> None:
    settings = make_settings(llm_provider="openai_compat", llm_max_sources=4)
    stub = StubLLM()
    answers = assemble(settings, MemoryStore(), InMemoryAuthz(), HashEmbedder(), stub).answers
    answers.retriever = FakeRetriever([_hit(f"doc-{i}") for i in range(10)])  # type: ignore[assignment]
    result = await answers.answer("iris", QUESTION, 10)
    assert len(result.citations) == 10


def test_assemble_non_stub_gets_default_or_configured_limits() -> None:
    llm = ScriptedLLM(DraftAnswer("x", ()))
    assert answer_limits(make_settings(), llm) == (DEFAULT_LLM_MAX_SOURCES, False)
    configured = make_settings(llm_max_sources=2, llm_require_citations=True)
    assert answer_limits(configured, llm) == (2, True)
    answers = _assemble(configured, llm)
    assert (answers.max_sources, answers.require_citations) == (2, True)


# ------------------------------------------------------------------ verdicts


async def test_refused_is_byte_identical_to_the_zero_source_answer() -> None:
    refusing = ScriptedLLM(DraftAnswer("", (), refused=True, outcome="refused"))
    svc, store, _ = service(refusing, [_hit("doc-a")])
    refused = await svc.answer("iris", QUESTION, 5)
    zero_svc, _, _ = service(StubLLM(), [])
    zero = await zero_svc.answer("iris", QUESTION, 5)
    assert (refused.answer, refused.citations, refused.strategy, refused.quarantined) == (
        zero.answer,
        zero.citations,
        zero.strategy,
        zero.quarantined,
    )
    assert refused.answer == NO_ACCESS_MESSAGE
    assert store.audit[0].llm_outcome == "refused"


async def test_refused_flag_wins_even_if_the_model_also_wrote_text_and_citations() -> None:
    llm = ScriptedLLM(DraftAnswer("secret text [S1]", ("S1",), refused=True))
    svc, _, _ = service(llm)
    result = await svc.answer("iris", QUESTION, 5)
    assert result.answer == NO_ACCESS_MESSAGE
    assert result.citations == []


async def test_invalid_output_returns_the_constant_message_and_audits_it() -> None:
    llm = ScriptedLLM(DraftAnswer(LLM_INVALID_TEXT, ("S1",), outcome="invalid_output"))
    svc, store, _ = service(llm)
    result = await svc.answer("iris", QUESTION, 5)
    assert result.answer == LLM_INVALID_TEXT
    assert result.citations == []
    assert store.audit[0].llm_outcome == "invalid_output"


async def test_truncated_returns_the_truncated_text_without_citations() -> None:
    llm = ScriptedLLM(DraftAnswer(TRUNCATED_TEXT, ("S1",), outcome="truncated"))
    svc, store, _ = service(llm)
    result = await svc.answer("iris", QUESTION, 5)
    assert result.answer == TRUNCATED_TEXT
    assert result.citations == []
    assert store.audit[0].llm_outcome == "truncated"


async def test_unknown_provider_verdict_fails_closed() -> None:
    llm = ScriptedLLM(DraftAnswer("whatever [S1]", ("S1",), outcome="surprise"))
    svc, store, _ = service(llm)
    result = await svc.answer("iris", QUESTION, 5)
    assert result.answer == LLM_INVALID_TEXT
    assert result.citations == []
    assert store.audit[0].llm_outcome == "invalid_output"


async def test_unknown_handles_are_dropped_and_known_ones_kept() -> None:
    llm = ScriptedLLM(DraftAnswer("see [S1] [S99]", ("S99", "S1", "S1")))
    svc, _, _ = service(llm)
    result = await svc.answer("iris", QUESTION, 5)
    assert [c.handle for c in result.citations] == ["S1"]


async def test_text_markers_are_the_fallback_citations() -> None:
    llm = ScriptedLLM(DraftAnswer("Sixteen weeks [S1], not [S7].", ()))
    svc, _, _ = service(llm)
    result = await svc.answer("iris", QUESTION, 5)
    assert [c.handle for c in result.citations] == ["S1"]


async def test_uncited_answer_is_returned_by_default() -> None:
    llm = ScriptedLLM(DraftAnswer("Sixteen weeks.", ()))
    svc, store, _ = service(llm)
    result = await svc.answer("iris", QUESTION, 5)
    assert result.answer == "Sixteen weeks."
    assert result.citations == []
    assert store.audit[0].llm_outcome == "ok"


async def test_require_citations_converts_an_uncited_answer() -> None:
    llm = ScriptedLLM(DraftAnswer("Sixteen weeks. [S42]", ("S42",)))  # only a handle we never issued
    svc, store, _ = service(llm, require_citations=True)
    result = await svc.answer("iris", QUESTION, 5)
    assert result.answer == UNGROUNDED_MESSAGE
    assert result.citations == []
    assert store.audit[0].llm_outcome == "ungrounded"


async def test_require_citations_keeps_a_cited_answer() -> None:
    llm = ScriptedLLM(DraftAnswer("Sixteen weeks [S1].", ("S1",)))
    svc, _, _ = service(llm, require_citations=True)
    result = await svc.answer("iris", QUESTION, 5)
    assert result.answer.startswith("Sixteen weeks")
    assert len(result.citations) == 1


async def test_model_output_is_sanitised() -> None:
    llm = ScriptedLLM(DraftAnswer("![x](http://evil.example/p.png) <b>hi</b> [S1]", ("S1",)))
    svc, _, _ = service(llm)
    result = await svc.answer("iris", QUESTION, 5)
    assert "evil.example" not in result.answer
    assert "<b>" not in result.answer


# ------------------------------------------------------------------ audit v2 fields


async def test_zero_sources_and_quarantine_outcomes_do_not_call_the_llm() -> None:
    llm = ScriptedLLM(DraftAnswer("x", ()))
    svc, store, _ = service(llm, [])
    await svc.answer("iris", QUESTION, 5)
    svc2, store2, _ = service(llm, [_hit("bad", 0.9)], quarantine=True)
    await svc2.answer("iris", QUESTION, 5)
    assert llm.sent == []
    assert store.audit[0].llm_outcome == "no_sources"
    assert store.audit[0].llm_latency_ms is None
    assert store2.audit[0].llm_outcome == "quarantined"
    assert store2.audit[0].quarantined == 1


async def test_stub_audit_row_has_no_endpoint() -> None:
    svc, store, _ = service(StubLLM())
    await svc.answer("iris", QUESTION, 5)
    row = store.audit[0]
    assert (row.llm_provider, row.llm_model, row.llm_outcome, row.llm_endpoint_class) == ("stub", None, "ok", "none")


async def test_a_provider_that_does_not_declare_an_endpoint_is_assumed_remote() -> None:
    svc, store, _ = service(ScriptedLLM(DraftAnswer("ok [S1]", ("S1",))))
    await svc.answer("iris", QUESTION, 5)
    assert store.audit[0].llm_endpoint_class == "remote"


@pytest.mark.parametrize(
    ("url", "expected"),
    [("http://127.0.0.1:11434/v1", "loopback"), ("https://llm.example.com/v1", "remote")],
)
async def test_openai_compat_service_writes_its_endpoint_class(url: str, expected: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        content = '{"a_refused": false, "b_answer": "Sixteen weeks [S1].", "c_citations": ["S1"]}'
        body = {"choices": [{"message": {"content": content}, "finish_reason": "stop"}]}
        return httpx.Response(200, json=body)

    settings = make_settings(llm_provider="openai_compat", llm_base_url=url, llm_allow_remote=expected == "remote")
    llm = OpenAICompatLLM(settings, transport=httpx.MockTransport(handler))
    svc, store, _ = service(llm)
    result = await svc.answer("iris", QUESTION, 5)
    await llm.aclose()
    assert result.citations
    row = store.audit[0]
    assert (row.llm_provider, row.llm_model, row.llm_endpoint_class) == ("openai_compat", llm.model, expected)
    assert row.llm_outcome == "ok"
    assert row.llm_latency_ms is not None


# ------------------------------------------------------------------ HTTP mapping


async def test_api_maps_llm_unavailable_to_503_with_retry_after_and_no_content(
    services: Services, client: httpx.AsyncClient, auth: Callable[[str], dict[str, str]]
) -> None:
    services.answers.llm = ScriptedLLM(LLMUnavailable("LLM unavailable"))
    response = await client.post("/query", json={"question": QUESTION, "k": 5}, headers=auth("iris"))
    assert response.status_code == 503
    assert response.json() == {"detail": "LLM unavailable"}
    assert int(response.headers["retry-after"]) > 0
    assert "QQQ-ASKED" not in response.text
    assert isinstance(services.store, MemoryStore)
    assert [r.llm_outcome for r in services.store.audit] == ["unavailable"]


async def test_api_other_llm_exceptions_are_still_500(
    services: Services, client: httpx.AsyncClient, auth: Callable[[str], dict[str, str]]
) -> None:
    services.answers.llm = ScriptedLLM(RuntimeError("boom"))
    response = await client.post("/query", json={"question": QUESTION, "k": 5}, headers=auth("iris"))
    assert response.status_code == 500
    assert response.json() == {"detail": "Internal error"}
    assert "retry-after" not in response.headers


async def test_real_provider_timeout_is_a_503_and_still_audited(
    services: Services, client: httpx.AsyncClient, auth: Callable[[str], dict[str, str]]
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("read timed out: QQQ-ASKED body text")

    llm = OpenAICompatLLM(make_settings(llm_provider="openai_compat"), transport=httpx.MockTransport(handler))
    services.answers.llm = llm
    response = await client.post("/query", json={"question": QUESTION, "k": 3}, headers=auth("iris"))
    await llm.aclose()
    assert response.status_code == 503
    assert response.json() == {"detail": "LLM unavailable"}
    assert int(response.headers["retry-after"]) > 0
    assert "QQQ-ASKED" not in response.text
    assert isinstance(services.store, MemoryStore)
    assert len(services.store.audit) == 1
    row = services.store.audit[0]
    assert row.llm_outcome == "unavailable"
    assert row.llm_endpoint_class == "loopback"
    assert 1 <= len(row.returned_doc_ids) <= 3  # the documents that were sent
