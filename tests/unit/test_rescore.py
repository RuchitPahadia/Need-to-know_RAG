"""A change of injection scorer re-scores already-ingested documents (the 'unchanged' skip must not hide it)."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from classifier.heuristic import HeuristicInjectionScorer
from classifier.learned import MaxScorer
from core.config import Settings
from core.ingest import scorer_fingerprint
from core.sources.local import LocalFolderSource
from core.store import MemoryStore
from tests.conftest import SAMPLE, memory_services


class FlagEverything:
    """A stand-in for a different scorer (e.g. the learned model): flags every chunk."""

    fingerprint = "learned:test-flag-all"

    def score(self, text: str) -> float:
        return 0.99


@pytest.fixture
def source_dir(tmp_path: Path) -> Path:
    shutil.copytree(SAMPLE, tmp_path / "src")
    return tmp_path / "src"


def _scores(store: MemoryStore) -> list[float]:
    return [r.injection_score or 0.0 for rows in store.chunks.values() for _, r in rows]


def test_fingerprints_are_stable_and_distinct() -> None:
    h = HeuristicInjectionScorer()
    assert scorer_fingerprint(None) == "none"
    assert scorer_fingerprint(h) == scorer_fingerprint(HeuristicInjectionScorer()) == "heuristic-v2"
    combo = MaxScorer(h, FlagEverything())
    assert scorer_fingerprint(combo) == "max(heuristic-v2,learned:test-flag-all)"
    assert scorer_fingerprint(combo) != scorer_fingerprint(MaxScorer(h))


async def test_same_scorer_skips_and_a_new_scorer_rescores(settings: Settings, source_dir: Path) -> None:
    svc = memory_services(settings)
    store = svc.store
    assert isinstance(store, MemoryStore)
    src = LocalFolderSource(source_dir)

    first = await svc.ingest.sync(src)
    assert len(first.upserted) == 8
    assert not first.failed
    fp = scorer_fingerprint(svc.ingest.scorer)
    assert {d.scorer_fingerprint for d in store.docs.values()} == {fp}
    assert min(_scores(store)) < 0.5  # the regex does not flag the handbook

    same = await svc.ingest.sync(src)
    assert same.upserted == []
    assert len(same.unchanged) == 8

    svc.ingest.scorer = MaxScorer(HeuristicInjectionScorer(), FlagEverything())
    changed = await svc.ingest.sync(src)
    assert len(changed.upserted) == 8
    assert changed.unchanged == []
    assert min(_scores(store)) >= 0.5  # every chunk carries the new scorer's score
    assert {d.scorer_fingerprint for d in store.docs.values()} == {"max(heuristic-v2,learned:test-flag-all)"}

    again = await svc.ingest.sync(src)
    assert again.upserted == []
    assert len(again.unchanged) == 8


async def test_rows_from_before_the_fingerprint_are_rescored_once(settings: Settings, source_dir: Path) -> None:
    from dataclasses import replace

    svc = memory_services(settings)
    store = svc.store
    assert isinstance(store, MemoryStore)
    src = LocalFolderSource(source_dir)
    await svc.ingest.sync(src)
    for doc_id, d in list(store.docs.items()):
        store.docs[doc_id] = replace(d, scorer_fingerprint="")  # as migration 0003 leaves existing rows

    report = await svc.ingest.sync(src)
    assert len(report.upserted) == 8
    report = await svc.ingest.sync(src)
    assert report.upserted == []
    assert len(report.unchanged) == 8
