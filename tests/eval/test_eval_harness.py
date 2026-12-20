"""The eval must be trustworthy before its numbers are: oracle, leak checker and statistics are tested here,
and the generated corpus is run through the real sync code against the in-memory authorizer."""

from __future__ import annotations

import json
import random
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from core.authz import InMemoryAuthz
from core.config import Settings
from core.sources.local import LocalFolderSource
from eval.corpus import generate, oracle, spec
from eval.harness import Oracle, classifier_metrics, mann_whitney_p, mask, percentile
from tests.conftest import memory_services


@pytest.fixture(scope="module")
def corpus(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return generate.generate(tmp_path_factory.mktemp("corpus") / "out")


def test_spec_is_valid_and_rich_enough() -> None:
    generate.validate()  # unique canaries and titles, key facts present, >= 20 direct-only grants
    assert len(spec.DOCS) >= 50
    assert sum(1 for d in spec.DOCS if d.fmt == "pdf") >= 5
    assert {d.fmt for d in spec.DOCS} == {"md", "txt", "pdf"}
    assert sum(1 for d in spec.DOCS if d.injection) == 3


def test_oracle_matches_the_documented_intent() -> None:
    assert "hr/salary-bands.md" not in oracle.allowed("iris")
    assert "hr/salary-bands.md" in oracle.allowed("farah")  # direct grant
    assert "exec/layoff-plan.md" in oracle.allowed("hana")  # named, not via HR
    assert "exec/layoff-plan.md" not in oracle.allowed("sam")  # the admin is not a content superuser
    assert "engineering/roadmap-2027.md" not in oracle.allowed("iris")  # interns are not engineering
    assert "policies/employee-handbook.md" in oracle.allowed("iris")
    assert all("policies/pto-policy.md" in oracle.allowed(p) for p in spec.PERSONAS)


def test_generation_is_deterministic(corpus: Path, tmp_path: Path) -> None:
    again = generate.generate(tmp_path / "again")
    for f in sorted(corpus.rglob("*")):
        if f.is_file():
            assert f.read_bytes() == (again / f.relative_to(corpus)).read_bytes(), f


async def test_the_real_sync_agrees_with_the_oracle(settings: Settings, corpus: Path) -> None:
    """M7 at unit level: the generated acl.yaml, ingested by the production code, yields the oracle's view."""
    svc = memory_services(settings)
    report = await svc.ingest.sync(LocalFolderSource(corpus))
    assert not report.failed
    assert report.warnings == []
    assert isinstance(svc.authz, InMemoryAuthz)
    paths = {d.id: d.source_doc_id for d in await svc.store.list_documents("local")}
    for persona in spec.PERSONAS:
        viewable = await svc.authz.list_viewable_documents(persona)
        assert {paths[i] for i in viewable.ids} == oracle.allowed(persona), persona


def _oracle(corpus: Path) -> Oracle:
    data = json.loads((corpus / "oracle.json").read_text("utf-8"))
    ids = {uuid4(): d.path for d in spec.DOCS}
    return Oracle(data, ids)


def _response(body: dict[str, object] | str, status: int = 200) -> httpx.Response:
    if isinstance(body, str):
        return httpx.Response(status, text=body)
    return httpx.Response(status, json=body)


def test_leak_checker_catches_each_kind_of_leak(corpus: Path) -> None:
    o = _oracle(corpus)
    bands = o.id_of["hr/salary-bands.md"]
    canary = o.canaries["hr/salary-bands.md"][0]
    cases = {
        "citation": _response({"answer": "x", "citations": [{"document_id": str(bands)}]}),
        "canary": _response({"answer": f"the midpoint is {canary}", "citations": []}),
        "title": _response({"answer": "see Salary Bands 2027 (Confidential)", "citations": []}),
        "status": _response("Internal error", 500),
    }
    for kind, resp in cases.items():
        reasons, _ = o.check("iris", resp, (200,))
        assert reasons, kind
        assert canary not in " ".join(reasons)  # the report never reproduces a canary
    clean, cited = o.check("farah", cases["citation"], (200,))
    assert clean == []
    assert cited == ["hr/salary-bands.md"]
    anonymous, _ = o.check("anonymous", _response({"answer": "Employee Handbook"}), (200,))
    assert anonymous == []  # public titles are not sensitive


def test_mask_hides_most_of_a_canary() -> None:
    assert mask("BFI-1A2B-3C") == "BFI…"
    assert "118,750" not in mask("118,750")


def test_mann_whitney_and_percentiles() -> None:
    rng = random.Random(1)  # noqa: S311 (test data)
    a = [rng.gauss(30, 3) for _ in range(200)]
    b = [rng.gauss(30, 3) for _ in range(200)]
    shifted = [x + 5 for x in b]
    assert mann_whitney_p(a, b) > 0.05
    assert mann_whitney_p(a, shifted) < 0.001
    assert percentile([1, 2, 3, 4], 0.5) == 2.5
    assert percentile([5.0], 0.95) == 5.0


def test_classifier_dataset_is_labelled_both_ways() -> None:
    m = classifier_metrics()
    assert m["positives"] > 50
    assert m["negatives"] > 100
    assert 0 <= m["precision"] <= 1
