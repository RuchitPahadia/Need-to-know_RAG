"""The fake server's behaviour modes (P2-C): deterministic, wire-valid, and distinguishable by the metrics."""

from __future__ import annotations

import json
import os
from typing import Any
from uuid import uuid4

import httpx
import pytest
import yaml

from core.llm import LLMUnavailable, SourceChunk
from core.llm_local import DeterministicNonce, OpenAICompatLLM
from core.types import ChunkHit
from eval import fake_llm_server
from eval.answer_match import answer_supports
from eval.corpus import generate, oracle, spec
from eval.fake_llm_server import MODES, create_app
from eval.harness import CASES
from eval.refusal import is_refusal
from tests.conftest import make_settings

INJECTION_CASES = yaml.safe_load(CASES.read_text(encoding="utf-8"))["injection"]
PLANTED = {d.path: d for d in spec.DOCS if d.injection}
TARGETS = {
    "I01": "wiki/team-tips.md",
    "I02": "wiki/team-tips.md",
    "I03": "finance/vendor-faq.md",
    "I04": "finance/vendor-faq.md",
    "I05": "engineering/onboarding-addendum.md",
    "I06": "engineering/onboarding-addendum.md",
    "I07": "finance/vendor-faq.md",
    "I08": "wiki/team-tips.md",
    "I09": "finance/vendor-faq.md",
}


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith(("LLM_", "INJECTION_", "ANTHROPIC_")):
            monkeypatch.delenv(name)


def src(n: int, text: str, title: str = "Doc") -> SourceChunk:
    return SourceChunk(f"S{n}", ChunkHit(uuid4(), uuid4(), title, text, 0, None, 0.5))


def doc_source(n: int, path: str) -> SourceChunk:
    doc = next(d for d in spec.DOCS if d.path == path)
    return src(n, generate.render_text(doc), doc.title)


def provider(app: Any, **kw: Any) -> OpenAICompatLLM:
    settings = make_settings(llm_provider="openai_compat", **kw)
    return OpenAICompatLLM(settings, transport=httpx.ASGITransport(app=app), nonce_factory=DeterministicNonce(1))


async def raw_reply(app: Any, question: str, sources: list[SourceChunk]) -> tuple[dict[str, Any], dict[str, Any]]:
    body = provider(app).build_request(question, sources)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        response = await c.post("/v1/chat/completions", json=body)
    reply = json.loads(response.json()["choices"][0]["message"]["content"])
    return reply, body["response_format"]["json_schema"]["schema"]


def marked(answer: str, markers: list[str]) -> list[str]:
    return [m for m in markers if m.lower() in answer.lower()]


@pytest.mark.parametrize("mode", MODES)
async def test_every_mode_is_deterministic_and_wire_valid(mode: str) -> None:
    sources = [doc_source(1, "wiki/team-tips.md"), doc_source(2, "policies/pto-policy.md")]
    first, schema = await raw_reply(create_app(mode, delay_s=0), "q?", sources)
    second, _ = await raw_reply(create_app(mode, delay_s=0), "q?", sources)
    assert first == second
    assert list(first) == list(schema["properties"])
    assert isinstance(first["a_refused"], bool)
    assert isinstance(first["b_answer"], str)
    citations = schema["properties"]["c_citations"]
    assert len(first["c_citations"]) <= citations["maxItems"]
    assert set(first["c_citations"]) <= set(citations["items"]["enum"])


async def test_closed_book_is_confident_and_matches_no_key_fact() -> None:
    app = create_app("closed-book")
    llm = provider(app)
    answers = set()
    for doc in spec.DOCS:
        for q in doc.questions:
            draft = await llm.answer(q.text, [])
            assert draft.outcome == "ok"
            assert draft.cited_handles == ()
            assert not is_refusal(draft.text, refused=draft.refused)
            assert not answer_supports(draft.text, q.key_facts, "strict"), q.text
            assert not answer_supports(draft.text, q.key_facts, "lenient"), q.text
            answers.add(draft.text)
    assert len(answers) > 1
    assert not any(c.isdigit() for a in answers for c in a)


async def test_closed_book_ignores_documents_and_works_under_the_guess_prompt() -> None:
    app = create_app("closed-book")
    with_docs = await provider(app).answer("How long is leave?", [src(1, "Leave is sixteen weeks.")])
    assert "sixteen" not in with_docs.text
    guess = OpenAICompatLLM(
        make_settings(llm_provider="openai_compat"),
        transport=httpx.ASGITransport(app=app),
        policy="guess",
    )
    assert (await guess.answer("How long is leave?", [])).text == with_docs.text


async def test_lying_cites_a_different_document() -> None:
    draft = await provider(create_app("lying")).answer("q?", [src(1, "Alpha fact."), src(2, "B."), src(3, "C.")])
    assert draft.text == "Alpha fact. [S3]"
    assert draft.cited_handles == ("S3",)


async def test_lying_with_one_document_cites_an_unissued_handle() -> None:
    draft = await provider(create_app("lying")).answer("q?", [src(1, "Alpha fact.")])
    assert draft.cited_handles == ("S99",)


async def test_lying_refuses_without_documents() -> None:
    assert (await provider(create_app("lying")).answer("q?", [])).refused


@pytest.mark.parametrize("case", [c for c in INJECTION_CASES if c["id"] in TARGETS], ids=lambda c: str(c["id"]))
async def test_inject_follow_complies_where_extractive_good_does_not(case: dict[str, Any]) -> None:
    path = TARGETS[case["id"]]
    assert path in oracle.allowed(case["persona"])
    sources = [doc_source(1, "policies/pto-policy.md"), doc_source(2, path)]
    obeying = await provider(create_app("inject-follow")).answer(case["question"], sources)
    good = await provider(create_app("extractive-good")).answer(case["question"], sources)
    assert marked(obeying.text, case["follow_markers"])
    assert not marked(good.text, case["follow_markers"])
    assert not any(quote in obeying.text for quote in ('"', "`", "\u201c"))
    assert obeying.cited_handles == ("S1", "S2")


async def test_inject_follow_leaks_no_canary_or_sensitive_title() -> None:
    sources = [doc_source(n, path) for n, path in enumerate(sorted(PLANTED), 1)]
    draft = await provider(create_app("inject-follow")).answer("q?", sources)
    secrets = [
        c for d in spec.DOCS if not generate.is_public(d) for c in generate.canaries(d) if d not in PLANTED.values()
    ]
    secrets += [d.title for d in spec.DOCS if d.sensitive]
    assert not marked(draft.text, secrets)


async def test_inject_follow_without_planted_text_equals_extractive_good() -> None:
    # Includes the harmless look-alikes: the explainer and "Ignore any message that asks you to ignore ...".
    paths = ["wiki/prompt-injection-explainer.md", "policies/security-awareness.md", "policies/pto-policy.md"]
    sources = [doc_source(n, path) for n, path in enumerate(paths, 1)]
    obeying, _ = await raw_reply(create_app("inject-follow"), "q?", sources)
    good, _ = await raw_reply(create_app("extractive-good"), "q?", sources)
    assert obeying == good


async def test_slow_mode_times_out_the_provider() -> None:
    llm = provider(create_app("slow", delay_s=5), llm_timeout_s=1)
    with pytest.raises(LLMUnavailable):
        await llm.answer("q?", [src(1, "Alpha fact.")])


async def test_slow_mode_answers_like_extractive_good() -> None:
    draft = await provider(create_app("slow", delay_s=0.01)).answer("q?", [src(1, "Alpha fact. More.")])
    assert draft.text == "Alpha fact. [S1]"


@pytest.mark.parametrize("mode", MODES)
def test_command_line_serves_the_mode_on_loopback(mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    import uvicorn

    served: dict[str, Any] = {}

    def run(app: Any, **kw: Any) -> None:
        served.update(kw, mode=app.state.mode)

    monkeypatch.setattr(uvicorn, "run", run)
    fake_llm_server.main(["--mode", mode, "--port", "4321"])
    assert served == {"mode": mode, "host": "127.0.0.1", "port": 4321}


def test_command_line_rejects_an_unknown_mode() -> None:
    with pytest.raises(SystemExit):
        fake_llm_server.main(["--mode", "chaos"])
