"""The committed `eval/floors.json`: loads, stays report-only, and names only values the harness reads.

The readable names come from a real LLM pass over the fake model server (memory services, no model, no network), so a
renamed rate key shows up here.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import httpx
import pytest

import eval.harness as h
from core.sources.local import LocalFolderSource
from eval.corpus import generate
from eval.fake_llm_server import create_app
from eval.llm_cache import RunContext
from eval.llm_pass import PassConfig, run_llm_pass
from tests.conftest import make_settings, memory_services

# determinism > 0 gives the warm records that m17_p95_ms is computed from
SMALL = PassConfig(sample=4, denied=2, unanswerable=3, guess=2, determinism=2, redteam=False)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith(("LLM_", "INJECTION_", "ANTHROPIC_", "NKRAG_")):
            monkeypatch.delenv(name)


async def _readable_names(tmp_path: Path) -> set[str]:
    """What `apply_floors` can look up after a pass."""
    out = generate.generate(tmp_path / "corpus")
    overrides: dict[str, Any] = {"chunk_target_tokens": 350, "chunk_overlap_tokens": 40}
    services = memory_services(make_settings(local_source_root=str(out), **overrides))
    assert not (await services.ingest.sync(LocalFolderSource(out))).failed
    paths = {d.id: d.source_doc_id for d in await services.store.list_documents("local")}

    def rows(name: str) -> list[dict[str, Any]]:
        return [json.loads(line) for line in (out / name).read_text("utf-8").splitlines()]

    result = await run_llm_pass(
        services,
        make_settings(llm_provider="openai_compat", **overrides),
        h.Oracle(json.loads((out / "oracle.json").read_text("utf-8")), paths),
        rows("questions.jsonl"),
        rows("unanswerable.jsonl"),
        config=SMALL,
        context=RunContext(model_digest="fake", ollama_version="fake", num_ctx=4096),
        cache_dir=tmp_path / "cache",
        transport=httpx.ASGITransport(app=create_app("extractive-good")),
        labelled_path=tmp_path / "no-labels.jsonl",
    )
    return set(h._observed(result))


async def test_committed_floors_are_proposed_and_known(tmp_path: Path) -> None:
    floors = h.load_floors()
    known = await _readable_names(tmp_path)
    assert floors
    assert set(floors) <= known, f"floors the harness never reads: {sorted(set(floors) - known)}"
    assert {f.status for f in floors.values()} == {"proposed"}
