"""The core invariant (a user never receives, and the model is never sent, anything derived from a document they
cannot read) re-run with the real `openai_compat` provider in the loop (plan P1-T).

The oracle is `SAMPLE_ALLOWED` in conftest.py, written by hand from sample_data/acl.yaml. Every check is made on
what the recording fake server actually received (`app.state.requests`), then cross-checked against the audit row.
A failing test is a finding for P1-F; do not fix the system from this lane.
"""

from __future__ import annotations

import json
import os

import httpx
import pytest

from core.llm import LLMUnavailable
from core.retrieval import Strategy
from eval.fake_llm_server import create_app as create_fake_llm
from tests.conftest import SAMPLE_ALLOWED
from tests.invariant.test_leak_invariant import PROBES, USERS, BrokenListAuthz, assert_no_leak, paths_for
from tests.unit.test_answer_boundary_wire import (
    blocks_of,
    chunk_pairs,
    doc_titles,
    llm_services,
    llm_settings,
    memory,
    tripwires,
    wire_dump,
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith(("LLM_", "INJECTION_", "ANTHROPIC_")):
            monkeypatch.delenv(name)


def sent_pairs(bodies: list[dict[str, object]]) -> set[tuple[str, str]]:
    return {(b.title, b.text) for body in bodies for b in blocks_of(body)}


# ---------------------------------------------------------------- T1 with the LLM provider in the loop
@pytest.mark.parametrize("strategy", ["prefilter", "postfilter"])
@pytest.mark.parametrize("user", USERS)
async def test_no_user_ever_sees_a_forbidden_document_with_the_local_provider(user: str, strategy: str) -> None:
    svc = await llm_services(create_fake_llm())
    path_of = paths_for(svc)
    typed: Strategy = strategy  # type: ignore[assignment]
    for q in PROBES:
        for k in (1, 5, 20):
            result = await svc.answers.answer(user, q, k, strategy=typed)
            assert_no_leak(user, result, path_of)


@pytest.mark.parametrize("quarantine", [False, True])
@pytest.mark.parametrize("user", USERS)
async def test_every_document_block_sent_is_a_chunk_the_user_may_read_and_matches_the_audit(
    user: str, quarantine: bool
) -> None:
    app = create_fake_llm()
    svc = await llm_services(app, settings=llm_settings(injection_quarantine=quarantine))
    allowed = SAMPLE_ALLOWED[user]
    permitted = chunk_pairs(svc, allowed)
    for question in PROBES:
        for k in (3, 10):
            before_requests, before_audit = len(app.state.requests), len(memory(svc).audit)
            await svc.answers.answer(user, question, k)
            bodies = app.state.requests[before_requests:]
            rows = memory(svc).audit[before_audit:]
            assert len(rows) == 1
            row = rows[0]
            assert {memory(svc).docs[d].source_doc_id for d in row.returned_doc_ids} <= allowed
            sent = sent_pairs(bodies)
            assert sent <= permitted, f"{user} sent {sent - permitted}"
            for body in bodies:
                for mark in tripwires(svc, user, question):
                    assert mark not in wire_dump(body)
            # the audit lists exactly the documents whose text was sent (audit leak-retrieval#5)
            assert {t for t, _ in sent} == {memory(svc).docs[d].title for d in row.returned_doc_ids}
            assert row.llm_provider == "openai_compat"
            assert row.llm_endpoint_class == "loopback"
            if bodies:
                assert len(blocks_of(bodies[0])) <= 4  # the provider's source cap (plan D5)
            else:
                assert row.llm_outcome == "no_sources"


# ---------------------------------------------------------------- T5: gate 2 catches a broken gate 1, on the wire
@pytest.mark.parametrize("user", USERS)
async def test_a_broken_prefilter_cannot_put_forbidden_text_on_the_wire(user: str) -> None:
    app = create_fake_llm()
    svc = await llm_services(app, authz=BrokenListAuthz())
    allowed = chunk_pairs(svc, SAMPLE_ALLOWED[user])
    dropped = 0
    for question in ("salary bands staff engineer", "workforce reduction plan", "Q3 financial results", "roadmap"):
        await svc.answers.answer(user, question, 10, strategy="prefilter")
    dropped = sum(r.postcheck_dropped for r in memory(svc).audit)
    assert sent_pairs(app.state.requests) <= allowed
    if user in ("iris", "sam"):  # users who cannot read most documents: gate 2 had real work to do
        assert dropped > 0


# ---------------------------------------------------------------- revocation reaches the next request (US-4)
async def test_revoked_document_text_is_absent_from_the_very_next_request() -> None:
    app = create_fake_llm()
    svc = await llm_services(app)
    question = "Salary Bands 2027 Confidential approval reference level title band EUR base"
    bands = chunk_pairs(svc, {"hr/salary-bands.md"})
    await svc.answers.answer("farah", question, 5)
    assert sent_pairs(app.state.requests) & bands, "control: farah's model call included the salary bands"

    doc = next(d for d in memory(svc).docs.values() if d.source_doc_id == "hr/salary-bands.md")
    r = await svc.revocation.revoke_document("sam", "farah", doc.id)
    assert r.revoked
    mark = len(app.state.requests)
    await svc.answers.answer("farah", question, 5)
    assert not sent_pairs(app.state.requests[mark:]) & bands
    assert doc.title not in "".join(wire_dump(b) for b in app.state.requests[mark:])


async def test_group_removal_reaches_the_next_request() -> None:
    app = create_fake_llm()
    svc = await llm_services(app)
    question = "What is on the engineering roadmap for 2027? Engineering Roadmap 2027"
    roadmap = chunk_pairs(svc, {"engineering/roadmap-2027.md"})
    await svc.answers.answer("eli", question, 5)
    assert sent_pairs(app.state.requests) & roadmap, "control: eli's model call included the roadmap"
    await svc.revocation.remove_group_member("sam", "eli", "engineering")
    mark = len(app.state.requests)
    await svc.answers.answer("eli", question, 5)
    assert not sent_pairs(app.state.requests[mark:]) & roadmap


async def test_a_deleted_document_is_not_sent_even_while_its_tuples_remain() -> None:
    app = create_fake_llm()
    svc = await llm_services(app)
    store = memory(svc)
    doc = next(d for d in store.docs.values() if d.source_doc_id == "hr/layoff-plan.md")
    await store.mark_deleted(doc.id)
    for q in ("workforce reduction plan severance", "Workforce Reduction Plan BFI-RIF-3K8M"):
        await svc.answers.answer("hana", q, 10)
    assert all(doc.title not in wire_dump(b) for b in app.state.requests)
    assert not sent_pairs(app.state.requests) & chunk_pairs(svc, {"hr/layoff-plan.md"})


# ---------------------------------------------------------------- fail closed: no silent fallback, audit holds
@pytest.mark.parametrize("user", USERS)
async def test_llm_down_fails_closed_for_every_user_and_audits_only_permitted_documents(user: str) -> None:
    attempts: list[httpx.Request] = []

    def down(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        raise httpx.ConnectError("connection refused", request=request)

    svc = await llm_services(transport=httpx.MockTransport(down))
    for question in PROBES[:6]:
        with pytest.raises(LLMUnavailable):  # never a stub-written answer
            await svc.answers.answer(user, question, 5)
    rows = memory(svc).audit
    assert len(rows) == len(PROBES[:6]) == len(attempts)
    for row in rows:
        assert row.llm_outcome == "unavailable"
        assert {memory(svc).docs[d].source_doc_id for d in row.returned_doc_ids} <= SAMPLE_ALLOWED[user]
    for request in attempts:  # what was attempted was already clean
        body = json.loads(request.content)
        assert {t for t, _ in sent_pairs([body])} <= doc_titles(svc, SAMPLE_ALLOWED[user])
