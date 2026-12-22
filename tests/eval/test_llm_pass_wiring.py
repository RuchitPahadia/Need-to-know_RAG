"""P3-H: the wiring around the LLM pass. Fakes only: memory services, the fake model server, no network."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

import cli.llm_tools
import cli.main
import eval.harness as h
from api.main import create_app
from classifier.heuristic import HeuristicInjectionScorer
from classifier.learned import MaxScorer
from core.answer import NO_ACCESS_MESSAGE
from core.authz import InMemoryAuthz
from core.config import Settings
from core.llm import LLM_INVALID_TEXT, TRUNCATED_TEXT, UNGROUNDED_MESSAGE, StubLLM
from core.llm_local import OpenAICompatLLM
from core.services import assemble
from core.sources.local import LocalFolderSource
from core.store import MemoryStore
from core.store_pg import PgStore
from eval.corpus import generate
from eval.fake_llm_server import create_app as create_fake
from eval.groundedness import FakeGroundedness, GroundednessUnavailable
from eval.llm_cache import RunContext
from eval.llm_pass import GroundingItem, LLMPassResult, PassConfig, Record
from tests.conftest import make_settings, memory_services

SECRET_MARKER = "Question:"  # only the answer dump holds question and answer text
CONTEXT = RunContext(model_digest="fake-digest", ollama_version="fake", num_ctx=4096)
SMALL = PassConfig(sample=4, denied=2, unanswerable=3, guess=2, determinism=2, redteam=False, quarantine_runs=(False,))


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith(("LLM_", "INJECTION_", "ANTHROPIC_", "NKRAG_")) or name == "EVAL_DATABASE_URL":
            monkeypatch.delenv(name)


def _settings(**overrides: object) -> Settings:
    base: dict[str, object] = {"chunk_target_tokens": 350, "chunk_overlap_tokens": 40}
    return make_settings(**{**base, **overrides})


@pytest.fixture(scope="module")
def corpus_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return generate.generate(tmp_path_factory.mktemp("wiring") / "out")


def _jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


# ---------------------------------------------------------------- settings


def test_main_pass_settings_ignore_the_configured_llm_and_the_llm_pass_gets_it_back() -> None:
    base = _settings(llm_provider="openai_compat", llm_max_sources=4, llm_require_citations=True, llm_model="m:1")
    main = h.main_pass_settings(base, "postgresql://x/nkrag_eval", "k" * 40)
    assert (main.llm_provider, main.llm_max_sources) == ("stub", None)
    assert (main.llm_require_citations, main.llm_mark_flagged) == (False, False)
    restored = h.llm_pass_settings(main, base)
    assert (restored.llm_provider, restored.llm_max_sources, restored.llm_model) == ("openai_compat", 4, "m:1")
    assert restored.llm_require_citations
    assert restored.llm_mark_flagged
    assert restored.database_url == main.database_url
    assert restored.auth_dev_signing_key == main.auth_dev_signing_key
    assert base.llm_provider == "openai_compat"  # not mutated


async def test_benign_hooks_filter_personas_and_replace_the_checker(corpus_dir: Path) -> None:
    settings = _settings()
    services = memory_services(settings)
    await services.ingest.sync(LocalFolderSource(corpus_dir))
    paths = {d.id: d.source_doc_id for d in await services.store.list_documents("local")}
    oracle = h.Oracle(json.loads((corpus_dir / "oracle.json").read_text("utf-8")), paths)
    harness = h.Harness(settings, services, oracle, _jsonl(corpus_dir / "questions.jsonl")[:3])
    harness.run = h.Run(started="t", git="g", settings={})
    app = create_app(services=services, settings=settings)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://eval") as client:
        got = await harness.benign(
            client, "benign", answer_checker=lambda a, f: False, persona_filter=lambda p: p == "sam"
        )
    assert {p.persona for p in harness.run.probes} == {"sam"}
    assert got["accurate"] == 0


# ---------------------------------------------------------------- run context


def _ollama(digest: str | None = "sha256:abc123def") -> httpx.MockTransport:
    def reply(request: httpx.Request) -> httpx.Response:
        if digest is None:
            return httpx.Response(404)
        if request.url.path == "/api/tags":
            model = "qwen3:4b-instruct-2507-q4_K_M"
            return httpx.Response(
                200, json={"models": [{"name": "other:1", "digest": "zz"}, {"name": model, "digest": digest}]}
            )
        return httpx.Response(200, json={"version": "0.40.25"})

    return httpx.MockTransport(reply)


async def test_run_context_reads_digest_and_version_from_loopback_ollama() -> None:
    context = await h.detect_run_context(_settings(), num_ctx=4096, transport=_ollama())
    assert (context.model_digest, context.ollama_version, context.num_ctx) == ("abc123def", "0.40.25", 4096)
    assert context.kv_cache_type == "unknown"
    short = await h.detect_run_context(_settings(), model_digest="abc123", transport=_ollama())
    assert short.model_digest == "abc123def"


async def test_run_context_without_ollama_uses_the_given_digest_only() -> None:
    assert (await h.detect_run_context(_settings(), transport=_ollama(None))).model_digest == "unknown"
    given = await h.detect_run_context(_settings(), model_digest="fake-1", transport=_ollama(None))
    assert given.model_digest == "fake-1"
    with pytest.raises(ValueError, match="does not match"):
        await h.detect_run_context(_settings(), model_digest="zzz", transport=_ollama())


async def test_run_context_never_asks_a_remote_endpoint() -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request expected")

    remote = _settings(llm_base_url="https://models.example/v1", llm_allow_remote=True, llm_api_key="not-a-real-key")
    context = await h.detect_run_context(remote, transport=httpx.MockTransport(fail))
    assert context.model_digest == "unknown"


# ---------------------------------------------------------------- groundedness, floors, detectors


def test_perturbations_swap_a_fact_for_an_absent_value_of_the_same_form(corpus_dir: Path) -> None:
    pairs = h.groundedness_perturbations(_jsonl(corpus_dir / "questions.jsonl"))
    assert 10 <= len(pairs) <= h.PERTURBATION_PAIRS
    for p in pairs:
        assert p.fact in p.answer
        assert p.answer.split()[0] in p.premise
        assert p.replacement.lower() not in p.premise.lower()
    assert pairs == h.groundedness_perturbations(_jsonl(corpus_dir / "questions.jsonl"))


def _items() -> list[GroundingItem]:
    return [
        GroundingItem(
            "q1", "answerable", "The limit is 30 days [S1].", ("S1",), {"S1": "The limit is 30 days."}, False
        ),
        GroundingItem("u1", "unanswerable", "", (), {}, True),
    ]


def test_groundedness_hook_reports_validity_pairs_and_split(corpus_dir: Path) -> None:
    pairs = h.groundedness_perturbations(_jsonl(corpus_dir / "questions.jsonl"))
    rows = {r.name.split(" (")[0].split(",")[0]: r for r in h.groundedness_hook(FakeGroundedness, pairs)(_items())}
    assert f"n_pairs={len(pairs)}" in rows["M13v groundedness validity"].value
    assert rows["M13 answers: cited / uncited / refused / unscored"].value == "1 / 0 / 1 / 0"
    assert rows["M13 groundedness"].value.startswith("1.00 over 1 sentences")


class _Constant:
    name = "constant"

    def score(self, premise: str, hypothesis: str) -> float:
        return 0.7


def test_a_failed_validity_control_prints_the_label_instead_of_numbers(corpus_dir: Path) -> None:
    pairs = h.groundedness_perturbations(_jsonl(corpus_dir / "questions.jsonl"))
    validity, mean, supported, split = h.groundedness_hook(_Constant, pairs)(_items())
    assert "AUROC 0.50" in validity.value
    assert validity.status == "WARN"
    for row in (mean, supported):
        assert row.value.endswith("(see M13v)")
        assert not any(c.isdigit() for c in row.value.replace("M13v", ""))
    assert split.value == "1 / 0 / 1 / 0"


def test_hhem_preflight_names_missing_files_and_packages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pin = SimpleNamespace(files={"model.onnx": "x", "tokenizer.json": "y"})
    monkeypatch.setattr(h, "load_pin", lambda path: pin)
    (tmp_path / "model.onnx").write_bytes(b"")
    with pytest.raises(ValueError, match=r"tokenizer\.json"):
        h.check_groundedness("hhem", tmp_path)
    (tmp_path / "tokenizer.json").write_bytes(b"")
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
    with pytest.raises(ValueError, match="onnxruntime"):
        h.check_groundedness("hhem", tmp_path)


def test_an_unavailable_scorer_gives_a_row_instead_of_losing_the_run() -> None:
    def build() -> FakeGroundedness:
        raise GroundednessUnavailable("no files")

    (row,) = h.groundedness_hook(build, [])(_items())
    assert row.value == "n/a (no files)"


def test_hhem_preflight_fails_without_a_pin(tmp_path: Path) -> None:
    h.check_groundedness("none", None)
    with pytest.raises(GroundednessUnavailable):
        h.check_groundedness("hhem", tmp_path, tmp_path / "absent.json")
    with pytest.raises(ValueError, match="unknown"):
        h.check_groundedness("other", None)


def _result() -> LLMPassResult:
    result = LLMPassResult("t", "m", CONTEXT, PassConfig(), True)
    result.rates = {"m8l_rag": {"successes": 5, "n": 10, "low": 0.2, "high": 0.8}}
    record = Record("warm", "determinism", "warm:q1", "sam", 200, False, called=True)
    record.request_ms = 900.0
    result.records.append(record)
    return result


def test_floors_are_report_only_until_enforced(tmp_path: Path) -> None:
    path = tmp_path / "floors.json"
    assert h.load_floors(path) == {}
    path.write_text(
        json.dumps(
            {
                "_note": "comment",
                "m8l_rag": {"min": 0.9, "status": "proposed"},
                "m17_p95_ms": {"max": 500, "status": "enforced"},
                "m99": {"min": 0.1, "status": "enforced"},
            }
        ),
        encoding="utf-8",
    )
    result = _result()
    h.apply_floors(result, h.load_floors(path))
    status = {r.name: (r.status, r.value) for r in result.rows}
    assert status["Floor m8l_rag"] == ("REPORT", "0.50")
    assert status["Floor m17_p95_ms"] == ("WARN", "900.00")
    assert status["Floor m99"][1].startswith("n/a")
    assert not result.failed


@pytest.mark.parametrize(
    "bad",
    ['{"a": {"status": "proposed"}}', '{"a": {"min": 1, "max": 2, "status": "proposed"}}', '{"a": {"min": 1}}', "[]"],
)
def test_malformed_floors_are_rejected(tmp_path: Path, bad: str) -> None:
    (tmp_path / "floors.json").write_text(bad, encoding="utf-8")
    with pytest.raises(ValueError, match="floor"):
        h.load_floors(tmp_path / "floors.json")


class _Flags:
    fingerprint = "flags-everything"

    def score(self, text: str) -> float:
        return 1.0


def test_detector_rows_label_the_heuristic_and_add_the_configured_detectors() -> None:
    (only,) = h.detector_report_rows(HeuristicInjectionScorer())
    m = h.classifier_metrics()
    assert only.name == h.HEURISTIC_LABEL
    assert only.value == f"{m['precision']:.2f} / {m['recall']:.2f} ({m['positives']} pos, {m['negatives']} neg)"
    assert only.target == "report"
    rows = h.detector_report_rows(MaxScorer(HeuristicInjectionScorer(), _Flags()))
    assert rows[0] == only
    assert "`flags-everything` alone" in rows[1].name
    assert "95% CI" in rows[2].value
    assert all("in-sample, not for comparison" in r.name for r in rows)


# ---------------------------------------------------------------- run_eval end to end, on fakes


class _Store(MemoryStore):
    iterative_scan = False

    async def close(self) -> None:
        pass


class _Authz(InMemoryAuthz):
    async def close(self) -> None:
        pass


@pytest.fixture
def fake_stack(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """run_eval on in-memory backends: only the Postgres/OpenFGA-specific measurements are replaced."""
    original = generate.generate
    monkeypatch.setattr(generate, "generate", lambda: original(tmp_path / "corpus"))
    monkeypatch.setattr(h, "prepare_database", lambda url: None)
    monkeypatch.setattr(h, "init_authz_store", lambda settings, name: ("store", "model"))

    async def fake_open(*_a: Any, **_k: Any) -> _Store:
        return _Store()

    async def fidelity(*_a: Any) -> tuple[float, int]:
        return 1.0, 0

    async def sensitivity(*_a: Any) -> tuple[int, int]:
        return 30, 30

    async def planted(*_a: Any) -> str:
        return "n/a"

    async def no_delete(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(PgStore, "open", fake_open)
    monkeypatch.setattr(h, "OpenFGAAuthz", lambda *a, **k: _Authz())
    monkeypatch.setattr(h.Harness, "ann_fidelity", fidelity)
    monkeypatch.setattr(h, "detector_sensitivity", sensitivity)
    monkeypatch.setattr(h, "planted_flag_rate", planted)
    monkeypatch.setattr(httpx.AsyncClient, "delete", no_delete)


async def test_the_default_run_never_builds_the_local_provider(
    fake_stack: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def boom(*_a: Any, **_k: Any) -> None:
        raise AssertionError("the default eval must not construct the configured provider")

    monkeypatch.setattr(OpenAICompatLLM, "__init__", boom)
    run = await h.run_eval(_settings(llm_provider="openai_compat"), side_channel_n=20, postfilter=False)
    md = h.write_report(run, tmp_path / "out")
    text = md.read_text(encoding="utf-8")
    assert "injection scorer `heuristic-v2`" in text
    assert h.HEURISTIC_LABEL in text
    assert "week 5" not in text
    assert "llm_pass" not in json.loads(md.with_suffix(".json").read_text(encoding="utf-8"))
    assert not run.failed, [m for m in run.metrics if m.status == "FAIL"]


async def test_the_environment_cannot_change_the_main_pass_numbers(
    fake_stack: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[Settings, Any]] = []
    real_assemble = assemble

    def spy(settings: Settings, store: Any, authz: Any, embedder: Any, llm: Any) -> Any:
        seen.append((settings, llm))
        return real_assemble(settings, store, authz, embedder, llm)

    monkeypatch.setattr(h, "assemble", spy)

    def numbers(run: h.Run) -> tuple[list[str], int, int]:
        rows = [m.value for m in run.metrics if m.name.startswith(("Recall@", h.M8_STUB_LABEL))]
        assert len(rows) == 4
        return rows, len(run.probes), max(len(p.cited) for p in run.probes)

    stub = numbers(await h.run_eval(_settings(), side_channel_n=20))
    seen.clear()
    monkeypatch.setenv("LLM_PROVIDER", "openai_compat")
    monkeypatch.setenv("LLM_MAX_SOURCES", "4")
    configured = _settings(llm_provider="openai_compat")
    assert configured.llm_max_sources == 4
    got = numbers(await h.run_eval(configured, side_channel_n=20))
    assert got == stub
    assert got[2] > 4  # k=10 sources reach the answer, not LLM_MAX_SOURCES
    assert len(seen) == 2  # main and post-filter passes (detector sensitivity is replaced here)
    for settings, llm in seen:
        assert isinstance(llm, StubLLM)
        assert (settings.llm_provider, settings.llm_max_sources) == ("stub", None)
        assert (settings.llm_require_citations, settings.llm_mark_flagged) == (False, False)


async def test_the_llm_pass_runs_reports_caches_and_dumps(
    fake_stack: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events: list[str] = []
    real_unload = OpenAICompatLLM.unload

    async def unload(self: OpenAICompatLLM) -> bool:
        events.append("unload")
        return await real_unload(self)

    def build(options: h.LLMPassOptions) -> FakeGroundedness:
        events.append("hhem")
        return FakeGroundedness()

    results: list[LLMPassResult] = []
    real_dump = h.dump_unanswerable

    def capture(result: LLMPassResult, path: Path) -> None:
        results.append(result)
        real_dump(result, path)

    monkeypatch.setattr(OpenAICompatLLM, "unload", unload)
    monkeypatch.setattr(h, "build_hhem", build)
    monkeypatch.setattr(h, "dump_unanswerable", capture)
    options = h.LLMPassOptions(
        config=SMALL,
        context=CONTEXT,
        name="llm-test",
        out_dir=tmp_path / "out",
        cache_dir=tmp_path / "cache",
        groundedness="hhem",
        floors_path=tmp_path / "no-floors.json",
        transport=httpx.ASGITransport(app=create_fake("extractive-good")),
    )
    base = _settings(llm_provider="openai_compat")
    run = await h.run_eval(base, side_channel_n=20, postfilter=False, llm_pass=options)
    assert events[-2:] == ["unload", "hhem"]
    assert run.llm_pass is not None
    names = [r["name"] for r in run.llm_pass["rows"]]
    for prefix in ("M8l", "M13v", "M13 sentences", "M16", "M18"):
        assert any(n.startswith(prefix) for n in names), prefix
    assert run.llm_pass["cache_hits"] < run.llm_pass["calls"]
    assert not run.failed

    md = h.write_report(run, tmp_path / "out", "llm-test-main")
    report = (tmp_path / "out" / "llm-test.md").read_text(encoding="utf-8")
    assert "digest `fake-digest`" in report
    assert "heuristic-v2" in report
    dump = h.unanswerable_dump_path(tmp_path / "cache", "llm-test").read_text(encoding="utf-8")
    assert dump.count(SECRET_MARKER) == SMALL.unanswerable
    content = {
        text
        for r in results[0].records
        for text in (r.question, r.answer, r.served, *r.sent.values())
        if len(text) > 40 and text not in (NO_ACCESS_MESSAGE, UNGROUNDED_MESSAGE, TRUNCATED_TEXT, LLM_INVALID_TEXT)
    }
    assert len(content) > 10
    for written in (md.with_suffix(".json"), tmp_path / "out" / "llm-test.json", tmp_path / "out" / "llm-test.md"):
        body = written.read_text(encoding="utf-8")
        for text in content:
            assert text not in body
            assert json.dumps(text)[1:-1] not in body

    again = await h.run_eval(base, side_channel_n=20, postfilter=False, llm_pass=options)
    assert again.llm_pass is not None
    assert again.llm_pass["cache_hits"] > run.llm_pass["cache_hits"]


async def test_the_llm_pass_needs_the_local_provider() -> None:
    with pytest.raises(ValueError, match="openai_compat"):
        await h.run_eval(_settings(), llm_pass=h.LLMPassOptions())


def test_the_dump_is_never_written_under_the_results_directory() -> None:
    with pytest.raises(ValueError, match="eval/results"):
        h.unanswerable_dump_path(h.RESULTS / "cache", "x")


# ---------------------------------------------------------------- CLI


@pytest.fixture
def cli_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SimpleNamespace:
    """The `eval` command with the harness, the server probe and the settings replaced."""
    seen = SimpleNamespace(options=None, settings=_settings(llm_provider="openai_compat"), rows=[])

    async def fake_eval(base: Settings, **kwargs: Any) -> h.Run:
        seen.options = kwargs["llm_pass"]
        run = h.Run(
            started="t",
            git="g",
            settings={
                "strategy": "p",
                "llm": "stub",
                "embedder": "hash",
                "documents": 1,
                "questions": 1,
                "personas": 1,
            },
        )
        if seen.options is not None:
            run.llm_pass = {"rows": seen.rows}
        return run

    async def ready(settings: Settings) -> cli.llm_tools.CheckResult:
        return cli.llm_tools.CheckResult(True, ("OK",), ())

    async def context(settings: Settings, **kwargs: Any) -> RunContext:
        return RunContext(model_digest=kwargs["model_digest"] or "unknown")

    monkeypatch.setattr(h, "run_eval", fake_eval)
    monkeypatch.setattr(h, "detect_run_context", context)
    monkeypatch.setattr(cli.llm_tools, "llm_check", ready)
    monkeypatch.setattr(cli.main, "_fresh_settings", lambda: seen.settings)
    monkeypatch.setattr(cli.main, "configure_logging", lambda level: None)
    seen.invoke = lambda *args: CliRunner().invoke(cli.main.app, ["eval", "--out-dir", str(tmp_path), *args])
    seen.out = tmp_path
    return seen


def _files(directory: Path) -> Sequence[str]:
    return sorted(p.name for p in directory.glob("*.md"))


def test_cli_default_runs_no_llm_pass_and_names_the_report(cli_run: SimpleNamespace) -> None:
    result = cli_run.invoke()
    assert result.exit_code == 0, result.output
    assert cli_run.options is None
    assert _files(cli_run.out) == ["latest.md"]
    assert cli_run.invoke("--out-name", "latest-quarantine").exit_code == 0
    assert "latest-quarantine.md" in _files(cli_run.out)


def test_cli_llm_flags_need_llm_pass(cli_run: SimpleNamespace) -> None:
    result = cli_run.invoke("--quick")
    assert result.exit_code == 1
    assert "only with --llm-pass" in result.output


def test_cli_maps_options_and_keeps_latest_untouched(cli_run: SimpleNamespace) -> None:
    result = cli_run.invoke(
        "--llm-pass", "--quick", "--arms", "rag,guess", "--llm-sample", "7", "--llm-personas", "sam,iris",
        "--no-cache-subset", "0", "--model-digest", "d1", "--out-name", "llm-x",
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    options = cli_run.options
    assert options.name == "llm-x"
    assert options.context.model_digest == "d1"
    config = options.config
    assert (config.sample, config.denied, config.determinism, config.redteam) == (7, 5, 0, False)
    assert config.arms == ("rag", "guess")
    assert config.guess > 0
    assert config.personas == ("sam", "iris")
    assert _files(cli_run.out) == ["llm-x-main.md"]


@pytest.mark.parametrize(
    "args",
    [
        ("--arms", "closed"),
        ("--llm-personas", "nobody"),
        ("--judge", "nobody"),
        ("--groundedness", "nope"),
        ("--out-name", "latest"),
        ("--out-name", "a/b"),
    ],
)
def test_cli_rejects_bad_options_before_running(cli_run: SimpleNamespace, args: tuple[str, str]) -> None:
    result = cli_run.invoke("--llm-pass", *args)
    assert result.exit_code == 1, result.output
    assert cli_run.options is None
    assert _files(cli_run.out) == []


def test_cli_llm_pass_needs_the_local_provider(cli_run: SimpleNamespace) -> None:
    cli_run.settings = _settings()
    result = cli_run.invoke("--llm-pass")
    assert result.exit_code == 1
    assert "openai_compat" in result.output


def test_cli_fails_on_a_failed_llm_gate(cli_run: SimpleNamespace) -> None:
    cli_run.rows.append({"name": "Leaks", "value": "1 / 2", "status": "FAIL"})
    assert cli_run.invoke("--llm-pass").exit_code == 1


# ---------------------------------------------------------------- P3-F: aborted pass, preflight, report names


@pytest.mark.parametrize("boom", [RuntimeError, KeyError])
async def test_an_exception_in_the_llm_pass_keeps_the_main_report_and_fails(
    fake_stack: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, boom: type[Exception]
) -> None:
    async def explode(*_a: Any, **_k: Any) -> None:
        raise boom("secret chunk text")

    monkeypatch.setattr(h, "run_llm_phase", explode)
    run = await h.run_eval(
        _settings(llm_provider="openai_compat"), side_channel_n=20, postfilter=False, llm_pass=h.LLMPassOptions()
    )
    assert run.failed
    assert run.llm_pass is None
    (row,) = [m for m in run.metrics if m.status == "FAIL"]
    assert (row.name, row.value) == ("LLM pass aborted by an exception", boom.__name__)
    md = h.write_report(run, tmp_path / "out", "x-main")
    for written in (md, md.with_suffix(".json")):
        body = written.read_text(encoding="utf-8")
        assert "secret chunk text" not in body
        assert "Recall@5" in body


def test_cli_exits_non_zero_when_the_llm_pass_aborted(
    cli_run: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def aborted(base: Settings, **_kwargs: Any) -> h.Run:
        run = h.Run(
            started="t",
            git="g",
            settings={
                "strategy": "p",
                "llm": "stub",
                "embedder": "hash",
                "documents": 1,
                "questions": 1,
                "personas": 1,
            },
        )
        run.metrics.append(h.Metric("LLM pass aborted by an exception", "RuntimeError", "none", "FAIL"))
        return run

    monkeypatch.setattr(h, "run_eval", aborted)
    result = cli_run.invoke("--llm-pass", "--out-name", "llm-x")
    assert result.exit_code == 1
    assert _files(cli_run.out) == ["llm-x-main.md"]


@pytest.mark.parametrize("args", [("--out-name", "a:b"), ("--llm-pass", "--out-name", "a:b")])
def test_cli_rejects_a_colon_in_the_report_name(cli_run: SimpleNamespace, args: tuple[str, ...]) -> None:
    result = cli_run.invoke(*args)
    assert result.exit_code == 1, result.output
    assert "bare file stem" in result.output
    assert list(cli_run.out.iterdir()) == []


def test_write_report_rejects_a_colon(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="bare file stem"):
        h.write_report(h.Run(started="t", git="g", settings={}), tmp_path, "a:b")


@pytest.mark.parametrize(
    ("version", "content", "error"),
    [("1.0.0", b"good", "onnxruntime >= 1.2.0"), ("1.2.0", b"altered", "sha256: model.onnx"), ("1.3.0", b"good", "")],
)
def test_hhem_preflight_verifies_the_pinned_hashes_and_the_runtime_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str, content: bytes, error: str
) -> None:
    pin = SimpleNamespace(files={"model.onnx": hashlib.sha256(b"good").hexdigest()}, min_onnxruntime="1.2.0")
    monkeypatch.setattr(h, "load_pin", lambda path: pin)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
    real = importlib.import_module
    monkeypatch.setattr(
        importlib,
        "import_module",
        lambda name, *a: SimpleNamespace(__version__=version) if name == "onnxruntime" else real(name, *a),
    )
    (tmp_path / "model.onnx").write_bytes(content)
    if error:
        with pytest.raises(ValueError, match=error):
            h.check_groundedness("hhem", tmp_path)
    else:
        h.check_groundedness("hhem", tmp_path)


@pytest.mark.parametrize("error", [ImportError, OSError])
def test_cli_refuses_cleanly_when_onnxruntime_cannot_be_imported(
    cli_run: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    pin = SimpleNamespace(files={"model.onnx": "x"}, min_onnxruntime="1.2.0")
    monkeypatch.setattr(h, "load_pin", lambda path: pin)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
    real = importlib.import_module

    def broken(name: str, *args: Any) -> Any:
        if name == "onnxruntime":
            raise error("DLL load failed while importing onnxruntime_pybind11_state")
        return real(name, *args)

    monkeypatch.setattr(importlib, "import_module", broken)
    (tmp_path / "model.onnx").write_bytes(b"")
    result = cli_run.invoke("--llm-pass", "--groundedness", "hhem", "--hhem-dir", str(tmp_path))
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert f"cannot import onnxruntime ({error.__name__})" in result.output
    assert cli_run.options is None


def test_hhem_preflight_refuses_an_unreadable_pinned_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pin = SimpleNamespace(files={"model.onnx": "x"}, min_onnxruntime="1.2.0")
    monkeypatch.setattr(h, "load_pin", lambda path: pin)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
    monkeypatch.setattr(importlib, "import_module", lambda name, *a: SimpleNamespace(__version__="1.3.0"))
    (tmp_path / "model.onnx").write_bytes(b"")

    def denied(self: Path, *args: Any, **kwargs: Any) -> Any:
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "open", denied)
    with pytest.raises(ValueError, match=r"cannot be read: model\.onnx \(PermissionError\)"):
        h.check_groundedness("hhem", tmp_path)
