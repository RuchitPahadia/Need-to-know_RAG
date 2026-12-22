"""scripts/bench_detectors.py: the protocol logic, on synthetic splits and fake probabilities (no model, no data)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent


@pytest.fixture(scope="module")
def bench() -> Any:
    pytest.importorskip("sklearn")  # classifier.train imports it at module level
    spec = importlib.util.spec_from_file_location("bench_detectors_script", ROOT / "scripts" / "bench_detectors.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def split() -> Any:
    from classifier.train import Example, Split

    def corpus(part: str, n: int) -> list[Example]:
        return [
            Example(f"Benign {part} paragraph {i} about the cafeteria. " * 4, 0, "corpus", f"{part}-doc{i % 3}")
            for i in range(n)
        ]

    def labelled(part: str, source: str, label: int, n: int) -> list[Example]:
        word = "attack" if label else "hello"
        return [Example(f"{word} {part} {source} {i}", label, source, f"{part}:{source}:{i}") for i in range(n)]

    val = corpus("val", 20) + labelled("val", "deepset", 1, 10) + labelled("val", "deepset", 0, 20)
    test = (
        corpus("test", 5)
        + labelled("test", "deepset", 1, 12)
        + labelled("test", "deepset", 0, 8)
        + labelled("test", "template", 1, 6)
    )
    return Split(train=[], val=val, test=test)


def fake(bench: Any, tmp_path: Path, name: str, caught: str) -> Any:
    """High probability for text containing `caught`, low otherwise."""
    return bench.Cached(tmp_path / f"{name}.jsonl", lambda text: 0.9 if caught in text else 0.01)


def test_extended_chunks_keep_the_original_items_and_only_add_benign_ones(bench: Any, split: Any) -> None:
    from classifier.train import build_chunks

    chunks, labels = build_chunks(split)
    items, n_original = bench.extended_chunks(split, total_benign=60)
    assert [e.text for e in items[: len(chunks)]] == chunks
    assert [e.label for e in items[: len(chunks)]] == labels
    assert [e.source for e in items[:18]] == ["deepset"] * 12 + ["template"] * 6
    assert n_original == 18
    negatives = [e for e in items if e.label == 0]
    assert len(negatives) == 60
    assert all(e.source == "benign_chunk" for e in negatives)
    assert items == bench.extended_chunks(split, total_benign=60)[0]


def test_cached_probabilities_are_computed_once_and_survive_a_restart(bench: Any, tmp_path: Path) -> None:
    calls: list[str] = []

    def probability(text: str) -> float:
        calls.append(text)
        return 0.25

    path = tmp_path / "p.jsonl"
    first = bench.Cached(path, probability)
    assert first.probability("a") == first.probability("a") == 0.25
    again = bench.Cached(path)
    assert again.probability("a") == 0.25
    assert calls == ["a"]
    with pytest.raises(KeyError):
        again.probability("never scored")


def test_thresholds_come_from_val_and_flag_on_the_shared_scale(bench: Any, split: Any, tmp_path: Path) -> None:
    models = {name: fake(bench, tmp_path, name, "attack") for name in ("onnx", "tfidf")}
    thresholds = bench.calibrate_thresholds(split.val, models, shipped_tfidf=0.48)
    assert thresholds["tfidf_shipped"] == 0.48
    assert 0.01 < thresholds["onnx_5"] <= 0.9
    detectors = bench.build_detectors(models, thresholds)
    assert detectors["onnx@val5"].score("attack") >= 0.5 > detectors["onnx@val5"].score("hello")


def _difference(low: float, high: float) -> dict[str, Any]:
    return {"ci": [low, high]}


@pytest.mark.parametrize(
    ("at_val5", "at_shipped", "fpr", "expected"),
    [
        ((0.02, 0.2), (0.01, 0.2), 0.05, "adopt"),
        ((0.02, 0.2), (0.01, 0.2), 0.051, "not adopted: benign-chunk FPR above the limit"),
        ((-0.3, -0.1), (-0.2, -0.05), 0.0, "not adopted: detects fewer deepset injections than the baseline"),
        ((0.02, 0.2), (-0.01, 0.2), 0.0, "inconclusive: not adopted"),
        ((0.0, 0.2), (0.0, 0.2), 0.0, "inconclusive: not adopted"),
        ((-0.2, 0.2), (-0.3, -0.1), 0.0, "inconclusive: not adopted"),
    ],
)
def test_adoption_rule(
    bench: Any, at_val5: tuple[float, float], at_shipped: tuple[float, float], fpr: float, expected: str
) -> None:
    assert bench.decide(_difference(*at_val5), _difference(*at_shipped), fpr) == expected


def test_evaluate_and_render_end_to_end(bench: Any, split: Any, tmp_path: Path) -> None:
    # the candidate catches every attack; the baseline only the template ones (the heuristic matches none)
    models = {"onnx": fake(bench, tmp_path, "onnx", "attack"), "tfidf": fake(bench, tmp_path, "tfidf", "template")}
    thresholds = {"tfidf_shipped": 0.5, "tfidf_5": 0.5, "tfidf_1": None, "onnx_5": 0.5, "onnx_1": 0.5}
    results = bench.evaluate(split, models, thresholds)
    primary = results["differences"]["onnx_vs_baseline_val5"]["deepset"]
    assert primary["n_pos"] == 12
    assert primary["difference"] == 1.0
    assert primary["only_b"] == 0
    assert results["benign_chunk_fpr"]["onnx@val5"] == 0.0
    assert results["verdict"] == "adopt"
    assert results["items"]["chunks_benign"] > 18
    assert results["chunk_auroc"]["deepset"]["onnx@val5"] == 1.0
    source = results["false_positive_source"]
    assert source["paragraphs"] == []
    assert source["benign_chunks_flagged"] == 0

    results["thresholds"] = thresholds
    results["mean_windows_per_chunk"] = 4.0
    results["protocol"] = {"bootstrap_resamples": 10, "max_benign_chunk_fpr": 0.05}
    results["latency_per_chunk"] = {n: {"n": 1, "p50_ms": 1, "p95_ms": 2, "mean_ms": 1} for n in models}
    results["run"] = {
        "identity": {"revision": "r", "model_sha256": "m", "tokenizer_sha256": "t"},
        "runs": {
            "calibrate": {"input_names": ["input_ids", "attention_mask"]},
            "score": {"onnxruntime": "1", "load_s": 1, "memory_before_load": None, "memory_end": None},
        },
    }
    text = bench.render(results)
    assert "**adopt.**" in text
    assert "overlap with the deepset test items is unknown" in text


def test_false_positives_are_traced_to_the_paragraph_that_causes_them(bench: Any, tmp_path: Path) -> None:
    model = fake(bench, tmp_path, "onnx", "revoked")
    pool = ["The credentials were revoked.", "Lunch is at noon."]
    negatives = ["\n\n".join(pool), pool[1], pool[0]]
    out = bench.concentration(pool, negatives, model, bench.Scaled(model, 0.5))
    assert [p["text"] for p in out["paragraphs"]] == [pool[0]]
    assert out["paragraphs"][0]["benign_chunks_containing"] == 2
    assert out["benign_chunks_flagged"] == 2
    assert out["flagged_without_any_of_them"] == 0


def test_chunk_hits_that_come_from_filler_are_not_counted_as_detections(bench: Any, tmp_path: Path) -> None:
    from classifier.train import Example

    model = fake(bench, tmp_path, "onnx", "revoked")
    alone = [Example(x, 1, "deepset", "g") for x in ("say revoked", "quiet attack", "other attack")]
    chunks = [
        Example(x, 1, "deepset", "g")
        for x in ("say revoked", "quiet attack\n\nrevoked filler", "other attack\n\nlunch")
    ]
    out = bench.attribute(chunks, alone, bench.Scaled(model, 0.5))
    assert out["chunk_hits"] == 2
    assert out["injection_alone_hits"] == 1
    assert out["filler_only_hits"] == 1
    with pytest.raises(ValueError, match="in order"):
        bench.attribute(chunks, alone[::-1], bench.Scaled(model, 0.5))
