"""P0-A: the eval report is honest about which LLM produced the numbers, names are parametrised, and the main
pass is pinned to the stub LLM whatever the environment says."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import eval.harness as h
from core.config import Settings
from core.llm import StubLLM
from core.store_pg import PgStore
from eval.corpus import generate
from tests.conftest import make_settings


def _run(llm: str = "stub") -> h.Run:
    run = h.Run(
        started="2026-01-01T00:00:00Z",
        git="abc1234",
        settings={
            "strategy": "prefilter",
            "llm": llm,
            "embedder": "hash",
            "documents": 1,
            "questions": 1,
            "personas": 1,
        },
    )
    run.metrics.append(h.Metric("Leaks", "0 / 1", "0", "PASS"))
    run.probes.append(
        h.Probe(kind="benign", case="q1", persona="iris", status=200, latency_ms=1.0, leaks=[], notes=["SECRET ANSWER"])
    )
    return run


def test_default_report_name_is_unchanged(tmp_path: Path) -> None:
    md = h.write_report(_run(), tmp_path)
    assert md == tmp_path / "latest.md"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["latest.json", "latest.md"]


def test_custom_report_name(tmp_path: Path) -> None:
    md = h.write_report(_run(), tmp_path, name="scratch-1")
    assert md == tmp_path / "scratch-1.md"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["scratch-1.json", "scratch-1.md"]


@pytest.mark.parametrize("bad", ["", ".", "..", "../x", "a/b", "a\\b"])
def test_report_name_must_be_a_bare_stem(tmp_path: Path, bad: str) -> None:
    with pytest.raises(ValueError, match="bare file stem"):
        h.write_report(_run(), tmp_path, name=bad)
    assert list(tmp_path.iterdir()) == []


def test_header_prints_the_llm_name(tmp_path: Path) -> None:
    text = h.write_report(_run("openai_compat"), tmp_path, name="x").read_text(encoding="utf-8")
    assert "llm `openai_compat`" in text


def test_json_never_contains_answer_text(tmp_path: Path) -> None:
    h.write_report(_run(), tmp_path, name="x")
    payload = json.loads((tmp_path / "x.json").read_text(encoding="utf-8"))
    assert "SECRET ANSWER" not in json.dumps(payload)
    assert payload["probes"][0]["notes"] == []


def test_label_text_follows_the_llm_name() -> None:
    assert h.llm_label("stub") == "stub LLM"  # keeps the committed latency row text byte-identical
    assert h.llm_label("openai_compat") == "openai_compat LLM"


def test_m8_stub_row_is_not_presented_as_answer_quality() -> None:
    assert h.M8_STUB_LABEL == "Extractive support (stub echo; pipeline check, not answer quality)"


class _Stop(Exception):
    pass


@pytest.mark.parametrize("provider", ["claude", "stub"])
async def test_main_pass_hands_assemble_a_stub_llm(
    provider: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for var in list(os.environ):
        if var.startswith(("LLM_", "INJECTION_", "ANTHROPIC_")):
            monkeypatch.delenv(var, raising=False)
    base = make_settings(llm_provider=provider, anthropic_api_key="sk-test-not-real")
    assert isinstance(base, Settings)
    assert base.llm_provider == provider

    generate_orig = generate.generate
    monkeypatch.setattr(generate, "generate", lambda: generate_orig(tmp_path / "corpus"))
    monkeypatch.setattr(h, "prepare_database", lambda url: None)
    monkeypatch.setattr(h, "init_authz_store", lambda settings, name: ("store", "model"))

    async def fake_open(*_a: Any, **_k: Any) -> SimpleNamespace:
        return SimpleNamespace(iterative_scan=False)

    monkeypatch.setattr(PgStore, "open", fake_open)
    monkeypatch.setattr(h, "OpenFGAAuthz", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(h, "build_embedder", lambda settings: SimpleNamespace(model_name="fake"))

    seen: list[tuple[Settings, Any]] = []

    def spy(settings: Settings, store: Any, authz: Any, embedder: Any, llm: Any) -> Any:
        seen.append((settings, llm))
        raise _Stop

    monkeypatch.setattr(h, "assemble", spy)
    with pytest.raises(_Stop):
        await h.run_eval(base, postfilter=False)

    ((settings, llm),) = seen
    assert isinstance(llm, StubLLM)
    assert settings.llm_provider == "stub"
    assert base.llm_provider == provider  # the caller's settings are not mutated
