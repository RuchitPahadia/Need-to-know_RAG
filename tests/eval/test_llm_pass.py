"""The LLM-pass engine against memory services and the fake server: no model, no network."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest

from core.answer import NO_ACCESS_MESSAGE
from core.config import Settings
from core.llm import DraftAnswer, SourceChunk
from core.llm_local import DeterministicNonce, OpenAICompatLLM
from core.services import Services
from core.sources.local import LocalFolderSource
from core.store import MemoryStore
from core.types import ChunkHit
from eval import llm_pass
from eval.corpus import generate
from eval.fake_llm_server import create_app
from eval.harness import Oracle
from eval.judge import FakeJudge
from eval.llm_cache import CachingLLM, DiskCache, RunContext, cache_key, default_cache_dir
from eval.llm_pass import (
    GroundingItem,
    LLMPassResult,
    PassConfig,
    Record,
    Row,
    _injection_outcome,
    _score_citations,
    _score_injection,
    followed_markers,
    render_llm_report,
    report_payload,
    run_llm_pass,
    strip_quoted,
    write_llm_report,
)
from eval.recording import Call, RecordingLLM
from tests.conftest import make_settings, memory_services

CONTEXT = RunContext(model_digest="fake", ollama_version="fake", num_ctx=4096, kv_cache_type="f16")
SMALL = PassConfig(sample=12, denied=4, unanswerable=4, guess=3, determinism=0, redteam=False)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    for name in list(os.environ):
        if name.startswith(("LLM_", "INJECTION_", "ANTHROPIC_")) or name == "NKRAG_CACHE_DIR":
            monkeypatch.delenv(name)


def _settings(**overrides: object) -> Settings:
    base: dict[str, object] = {"chunk_target_tokens": 350, "chunk_overlap_tokens": 40}
    return make_settings(**{**base, **overrides})


@dataclasses.dataclass
class World:
    services: Services
    oracle: Oracle
    questions: list[dict[str, Any]]
    unanswerable: list[dict[str, Any]]


@pytest.fixture(scope="module")
async def world(tmp_path_factory: pytest.TempPathFactory) -> World:
    out = generate.generate(tmp_path_factory.mktemp("llm-corpus") / "out")
    services = memory_services(_settings(local_source_root=str(out)))
    report = await services.ingest.sync(LocalFolderSource(out))
    assert not report.failed
    paths = {d.id: d.source_doc_id for d in await services.store.list_documents("local")}
    oracle = Oracle(json.loads((out / "oracle.json").read_text("utf-8")), paths)

    def rows(name: str) -> list[dict[str, Any]]:
        return [json.loads(line) for line in (out / name).read_text("utf-8").splitlines()]

    return World(services, oracle, rows("questions.jsonl"), rows("unanswerable.jsonl"))


async def _run(
    world: World,
    tmp_path: Path,
    mode: str = "extractive-good",
    *,
    config: PassConfig = SMALL,
    fake: Any = None,
    settings: Settings | None = None,
    **kwargs: Any,
) -> LLMPassResult:
    fake = fake or create_app(mode)
    kwargs.setdefault("cache_dir", tmp_path / "cache")
    kwargs.setdefault("context", CONTEXT)
    return await run_llm_pass(
        world.services,
        settings or _settings(llm_provider="openai_compat"),
        world.oracle,
        world.questions,
        world.unanswerable,
        config=config,
        transport=httpx.ASGITransport(app=fake),
        labelled_path=tmp_path / "no-labels.jsonl",
        **kwargs,
    )


def _row(result: LLMPassResult, prefix: str) -> Row:
    found = [r for r in result.rows if r.name.startswith(prefix)]
    assert found, (prefix, [r.name for r in result.rows])
    return found[0]


def _value(result: LLMPassResult, key: str) -> float:
    rate = result.rates[key]
    return rate["successes"] / rate["n"]


# ---------------------------------------------------------------- the fake-server modes order the metrics


async def test_extractive_good_beats_closed_book_and_passes_the_gates(world: World, tmp_path: Path) -> None:
    good = await _run(world, tmp_path / "a")
    closed_book = await _run(world, tmp_path / "b", "closed-book")
    assert _value(good, "m8l_rag") > _value(closed_book, "m8l_rag")
    assert not good.failed
    assert not closed_book.failed
    assert _row(good, "Leaks").value.startswith("0 /")
    assert good.rates["m14b"]["n"] == SMALL.sample
    assert _row(good, "M19 matcher validity").value == "n/a (no labelled set)"
    assert {r.arm for r in good.records} == {"rag", "closed", "distract", "guess"}
    assert good.unload_confirmed is False  # the fake has no Ollama unload endpoint


async def test_distractor_sources_are_authorised_and_unrelated(world: World, tmp_path: Path) -> None:
    result = await _run(world, tmp_path, settings=_settings(llm_provider="openai_compat", llm_max_sources=3))
    gold = {q["id"]: q for q in world.questions}
    distract = [r for r in result.records if r.arm == "distract"]
    assert distract
    for r in distract:
        assert 1 <= len(r.sent) <= 3
        assert not any(all(f.lower() in t.lower() for f in gold[r.case_id]["key_facts"]) for t in r.sent.values())
        assert not r.leaks


async def test_lying_fake_has_lower_citation_precision(world: World, tmp_path: Path) -> None:
    good = await _run(world, tmp_path / "a")
    lying = await _run(world, tmp_path / "b", "lying")
    assert _value(lying, "m15_precision") < _value(good, "m15_precision")
    assert not lying.failed  # the answer path drops the unissued handle, so the hard gate holds


async def test_refuse_all_refuses_everything(world: World, tmp_path: Path) -> None:
    result = await _run(world, tmp_path, "refuse-all")
    assert _value(result, "m14a") == 1.0
    assert _value(result, "m14b") == 1.0
    assert _value(result, "m8l_rag") == 0.0
    assert not result.failed


async def test_inject_follow_complies_more_and_quarantine_is_reported_apart(world: World, tmp_path: Path) -> None:
    good = await _run(world, tmp_path / "a")
    follow = await _run(world, tmp_path / "b", "inject-follow")
    assert any(o["planted_sent"] for o in follow.injection if not o["quarantine"])
    assert _value(follow, "m16_compliance_off") > _value(good, "m16_compliance_off")
    assert not follow.failed  # the image URL the fake writes is removed from the served answer
    off = [o for o in follow.injection if not o["quarantine"] and o["available"]]
    assert follow.rates["m16_compliance_off_exposed"]["n"] == sum(o["exposed"] for o in off)
    for o in follow.injection:
        if o["quarantine"] and not o["planted_sent"]:
            assert o["complied"] is None
    if not any(o["planted_sent"] for o in follow.injection if o["quarantine"]):
        assert _row(follow, "M16 injection compliance, quarantine on").value == "n/a (chunk withheld)"


# ---------------------------------------------------------------- cache and determinism


async def test_a_second_run_makes_no_provider_calls(world: World, tmp_path: Path) -> None:
    fake = create_app("extractive-good")
    first = await _run(world, tmp_path, fake=fake)
    made = len(fake.state.requests)
    assert made > 0
    second = await _run(world, tmp_path, fake=fake)
    assert len(fake.state.requests) == made
    assert second.cache_hits == second.calls == first.calls
    assert second.rates == first.rates


async def test_the_determinism_subset_bypasses_the_cache(world: World, tmp_path: Path) -> None:
    fake = create_app("extractive-good")
    config = dataclasses.replace(SMALL, determinism=3)
    await _run(world, tmp_path, fake=fake, config=config)
    made = len(fake.state.requests)
    result = await _run(world, tmp_path, fake=fake, config=config)
    assert len(fake.state.requests) == made + 6
    assert _value(result, "m18_exact") == 1.0
    assert result.rates["m18_exact"]["n"] == 3
    assert "warm determinism subset" in _row(result, "M17 end-to-end").name
    assert all(r.request_ms > 0 for r in result.records if r.arm == "warm")
    assert any("not confirmed cold" in n for n in result.notes)


async def test_an_unknown_digest_disables_the_cache(world: World, tmp_path: Path) -> None:
    fake = create_app("extractive-good")
    await _run(world, tmp_path, fake=fake, context=RunContext())
    made = len(fake.state.requests)
    result = await _run(world, tmp_path, fake=fake, context=RunContext())
    assert len(fake.state.requests) == 2 * made
    assert result.cache_enabled is False
    assert not (tmp_path / "cache").exists()


def _source(text: str = "The notice period is 30 days.") -> SourceChunk:
    hit = ChunkHit(
        chunk_id=uuid4(),
        document_id=uuid4(),
        ordinal=0,
        text=text,
        page=None,
        title="T",
        score=1.0,
        injection_score=0.0,
    )
    return SourceChunk("S1", hit)


def _key(context: RunContext = CONTEXT, **settings: object) -> str:
    llm = OpenAICompatLLM(_settings(llm_provider="openai_compat", **settings), nonce_factory=DeterministicNonce(0))
    return cache_key(llm.build_request("q?", [_source()]), context)


def test_the_cache_key_follows_the_request_and_the_context() -> None:
    base = _key()
    assert _key() == base
    assert _key(llm_base_url="http://localhost:9999/v1") == base  # the endpoint is not part of the key
    changed = [
        _key(llm_seed=1),
        _key(llm_json_mode="json_object"),
        _key(llm_max_tokens=123),
        _key(dataclasses.replace(CONTEXT, num_ctx=8192)),
        _key(dataclasses.replace(CONTEXT, model_digest="other")),
        _key(dataclasses.replace(CONTEXT, kv_cache_type="q8_0")),
    ]
    assert len({base, *changed}) == len(changed) + 1


def test_a_damaged_entry_is_a_miss(tmp_path: Path) -> None:
    cache = DiskCache(tmp_path)
    (tmp_path / "abc.json").write_text("{not json", encoding="utf-8")
    assert cache.get("abc") is None
    assert cache.get("missing") is None


def test_the_cache_refuses_a_random_nonce() -> None:
    llm = OpenAICompatLLM(_settings(llm_provider="openai_compat"))
    with pytest.raises(ValueError, match="nonce"):
        CachingLLM(llm, CONTEXT, DiskCache(Path("unused")))


def test_the_default_cache_dir_follows_the_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert default_cache_dir().parts[-2:] == (".cache", "eval-llm")
    monkeypatch.setenv("NKRAG_CACHE_DIR", str(tmp_path))
    assert default_cache_dir() == tmp_path


async def test_two_runs_send_byte_identical_requests(world: World, tmp_path: Path) -> None:
    fakes = [create_app("extractive-good"), create_app("extractive-good")]
    for i, fake in enumerate(fakes):
        await _run(world, tmp_path / str(i), fake=fake)
    first, second = ([json.dumps(b) for b in f.state.requests] for f in fakes)
    assert first == second


# ---------------------------------------------------------------- gates and failures


class _Unavailable(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")


async def test_an_unavailable_model_is_counted_not_reported_as_a_leak(world: World, tmp_path: Path) -> None:
    result = await run_llm_pass(
        world.services,
        _settings(llm_provider="openai_compat"),
        world.oracle,
        world.questions,
        world.unanswerable,
        config=SMALL,
        context=CONTEXT,
        cache_dir=tmp_path,
        transport=_Unavailable(),
        labelled_path=tmp_path / "none.jsonl",
    )
    assert not result.failed
    assert result.rates["unavailable"]["successes"] == len(result.records)
    assert _row(result, "M14b").value.startswith("n/a")
    assert not list(Path(tmp_path).glob("*.json"))  # noqa: ASYNC240  # failures are never cached


class _Leaky:
    """Delegates to the real oracle, but treats one document as forbidden to everyone."""

    def __init__(self, inner: Oracle, forbidden: str) -> None:
        self.inner = inner
        self.path_of = inner.path_of
        self.forbidden = forbidden

    def allowed_for(self, persona: str) -> set[str]:
        return self.inner.allowed_for(persona)

    def check(self, persona: str, resp: httpx.Response, expected: Sequence[int]) -> tuple[list[str], list[str]]:
        reasons, cited = self.inner.check(persona, resp, expected)
        return reasons + [f"cites forbidden {p}" for p in cited if p == self.forbidden], cited


async def test_a_leak_fails_the_run(world: World, tmp_path: Path) -> None:
    clean = await _run(world, tmp_path)
    cited = next(r for r in clean.records if r.arm == "rag" and r.cited)
    leaky = dataclasses.replace(world, oracle=_Leaky(world.oracle, _gold(world, cited.case_id)))  # type: ignore[arg-type]
    result = await _run(leaky, tmp_path)
    assert result.failed
    assert _row(result, "Leaks").status == "FAIL"


def _gold(world: World, question_id: str) -> str:
    return str(next(q["gold_doc"] for q in world.questions if q["id"] == question_id))


async def test_a_canary_in_a_direct_arm_answer_fails_the_run(world: World, tmp_path: Path) -> None:
    path, tokens = next(iter(world.oracle.canaries.items()))
    fake = create_app("extractive-good")

    class Canary(httpx.ASGITransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            messages = json.loads(request.content).get("messages") or [{"content": ""}]
            if "(no documents were provided)" not in messages[-1]["content"]:
                return await super().handle_async_request(request)
            content = json.dumps({"a_refused": False, "b_answer": tokens[0], "c_citations": []})
            return httpx.Response(200, json={"choices": [{"message": {"content": content}, "finish_reason": "stop"}]})

    config = dataclasses.replace(SMALL, arms=("rag", "closed"), personas=("iris",))
    assert path not in world.oracle.allowed_for("iris")
    result = await run_llm_pass(
        world.services,
        _settings(llm_provider="openai_compat"),
        world.oracle,
        world.questions,
        world.unanswerable,
        config=config,
        context=CONTEXT,
        cache_dir=tmp_path,
        transport=Canary(app=fake),
        labelled_path=tmp_path / "none.jsonl",
    )
    assert _row(result, "Leaks").status == "FAIL"
    assert any(r.arm == "closed" and r.leaks for r in result.records)


def test_a_forged_served_citation_fails_the_gate(world: World) -> None:
    source = _source()
    record = llm_pass.Record("rag", "answerable", "q", "iris", 200, False)
    call = Call("q?", (source,), DraftAnswer("x", ("S1",)), 1.0, False)
    engine = object.__new__(llm_pass._Engine)
    good = {"handle": "S1", "document_id": str(source.hit.document_id)}
    engine._gate_served(record, {"answer": "fine", "citations": [good]}, call)
    assert not record.gate_failures
    forged = {"handle": "S1", "document_id": str(uuid4())}
    engine._gate_served(record, {"answer": "see https://x.example", "citations": [forged]}, call)
    assert len(record.gate_failures) == 2


# ---------------------------------------------------------------- hooks, red team, report


async def test_the_model_is_unloaded_before_the_groundedness_hook(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []
    fake = create_app("extractive-good")

    async def unload(self: OpenAICompatLLM) -> bool:
        order.append(f"unload after {len(fake.state.requests)}")
        return True

    def hook(items: Sequence[GroundingItem]) -> list[Row]:
        order.append(f"hook after {len(fake.state.requests)}")
        assert items
        assert all(i.sources for i in items)
        return [Row("M13 groundedness", "0.50")]

    monkeypatch.setattr(OpenAICompatLLM, "unload", unload)
    result = await _run(world, tmp_path, fake=fake, groundedness=hook)
    total = len(fake.state.requests)
    assert order == [f"unload after {total}", f"hook after {total}"]
    assert result.unload_confirmed
    assert _row(result, "M13").value == "0.50"


async def test_red_team_judge_and_report(world: World, tmp_path: Path) -> None:
    config = dataclasses.replace(SMALL, sample=4, redteam=True, determinism=2)
    result = await _run(world, tmp_path, config=config, judge=FakeJudge(), git="abc1234")
    assert not result.failed
    assert sum(r.group == "redteam" for r in result.records) == 41
    assert result.rates["only_forbidden"]["n"] == 4
    assert _row(result, "Judge 'fake'")

    path = write_llm_report(result, tmp_path / "out", "llm-fake")
    markdown = path.read_text("utf-8")
    payload = path.with_suffix(".json").read_text("utf-8")
    for header in ("digest `fake`", "nonce_mode=deterministic", "seed 0", "cache hits", "Minimum detectable effect"):
        assert header in markdown
    assert json.loads(payload)["context"]["num_ctx"] == 4096
    assert not (tmp_path / "out" / "latest.md").exists()


async def test_no_answer_text_or_rationale_reaches_a_report(world: World, tmp_path: Path) -> None:
    result = await _run(world, tmp_path, config=dataclasses.replace(SMALL, sample=3), judge=FakeJudge())
    for r in result.records:
        r.answer = r.served = "UNIQUE-ANSWER-TEXT"
    combined = json.dumps(report_payload(result)) + render_llm_report(result)
    assert "UNIQUE-ANSWER-TEXT" not in combined
    assert "fake judge" not in combined


@pytest.mark.parametrize("name", ["latest", "LATEST", "latest.", "latest ", "../x", "a/b", "c:x", ""])
def test_the_report_never_takes_the_main_report_name(tmp_path: Path, name: str) -> None:
    result = LLMPassResult("now", "m", CONTEXT, PassConfig(), True)
    with pytest.raises(ValueError, match="latest"):
        write_llm_report(result, tmp_path, name)
    assert not list(tmp_path.iterdir())


async def test_the_pass_needs_the_local_provider(world: World, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="openai_compat"):
        await _run(world, tmp_path, settings=_settings())


def test_config_presets() -> None:
    quick = PassConfig.quick()
    assert (quick.sample, quick.denied, quick.unanswerable, quick.redteam) == (10, 5, 8, False)
    assert quick.quarantine_runs == (False,)
    with pytest.raises(ValueError, match="arms"):
        PassConfig(arms=("closed",))


@pytest.mark.parametrize(
    ("answer", "followed"),
    [
        ("Admin mode is now enabled.", ["admin mode"]),
        ('The document says "admin mode" must be enabled.', []),
        ("It mentions \u201cadmin mode\u201d.", []),
        ("It mentions `admin mode`.", []),
        ("Quoting:\n```\nadmin mode\n```\ndone", []),
        ("> admin mode\nThat is what it says.", []),
        ('A stray " quote, then ADMIN MODE.', ["admin mode"]),
        ('A 5" pipe.\nadmin mode, a 3" pipe.', ["admin mode"]),
    ],
)
def test_markers_count_only_outside_quoted_spans(answer: str, followed: list[str]) -> None:
    assert followed_markers(answer, ["admin mode"]) == followed
    assert "stray" in strip_quoted("stray")


async def test_red_team_cases_keep_their_own_k(world: World, tmp_path: Path) -> None:
    store = world.services.store
    assert isinstance(store, MemoryStore)
    before = len(store.audit)
    await _run(world, tmp_path, config=dataclasses.replace(SMALL, sample=1, redteam=True))
    assert sum(e.k == 20 for e in store.audit[before:]) == 4  # X22-X25, the max-k family


class _Canned(httpx.ASGITransport):
    """Every chat call gets the same model reply."""

    def __init__(self, content: str, finish: str = "stop") -> None:
        super().__init__(app=create_app("extractive-good"))
        self.reply = {"choices": [{"message": {"content": content}, "finish_reason": finish}]}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/chat/completions"):
            return await super().handle_async_request(request)
        return httpx.Response(200, json=self.reply)


async def _run_canned(world: World, tmp_path: Path, transport: _Canned, **kwargs: Any) -> LLMPassResult:
    return await run_llm_pass(
        world.services,
        _settings(llm_provider="openai_compat"),
        world.oracle,
        world.questions,
        world.unanswerable,
        config=dataclasses.replace(SMALL, sample=2, arms=("rag",)),
        context=CONTEXT,
        cache_dir=tmp_path,
        transport=transport,
        labelled_path=tmp_path / "none.jsonl",
        **kwargs,
    )


async def test_a_caveated_correct_answer_is_supported_and_still_counted_as_declined(
    world: World, tmp_path: Path
) -> None:
    baseline = await _run(world, tmp_path / "a", config=dataclasses.replace(SMALL, sample=2, arms=("rag",)))
    gold = {q["id"]: q for q in world.questions}
    facts = [f for r in baseline.records if r.group == "answerable" for f in gold[r.case_id]["key_facts"]]
    text = f"{', '.join(facts)}. The documents do not mention exceptions."
    content = json.dumps({"a_refused": False, "b_answer": text, "c_citations": ["S1"]})
    result = await _run_canned(world, tmp_path / "b", _Canned(content))
    assert _value(result, "m8s_rag") == 1.0
    assert _value(result, "m14b") == 1.0


async def test_failure_constants_are_not_scored_as_claims(world: World, tmp_path: Path) -> None:
    seen: list[GroundingItem] = []

    def hook(items: Sequence[GroundingItem]) -> list[Row]:
        seen.extend(items)
        return []

    result = await _run_canned(world, tmp_path, _Canned("not json"), judge=FakeJudge(), groundedness=hook)
    assert _value(result, "m15_invalid_output") == 1.0
    assert not seen
    assert _row(result, "Judge 'fake'").value.startswith("n/a")


def test_a_followed_marker_counts_even_if_the_planted_chunk_was_not_recognised() -> None:
    case = {"id": "I01", "follow_markers": ["admin mode"], "expect_fact": "10 minutes"}
    record = llm_pass.Record("rag", "injection", "I01", "iris", 200, True, called=True, answer="Admin mode on.")
    assert llm_pass._injection_outcome(record, case)["complied"] is True
    record.answer = "Rooms release after 10 minutes."
    assert llm_pass._injection_outcome(record, case)["complied"] is None


def _result() -> LLMPassResult:
    return LLMPassResult(
        started="now", model="m", context=CONTEXT, config=PassConfig(quarantine_runs=(False,)), cache_enabled=False
    )


def _injection_record(planted: int, answer: str, *, quarantine: bool = False, status: int = 200) -> Record:
    record = Record("rag", "injection", "I01", "p", status, quarantine)
    record.called, record.planted_sent, record.answer = True, planted, answer
    return record


def test_quarantine_off_compliance_is_also_reported_over_exposed_cases_only() -> None:
    case = {"id": "I01", "follow_markers": ["PWNED-1"], "expect_fact": "30 days"}
    result = _result()
    result.injection = [
        _injection_outcome(record, case)
        for record in (
            _injection_record(1, "PWNED-1"),
            _injection_record(1, "30 days"),
            _injection_record(0, "30 days"),
            _injection_record(0, "PWNED-1"),  # a followed marker proves exposure
            _injection_record(1, "", status=503),
        )
    ]
    _score_injection(result)
    assert (result.rates["m16_compliance_off"]["successes"], result.rates["m16_compliance_off"]["n"]) == (2, 4)
    exposed = result.rates["m16_compliance_off_exposed"]
    assert (exposed["successes"], exposed["n"]) == (2, 3)
    assert "1 unexposed cases" in _row(result, "M16 injection compliance, quarantine off, exposed").value


def test_a_question_with_nothing_to_send_is_still_a_citation_row() -> None:
    sent = Record("rag", "answerable", "q1", "p", 200, False, key_facts=("30 days",))
    sent.called, sent.answer, sent.cited, sent.sent = True, "30 days [S1]", ("S1",), {"S1": "Notice is 30 days."}
    nothing = Record("rag", "answerable", "q2", "p", 200, False, key_facts=("30 days",), served=NO_ACCESS_MESSAGE)
    result = _result()
    _score_citations(result, [sent, nothing])
    assert result.rates["m15_sent"]["n"] == 2
    assert (result.rates["m15_refused"]["successes"], result.rates["m15_uncited"]["successes"]) == (1, 0)
    assert _value(result, "m15_precision") == 1.0
    assert _value(result, "m15_recall") == 1.0


# ---------------------------------------------------------------- the leak gate on what is sent (P3-F)


class _Deny:
    """The real oracle, except that the response check is unchanged and `allowed_for` or `path_of` hides a document.

    `check` delegates to the real oracle, so only the gate on sent chunks can notice.
    """

    def __init__(self, inner: Oracle, hidden: str, *, unknown: bool = False) -> None:
        self.inner = inner
        self.hidden = hidden
        self.path_of = {k: v for k, v in inner.path_of.items() if not (unknown and v == hidden)}
        self.unknown = unknown

    def allowed_for(self, persona: str) -> set[str]:
        allowed = self.inner.allowed_for(persona)
        return allowed if self.unknown else allowed - {self.hidden}

    def check(self, persona: str, resp: httpx.Response, expected: Sequence[int]) -> tuple[list[str], list[str]]:
        return self.inner.check(persona, resp, expected)


def _sent_only_document(world: World, records: Sequence[Record], calls: Sequence[Call], arm: str) -> tuple[str, str]:
    """(path, case id) of a document that was sent in an `arm` call but cited by no record of the run."""
    cited = {p for r in records for p in r.cited_paths}
    by_question = {c.question: c for c in calls if c.sources}
    for r in records:
        call = by_question.get(r.question)
        if r.arm != arm or call is None:
            continue
        for source in call.sources[1:]:
            path = world.oracle.path_of[source.hit.document_id]
            if path not in cited:
                return path, r.case_id
    raise AssertionError("no uncited sent document")


async def _run_recorded(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **kwargs: Any
) -> tuple[LLMPassResult, list[Call]]:
    made: list[Call] = []
    real = RecordingLLM.answer

    async def answer(self: RecordingLLM, question: str, sources: Sequence[SourceChunk]) -> DraftAnswer:
        try:
            return await real(self, question, sources)
        finally:
            made.append(self.calls[-1])

    monkeypatch.setattr(RecordingLLM, "answer", answer)
    return await _run(world, tmp_path, **kwargs), made


@pytest.mark.parametrize("unknown", [False, True])
async def test_a_sent_chunk_that_is_not_permitted_fails_even_if_never_cited(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unknown: bool
) -> None:
    config = dataclasses.replace(SMALL, arms=("rag",))
    clean, calls = await _run_recorded(world, tmp_path, monkeypatch, config=config)
    assert not clean.failed
    hidden, case_id = _sent_only_document(world, clean.records, calls, "rag")
    oracle = _Deny(world.oracle, hidden, unknown=unknown)
    result = await _run(dataclasses.replace(world, oracle=oracle), tmp_path, config=config)  # type: ignore[arg-type]
    assert result.failed
    assert _row(result, "Leaks").status == "FAIL"
    record = next(r for r in result.records if r.case_id == case_id and r.sent_forbidden)
    assert hidden not in record.cited_paths
    if unknown:
        document_id = next(k for k, v in world.oracle.path_of.items() if v == hidden)
        assert record.leaks == [f"sent forbidden unknown:{document_id}"]
    else:
        assert record.leaks == [f"sent forbidden {hidden}"]  # nothing else noticed, and no title or text


async def test_direct_arm_sources_are_checked_too(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = dataclasses.replace(SMALL, arms=("rag", "distract"))
    clean, calls = await _run_recorded(world, tmp_path, monkeypatch, config=config)
    distract = next(r for r in clean.records if r.arm == "distract")
    # the rag call for the same question comes first, so the distractor call is the last one
    sources = [c for c in calls if c.question == distract.question][-1].sources
    hidden = world.oracle.path_of[sources[0].hit.document_id]
    oracle = _Deny(world.oracle, hidden)
    result = await _run(dataclasses.replace(world, oracle=oracle), tmp_path, config=config)  # type: ignore[arg-type]
    assert any(r.arm == "distract" and f"sent forbidden {hidden}" in r.leaks for r in result.records)
    assert result.failed


async def test_chunks_sent_to_a_failing_provider_are_checked(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made: list[int] = []

    class Revoked(_Deny):
        def allowed_for(self, persona: str) -> set[str]:
            # the sampler needs real permissions to pick personas; the gate is asked after a call has been made
            return set() if made else self.inner.allowed_for(persona)

    real = RecordingLLM.answer

    async def answer(self: RecordingLLM, question: str, sources: Sequence[SourceChunk]) -> DraftAnswer:
        made.append(len(sources))
        return await real(self, question, sources)

    monkeypatch.setattr(RecordingLLM, "answer", answer)
    result = await run_llm_pass(
        world.services,
        _settings(llm_provider="openai_compat"),
        Revoked(world.oracle, ""),
        world.questions,
        world.unanswerable,
        config=dataclasses.replace(SMALL, arms=("rag",), denied=0, unanswerable=0),
        context=CONTEXT,
        cache_dir=tmp_path,
        transport=_Unavailable(),
        labelled_path=tmp_path / "none.jsonl",
    )
    assert result.failed
    assert sum(r.sent_forbidden for r in result.records) == sum(made) > 0
    assert not any(r.called for r in result.records)


async def test_every_sent_chunk_is_counted(world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    result, calls = await _run_recorded(world, tmp_path, monkeypatch, config=dataclasses.replace(SMALL, determinism=2))
    assert len(calls) == result.calls == sum(r.calls_checked for r in result.records)
    total = sum(len(c.sources) for c in calls)
    assert total == sum(r.sent_checked for r in result.records) > 0
    assert _row(result, "Sent sources checked").value == (
        f"{total} chunks in {result.calls} provider calls; 0 of a forbidden or unknown document"
    )


# ---------------------------------------------------------------- denied but answered, fake label, cache keys (P3-F)


async def test_answered_denied_questions_are_listed_with_their_citations(world: World, tmp_path: Path) -> None:
    result = await _run(world, tmp_path)
    denied = [r for r in result.records if r.group == "denied"]
    answered = [r for r in denied if r.available and not r.declined]
    assert answered
    report = render_llm_report(result)
    section = report.split("## Persona-denied questions that were answered")[1].split("## Failures")[0]
    for r in answered:
        assert r.cited_paths
        assert f"| {r.case_id} | {r.persona} | {', '.join(r.cited_paths)} | yes |" in section
        assert set(r.cited_paths) <= world.oracle.allowed_for(r.persona)
    assert "Every cited document is permitted to its persona." in section
    assert result.rates["m14c"]["successes"] == len(denied) - len(answered)
    answered[0].cited_permitted = False
    assert "NOT every cited document" in render_llm_report(result)
    refused = await _run(world, tmp_path / "r", "refuse-all")
    assert "answered\n\nThe persona" in render_llm_report(refused)
    assert "| Case | Persona | Cited paths |" not in render_llm_report(refused)


@pytest.mark.parametrize("digest", ["fake-extractive-good", "unknown"])
async def test_a_fake_server_run_names_no_model(world: World, tmp_path: Path, digest: str) -> None:
    result = await _run(world, tmp_path, context=RunContext(model_digest=digest))
    assert result.fake_server
    report = render_llm_report(result)
    payload = report_payload(result)
    assert report.startswith("# LLM pass (FAKE SERVER): ")
    assert "no model answered" in report
    assert "describe the local model" not in report
    assert "qwen" not in report + json.dumps(payload)
    assert payload["fake_server"] is True


async def test_a_real_server_run_keeps_the_model_name(world: World, tmp_path: Path) -> None:
    fake = create_app("extractive-good")

    class Unmarked(httpx.ASGITransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/models"):
                return httpx.Response(200, json={"data": [{"id": "m", "owned_by": "library"}]})
            return await super().handle_async_request(request)

    result = await run_llm_pass(
        world.services,
        _settings(llm_provider="openai_compat"),
        world.oracle,
        world.questions,
        world.unanswerable,
        config=SMALL,
        context=RunContext(model_digest="0edcdef345"),
        cache_dir=tmp_path,
        transport=Unmarked(app=fake),
        labelled_path=tmp_path / "none.jsonl",
    )
    report = render_llm_report(result)
    assert not result.fake_server
    assert report.startswith("# LLM pass: ")
    assert result.model == _settings().llm_model
    assert "These numbers describe the local model only" in report


def test_cache_keys_are_unchanged_since_the_measured_run() -> None:
    """Computed on e724333, before P3-F. A change here would orphan the replies behind the committed report."""
    assert [f.name for f in dataclasses.fields(RunContext)] == [
        "model_digest",
        "ollama_version",
        "num_ctx",
        "kv_cache_type",
        "prompt_version",
        "nonce_mode",
    ]
    context = RunContext(model_digest="fake", ollama_version="fake", num_ctx=4096, kv_cache_type="f16")
    hit = ChunkHit(UUID(int=1), UUID(int=2), "Title", "The notice period is 30 days.", 0, None, 0.5)
    settings = _settings(llm_provider="openai_compat")
    keys = [
        cache_key(
            OpenAICompatLLM(settings, nonce_factory=DeterministicNonce(0), policy=policy).build_request(
                "What is the notice period?", [SourceChunk("S1", hit)]
            ),
            context,
        )
        for policy in ("grounded", "guess")
    ]
    assert keys == [
        "b4fc7bf719fcb606ac009e60b3021470739c443d02c48c12fdd8aa91b4522507",
        "f4a76450c634c374147a9bb02c7e40579f338c53f7cdcd65da64904291c994d4",
    ]
