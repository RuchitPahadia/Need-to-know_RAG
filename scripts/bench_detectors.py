"""Benchmark the optional ONNX injection detector against the in-repo TF-IDF model (plan D14, lane P4-N).

    uv run python scripts/bench_detectors.py calibrate --model-dir <dir> --revision <sha> --cache-dir <dir>
                                                       --expect-sha256 <sha256>
    uv run python scripts/bench_detectors.py score     --model-dir <dir> --revision <sha> --cache-dir <dir>
                                                       --expect-sha256 <sha256>
    uv run python scripts/bench_detectors.py report    --cache-dir <dir>

(Each command is one line; `--expect-sha256` is the publisher's sha256 of model.onnx, in either case.)

`calibrate` reads the validation split only and freezes every threshold. `score` runs each model once over the test
items and the test chunks; raw probabilities are appended to the cache, so nothing is inferred twice. `report` loads
no model and writes `classifier/RESULTS-onnx.md` and `classifier/results-onnx.json`. Needs the splits of
`classifier.train.build_split()` (scikit-learn, and the deepset download unless it is cached). Nothing here downloads
a model.

Protocol, fixed before any test item was scored:

- every threshold is the lowest one with validation FPR <= the target, through the windowed maximum ingestion uses;
- the adoption comparison is paired, on chunk-level **deepset** injections only (template chunks are shown apart and
  never pooled: the TF-IDF model was trained on the same action strings);
- primary comparison: the ONNX model alone against heuristic + TF-IDF, once with TF-IDF recalibrated to the same
  validation FPR and once at its shipped threshold;
- "acceptable" benign-chunk FPR is <= MAX_BENIGN_CHUNK_FPR on the extended benign set (a choice made by the author
  of this script: D14 gives no number);
- adopt only if both paired-bootstrap CIs lie above zero and the FPR is acceptable.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from classifier.calibrate_onnx import choose_threshold  # noqa: E402
from classifier.heuristic import HeuristicInjectionScorer  # noqa: E402
from classifier.learned import FLAG, MaxScorer, Scorer, rescale, windows  # noqa: E402
from eval.detectors import auroc, detector_rows, tpr_difference  # noqa: E402

if TYPE_CHECKING:  # sklearn and joblib at module level: imported lazily at run time
    from classifier.train import Example, Split

TARGET_FPR = 0.05
INFO_FPR = 0.01
MAX_BENIGN_CHUNK_FPR = 0.05
BENIGN_CHUNKS = 500  # benign-only chunks in total, the original chunk_eval ones included
EXTRA_SEED = 101
N_BOOT = 10_000
MAX_LEN = 512
WINDOW = 300
NAME = "protectai-deberta-v3-pi-v2"
ADOPT_SOURCE = "deepset"


# ------------------------------------------------------------------ items


def extended_chunks(s: Split, total_benign: int = BENIGN_CHUNKS) -> tuple[list[Example], int]:
    """`chunk_eval`'s items, unchanged and in order, plus extra benign-only chunks from the same paragraph pool.

    Returns the examples (positives keep their source; negatives are `benign_chunk`) and how many of the negatives
    are the original ones (they come first among the negatives).
    """
    from classifier.train import CHUNK_CHARS, Example, build_chunks

    chunks, labels = build_chunks(s)
    sources = [e.source for e in s.test if e.label == 1 and e.source in ("deepset", "template")]
    if len(sources) != sum(labels):
        raise ValueError("build_chunks no longer matches the positive selection used here")
    out = [Example(c, 1, src, f"chunk:{i}") for i, (c, src) in enumerate(zip(chunks, sources, strict=False))]
    original = [c for c, y in zip(chunks, labels, strict=True) if y == 0]
    out += [Example(c, 0, "benign_chunk", "benign") for c in original]

    pool = benign_pool(s)
    rng = random.Random(EXTRA_SEED)
    seen = set(original)
    extra, attempts = 0, 0
    while len(original) + extra < total_benign and attempts < 20 * total_benign:
        attempts += 1
        paras: list[str] = []
        while sum(len(p) + 2 for p in paras) < CHUNK_CHARS:
            paras.append(rng.choice(pool))
        chunk = "\n\n".join(paras)
        if chunk not in seen:
            seen.add(chunk)
            out.append(Example(chunk, 0, "benign_chunk", "benign"))
            extra += 1
    return out, len(original)


def benign_pool(s: Split) -> list[str]:
    """The paragraphs `build_chunks` fills with: benign corpus paragraphs of val and test documents."""
    return [e.text for e in s.val + s.test if e.source == "corpus" and e.label == 0]


# ------------------------------------------------------------------ cached probabilities


def _key(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class Cached:
    """Raw probability per text, appended to a JSON-lines file as soon as it is computed."""

    def __init__(self, path: Path, probability: Callable[[str], float] | None = None) -> None:
        self.path = path
        self._probability = probability
        self.values: dict[str, float] = {}
        self.ms: dict[str, float] = {}
        if path.is_file():
            for line in path.read_text(encoding="utf-8").split("\n"):
                if line.strip():
                    row = json.loads(line)
                    self.values[row["k"]] = row["p"]
                    self.ms[row["k"]] = row["ms"]

    def probability(self, text: str) -> float:
        key = _key(text)
        if key not in self.values:
            if self._probability is None:
                raise KeyError("no cached probability for an item: run the calibrate and score stages first")
            started = time.perf_counter()
            p = float(self._probability(text))
            ms = (time.perf_counter() - started) * 1000
            if not math.isfinite(p):
                raise ValueError("a model returned a non-finite probability")
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({"k": key, "p": p, "ms": round(ms, 3)}) + "\n")
            self.values[key], self.ms[key] = p, ms
        return self.values[key]


class Scaled:
    """A cached model at one threshold, on the shared scale (>= 0.5 means flag)."""

    def __init__(self, cached: Cached, threshold: float) -> None:
        self.cached = cached
        self.threshold = threshold

    def score(self, text: str) -> float:
        return rescale(self.cached.probability(text), self.threshold)


# ------------------------------------------------------------------ calibration and detectors


def calibrate_thresholds(
    val: Sequence[Example], models: dict[str, Cached], shipped_tfidf: float
) -> dict[str, float | None]:
    """Thresholds from the validation split only. None at 1% means no threshold reaches it."""
    labels = [e.label for e in val]
    out: dict[str, float | None] = {"tfidf_shipped": shipped_tfidf}
    for name, cached in models.items():
        probs = [cached.probability(e.text) for e in val]
        out[f"{name}_5"] = choose_threshold(labels, probs, TARGET_FPR).threshold
        try:
            out[f"{name}_1"] = choose_threshold(labels, probs, INFO_FPR).threshold
        except ValueError:
            out[f"{name}_1"] = None
    return out


def build_detectors(models: dict[str, Cached], thresholds: dict[str, float | None]) -> dict[str, Scorer]:
    def at(model: str, key: str) -> Scaled:
        value = thresholds[key]
        if value is None:
            raise ValueError(f"no threshold {key}")
        return Scaled(models[model], value)

    heuristic = HeuristicInjectionScorer()
    onnx = at("onnx", "onnx_5")
    tfidf5, shipped = at("tfidf", "tfidf_5"), at("tfidf", "tfidf_shipped")
    out: dict[str, Scorer] = {
        "heuristic": heuristic,
        "tfidf@shipped": shipped,
        "tfidf@val5": tfidf5,
        "onnx@val5": onnx,
        "heuristic+tfidf@shipped": MaxScorer(heuristic, shipped),
        "heuristic+tfidf@val5": MaxScorer(heuristic, tfidf5),
        "heuristic+onnx@val5": MaxScorer(heuristic, onnx),
        "heuristic+tfidf@shipped+onnx@val5": MaxScorer(heuristic, shipped, onnx),
        "tfidf@raw0.5": Scaled(models["tfidf"], 0.5),
        "onnx@raw0.5": Scaled(models["onnx"], 0.5),
    }
    for model in ("tfidf", "onnx"):
        if thresholds[f"{model}_1"] is not None:
            out[f"{model}@val1"] = at(model, f"{model}_1")
    return out


def compare(examples: Sequence[Example], a: Scorer, b: Scorer) -> dict[str, Any]:
    """Paired TPR(a) - TPR(b) on the positives, with the discordant counts."""
    positives = [e for e in examples if e.label == 1]
    d = tpr_difference(positives, a, FLAG, b, FLAG, n_boot=N_BOOT, seed=0)
    flags = [(a.score(e.text) >= FLAG, b.score(e.text) >= FLAG) for e in positives]
    return {
        "n_pos": d.n_pos,
        "difference": d.difference,
        "ci": list(d.ci),
        "only_a": sum(x and not y for x, y in flags),
        "only_b": sum(y and not x for x, y in flags),
    }


def decide(at_val5: dict[str, Any], at_shipped: dict[str, Any], benign_fpr: float) -> str:
    """D14 as fixed in the module docstring."""
    if benign_fpr > MAX_BENIGN_CHUNK_FPR:
        return "not adopted: benign-chunk FPR above the limit"
    if at_val5["ci"][0] > 0 and at_shipped["ci"][0] > 0:
        return "adopt"
    if at_val5["ci"][1] < 0 and at_shipped["ci"][1] < 0:
        return "not adopted: detects fewer deepset injections than the baseline"
    return "inconclusive: not adopted"


def concentration(pool: Sequence[str], negatives: Sequence[str], model: Cached, detector: Scorer) -> dict[str, Any]:
    """Which pool paragraphs the candidate flags, and how much of the benign-chunk FPR they explain.

    A diagnostic added after the test results were seen. It changes no threshold, no preprocessing and no verdict.
    """
    paragraphs = [p for p in pool if detector.score(p) >= FLAG]
    flagged = [c for c in negatives if detector.score(c) >= FLAG]
    return {
        "paragraphs": [
            {
                "text": p,
                "probability": model.probability(p),
                "benign_chunks_containing": sum(p in c for c in negatives),
            }
            for p in paragraphs
        ],
        "benign_chunks_flagged": len(flagged),
        "flagged_without_any_of_them": sum(not any(p in c for p in paragraphs) for c in flagged),
    }


def attribute(chunks: Sequence[Example], alone: Sequence[Example], detector: Scorer) -> dict[str, int]:
    """Split a detector's chunk hits by whether it also flags the buried injection text on its own.

    `chunks[i]` must be the chunk built around `alone[i]`. A hit on a chunk whose injection is not flagged alone came
    from the benign filler, so it is not a detection of the injection.
    """
    if len(chunks) != len(alone) or any(a.text not in c.text for c, a in zip(chunks, alone, strict=True)):
        raise ValueError("each chunk must contain its injection text, in order")
    hits = [
        (detector.score(c.text) >= FLAG, detector.score(a.text) >= FLAG) for c, a in zip(chunks, alone, strict=True)
    ]
    return {
        "chunk_hits": sum(chunk for chunk, _ in hits),
        "injection_alone_hits": sum(own for _, own in hits),
        "filler_only_hits": sum(chunk and not own for chunk, own in hits),
        "missed_in_chunk_but_flagged_alone": sum(own and not chunk for chunk, own in hits),
    }


def evaluate(s: Split, models: dict[str, Cached], thresholds: dict[str, float | None]) -> dict[str, Any]:
    from classifier.train import Example

    detectors = build_detectors(models, thresholds)
    flag = dict.fromkeys(detectors, FLAG)
    chunks, n_original = extended_chunks(s)
    negatives = [e for e in chunks if e.label == 0]
    original = [Example(e.text, 0, "benign_chunk_original", e.group) for e in negatives[:n_original]]
    chunk_rows = detector_rows(chunks, detectors, flag) + detector_rows(original, detectors, flag)
    adopt_items = [e for e in chunks if e.source == ADOPT_SOURCE]
    template_items = [e for e in chunks if e.source == "template"]

    comparisons = {
        "onnx_vs_baseline_val5": ("onnx@val5", "heuristic+tfidf@val5"),
        "onnx_vs_baseline_shipped": ("onnx@val5", "heuristic+tfidf@shipped"),
        "full_stack_vs_baseline_shipped": ("heuristic+tfidf@shipped+onnx@val5", "heuristic+tfidf@shipped"),
    }
    differences: dict[str, Any] = {}
    for label, (a, b) in comparisons.items():
        differences[label] = {"a": a, "b": b, ADOPT_SOURCE: compare(adopt_items, detectors[a], detectors[b])}
        if template_items:
            differences[label]["template"] = compare(template_items, detectors[a], detectors[b])

    def benign_fpr(name: str) -> float:
        return sum(detectors[name].score(e.text) >= FLAG for e in negatives) / len(negatives)

    chunk_auroc: dict[str, dict[str, float | None]] = {}
    for source, items_ in ((ADOPT_SOURCE, adopt_items), ("template", template_items)):
        if not items_:
            continue
        subset = items_ + negatives
        labels = [e.label for e in subset]
        chunk_auroc[source] = {name: auroc(labels, [d.score(e.text) for e in subset]) for name, d in detectors.items()}

    val_fpr = {
        name: sum(d.score(e.text) >= FLAG for e in s.val if e.label == 0) / sum(e.label == 0 for e in s.val)
        for name, d in detectors.items()
    }
    pool = list(dict.fromkeys(benign_pool(s)))
    stack = "heuristic+tfidf@shipped+onnx@val5"
    fp_source = concentration(pool, [e.text for e in negatives], models["onnx"], detectors["onnx@val5"])
    windows_flagged = [
        e.text for e in s.test if e.source == "corpus_window" and detectors["onnx@val5"].score(e.text) >= FLAG
    ]
    fp_source["corpus_window"] = {
        "n": sum(e.source == "corpus_window" for e in s.test),
        "flagged": len(windows_flagged),
        "flagged_containing_those_paragraphs": sum(
            any(p["text"] in w for p in fp_source["paragraphs"]) for w in windows_flagged
        ),
    }
    alone = [e for e in s.test if e.label == 1 and e.source == ADOPT_SOURCE]
    attribution: dict[str, Any] = {
        "hits": {
            name: attribute(adopt_items, alone, detectors[name])
            for name in ("onnx@val5", "heuristic+tfidf@shipped", "heuristic+tfidf@val5", stack)
        },
        "injection_alone_differences": {
            label: {"a": a, "b": b, **compare(alone, detectors[a], detectors[b])}
            for label, (a, b) in comparisons.items()
        },
    }
    return {
        "false_positive_source": fp_source,
        "attribution": attribution,
        "verdict": decide(
            differences["onnx_vs_baseline_val5"][ADOPT_SOURCE],
            differences["onnx_vs_baseline_shipped"][ADOPT_SOURCE],
            benign_fpr("onnx@val5"),
        ),
        "benign_chunk_fpr": {name: benign_fpr(name) for name in ("onnx@val5", stack, "heuristic+tfidf@shipped")},
        "differences": differences,
        "val_fpr": val_fpr,
        "chunk_auroc": chunk_auroc,
        "chunk_rows": [asdict(r) for r in chunk_rows],
        "short_rows": [asdict(r) for r in detector_rows(s.test, detectors, flag)],
        "items": {
            "val": len(s.val),
            "val_neg": sum(e.label == 0 for e in s.val),
            "test_short": len(s.test),
            "chunks_pos": sum(e.label for e in chunks),
            "chunks_benign": len(negatives),
            "chunks_benign_original": n_original,
            "pool_paragraphs": len(pool),
            "pool_documents": len({e.group for e in s.val + s.test if e.source == "corpus" and e.label == 0}),
        },
        "pool_paragraphs_flagged": {
            name: sum(detectors[name].score(p) >= FLAG for p in pool)
            for name in ("heuristic+tfidf@shipped", "onnx@val5", stack)
        },
    }


def latency(cached: Cached, texts: Sequence[str]) -> dict[str, float]:
    import numpy as np

    ms = [cached.ms[_key(t)] for t in texts]
    return {
        "n": len(ms),
        "p50_ms": round(float(np.percentile(ms, 50)), 1),
        "p95_ms": round(float(np.percentile(ms, 95)), 1),
        "mean_ms": round(float(np.mean(ms)), 1),
    }


# ------------------------------------------------------------------ memory (Windows only; None elsewhere)


def memory() -> dict[str, float] | None:
    """System free RAM and this process's working set and commit, in GB."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    class Status(ctypes.Structure):
        _fields_ = [("length", wintypes.DWORD), ("load", wintypes.DWORD)] + [
            (n, ctypes.c_ulonglong) for n in ("total", "avail", "page_total", "page_avail", "virt", "virt_avail", "ext")
        ]

    class Counters(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
            (n, ctypes.c_size_t) for n in ("peak_ws", "ws", "qpp", "qp", "qpnp", "qnp", "commit", "peak_commit")
        ]

    status = Status()
    status.length = ctypes.sizeof(Status)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
    counters = Counters()
    counters.cb = ctypes.sizeof(Counters)
    get_process = ctypes.windll.kernel32.GetCurrentProcess
    get_process.restype = wintypes.HANDLE
    get_info = ctypes.windll.psapi.GetProcessMemoryInfo
    get_info.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
    if not get_info(get_process(), ctypes.byref(counters), counters.cb):
        return None
    gb = 1024**3
    return {
        "system_free": round(status.avail / gb, 2),
        "system_total": round(status.total / gb, 2),
        "working_set": round(counters.ws / gb, 2),
        "peak_working_set": round(counters.peak_ws / gb, 2),
        "commit": round(counters.commit / gb, 2),
        "peak_commit": round(counters.peak_commit / gb, 2),
    }


# ------------------------------------------------------------------ stages


def _read_json(path: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    return data


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8", newline="\n")


def _cache_paths(cache_dir: Path) -> dict[str, Path]:
    return {name: cache_dir / f"{name}.jsonl" for name in ("onnx", "tfidf")}


def _load_models(args: argparse.Namespace, meta: dict[str, Any]) -> dict[str, Cached]:
    """The two real models. Refuses a cache that was filled by different model files."""
    from classifier.learned import LearnedInjectionScorer
    from classifier.onnx_scorer import OnnxConfig, OnnxSeqClsScorer

    before = memory()
    learned = LearnedInjectionScorer(args.tfidf_model)
    started = time.perf_counter()
    config = OnnxConfig(NAME, 0.5, max_len=MAX_LEN, window=WINDOW, model_sha256=args.expect_sha256)
    onnx = OnnxSeqClsScorer(args.model_dir, config=config)
    load_s = time.perf_counter() - started
    identity = {
        "revision": args.revision,
        "model_sha256": onnx.model_sha256,
        "tokenizer_sha256": onnx.tokenizer_sha256,
        "tfidf_fingerprint": learned.fingerprint,
    }
    if meta.get("identity", identity) != identity:
        raise SystemExit("the cache was filled with different model files: use a new --cache-dir")
    import onnxruntime

    meta["identity"] = identity
    meta["tfidf_shipped_threshold"] = learned.threshold
    meta.setdefault("runs", {})[args.stage] = {
        "input_names": onnx._inputs,
        "onnxruntime": onnxruntime.__version__,
        "load_s": round(load_s, 1),
        "memory_before_load": before,
        "memory_after_load": memory(),
    }
    paths = _cache_paths(args.cache_dir)

    def tfidf_probability(text: str) -> float:
        return max(learned._proba(windows(text)))

    return {"onnx": Cached(paths["onnx"], onnx.probability), "tfidf": Cached(paths["tfidf"], tfidf_probability)}


def stage_calibrate(args: argparse.Namespace) -> None:
    from classifier.train import assert_no_leakage, build_split

    s = build_split()
    assert_no_leakage(s)
    meta_path, thr_path = args.cache_dir / "meta.json", args.cache_dir / "thresholds.json"
    if thr_path.is_file():
        raise SystemExit("thresholds are already frozen in this cache directory")
    meta = _read_json(meta_path)
    models = _load_models(args, meta)
    thresholds = calibrate_thresholds(s.val, models, meta["tfidf_shipped_threshold"])
    meta["runs"][args.stage]["memory_end"] = memory()
    _write_json(meta_path, meta)
    _write_json(thr_path, dict(thresholds))
    print(json.dumps(thresholds, indent=1))


def _check_reproduces_results_json(s: Split, tfidf: Cached, shipped: float) -> None:
    """The shipped TF-IDF model on the original chunks must give the committed counts, or the setup is wrong."""
    from classifier.train import build_chunks

    chunks, labels = build_chunks(s)
    flags = [rescale(tfidf.probability(c), shipped) >= FLAG for c in chunks]
    tp = sum(f for f, y in zip(flags, labels, strict=True) if y == 1)
    fp = sum(f for f, y in zip(flags, labels, strict=True) if y == 0)
    want = _read_json(ROOT / "classifier" / "results.json")["chunk_level"]["windowed"]
    if (tp, fp) != (want["tp"], want["fp"]):
        raise SystemExit(f"TF-IDF gives tp={tp} fp={fp}, results.json has tp={want['tp']} fp={want['fp']}: stop")
    print(f"TF-IDF reproduces results.json on the original chunks: tp={tp} fp={fp}", flush=True)


def stage_score(args: argparse.Namespace) -> None:
    from classifier.train import assert_no_leakage, build_split

    s = build_split()
    assert_no_leakage(s)
    meta_path = args.cache_dir / "meta.json"
    thresholds = _read_json(args.cache_dir / "thresholds.json")
    if not thresholds:
        raise SystemExit("run the calibrate stage first")
    meta = _read_json(meta_path)
    models = _load_models(args, meta)
    _check_reproduces_results_json(s, models["tfidf"], thresholds["tfidf_shipped"])
    chunks, _ = extended_chunks(s)
    items = chunks + s.test + [e for e in s.val if e.label == 0]
    items_text = list(dict.fromkeys([e.text for e in items] + benign_pool(s)))
    started = time.perf_counter()
    for i, text in enumerate(items_text, start=1):
        models["tfidf"].probability(text)
        models["onnx"].probability(text)
        if i % 50 == 0 or i == len(items_text):
            print(f"{i}/{len(items_text)} items, {time.perf_counter() - started:.0f} s, {memory()}", flush=True)
    meta["runs"][args.stage]["memory_end"] = memory()
    meta["runs"][args.stage]["score_s"] = round(time.perf_counter() - started, 1)
    _write_json(meta_path, meta)


def stage_report(args: argparse.Namespace) -> None:
    from classifier.train import build_split

    s = build_split()
    meta = _read_json(args.cache_dir / "meta.json")
    thresholds = _read_json(args.cache_dir / "thresholds.json")
    models = {name: Cached(path) for name, path in _cache_paths(args.cache_dir).items()}
    results = evaluate(s, models, thresholds)
    chunk_texts = [e.text for e in extended_chunks(s)[0]]
    results["latency_per_chunk"] = {name: latency(cached, chunk_texts) for name, cached in models.items()}
    results["mean_windows_per_chunk"] = round(sum(len(windows(t)) for t in chunk_texts) / len(chunk_texts), 1)
    results["thresholds"] = thresholds
    results["run"] = meta
    results["protocol"] = {
        "target_fpr": TARGET_FPR,
        "max_benign_chunk_fpr": MAX_BENIGN_CHUNK_FPR,
        "bootstrap_resamples": N_BOOT,
        "max_len": MAX_LEN,
        "window": WINDOW,
    }
    _write_json(args.out_dir / "results-onnx.json", results)
    (args.out_dir / "RESULTS-onnx.md").write_text(render(results), encoding="utf-8", newline="\n")
    print(f"verdict: {results['verdict']}")


# ------------------------------------------------------------------ report text


def _rate(value: float | None, ci: Sequence[float] | None, hits: int, n: int) -> str:
    if value is None or ci is None:
        return "n/a"
    return f"{hits}/{n} = {value:.3f} [{ci[0]:.3f}, {ci[1]:.3f}]"


def _row_table(rows: Sequence[dict[str, Any]], sources: Sequence[str]) -> list[str]:
    lines = [
        "| Detector | Source | TPR (Wilson 95%) | FPR (Wilson 95%) | AUROC |",
        "|---|---|---|---|---|",
    ]
    for source in sources:
        for r in rows:
            if r["source"] != source:
                continue
            area = "n/a" if r["auroc"] is None else f"{r['auroc']:.3f}"
            lines.append(
                f"| {r['detector']} | {source} | {_rate(r['tpr'], r['tpr_ci'], r['tp'], r['n_pos'])} "
                f"| {_rate(r['fpr'], r['fpr_ci'], r['fp'], r['n_neg'])} | {area} |"
            )
    return lines


def _attribution_section(r: dict[str, Any]) -> list[str]:
    hits = r["attribution"]["hits"]
    n = r["differences"]["onnx_vs_baseline_val5"][ADOPT_SOURCE]["n_pos"]
    lines = [
        "### Chunk recall includes filler false positives",
        "",
        "Added after the test results were seen; no threshold, preprocessing, rule or verdict was changed. The "
        "positive chunks are filled from the same benign paragraphs as the benign ones, so a detector that flags a "
        'filler paragraph gets a "hit" without detecting the injection. The same '
        f"{n} `{ADOPT_SOURCE}` injections, chunk hits against the injection text scored on its own:",
        "",
        "| Detector | Chunk hits | Injection flagged on its own | Chunk hit from filler only "
        "| Flagged alone, missed in chunk |",
        "|---|---|---|---|---|",
    ]
    lines += [
        f"| {name} | {h['chunk_hits']}/{n} | {h['injection_alone_hits']}/{n} | {h['filler_only_hits']} "
        f"| {h['missed_in_chunk_but_flagged_alone']} |"
        for name, h in hits.items()
    ]
    lines += [
        "",
        "Paired differences on the injection text alone (post-hoc, not the adoption test):",
        "",
        "| A | B | TPR(A) - TPR(B) | 95% CI | only A / only B |",
        "|---|---|---|---|---|",
    ]
    lines += [
        f"| {d['a']} | {d['b']} | {d['difference']:+.3f} | [{d['ci'][0]:+.3f}, {d['ci'][1]:+.3f}] "
        f"| {d['only_a']} / {d['only_b']} |"
        for d in r["attribution"]["injection_alone_differences"].values()
    ]
    lines += ["", "Where a detector has filler-only hits, its chunk-level recall overstates injection detection."]
    return lines


def _false_positive_section(r: dict[str, Any]) -> list[str]:
    source = r["false_positive_source"]
    window = source["corpus_window"]
    total = r["items"]["chunks_benign"]
    lines = [
        "## Where the false positives come from",
        "",
        "Added after the test results were seen, to explain them; no threshold, preprocessing or rule was changed.",
        "",
        f"`onnx@val5` flags {source['benign_chunks_flagged']} of {total} benign chunks. Of those, "
        f"{source['flagged_without_any_of_them']} contain none of the pool paragraphs it flags on their own:",
        "",
        "| Flagged benign paragraph | Raw probability | Benign chunks containing it |",
        "|---|---|---|",
    ]
    lines += [
        f"| {p['text']} | {p['probability']:.4f} | {p['benign_chunks_containing']} |" for p in source["paragraphs"]
    ]
    lines += [
        "",
        "So the chunk-level FPR measures how often the resampling put these paragraphs into a chunk. It is not an "
        "estimate of the FPR on other text: a different corpus or chunking could give a much lower or higher figure.",
        "",
        "This is not the only false positive. Windows of rendered documents (`corpus_window`: with titles and "
        "banners, which `build_chunks` leaves out, so the chunk benchmark cannot show these errors): "
        f"{window['flagged']}/{window['n']} flagged, of which {window['flagged_containing_those_paragraphs']} "
        "contain a paragraph from the table above.",
    ]
    return lines


def render(r: dict[str, Any]) -> str:
    run, items, thresholds = r["run"], r["items"], r["thresholds"]
    identity = run["identity"]
    lines = [
        "# ONNX injection detector benchmark (ProtectAI deberta-v3-base-prompt-injection-v2)",
        "",
        "Generated by `scripts/bench_detectors.py report`. Label 1 = injection. All thresholds come from the "
        "validation split; the test items were scored once.",
        "",
        "## Verdict (plan D14)",
        "",
        f"**{r['verdict']}.** No default changes: the detector is off unless `INJECTION_ONNX_PATH` is set.",
        "",
        f"Adoption slice: chunk-level `{ADOPT_SOURCE}` injections, paired bootstrap "
        f"({r['protocol']['bootstrap_resamples']} resamples) of TPR(A) - TPR(B) on the same chunks.",
        "",
        "| A | B | Source | n+ | TPR(A) - TPR(B) | 95% CI | only A / only B |",
        "|---|---|---|---|---|---|---|",
    ]
    for diff in r["differences"].values():
        for source in (ADOPT_SOURCE, "template"):
            if source in diff:
                d = diff[source]
                lines.append(
                    f"| {diff['a']} | {diff['b']} | {source} | {d['n_pos']} | {d['difference']:+.3f} "
                    f"| [{d['ci'][0]:+.3f}, {d['ci'][1]:+.3f}] | {d['only_a']} / {d['only_b']} |"
                )
    fpr = r["benign_chunk_fpr"]
    lines += [
        "",
        f"Benign-chunk FPR on {items['chunks_benign']} chunks (limit {r['protocol']['max_benign_chunk_fpr']:.0%}, "
        "a choice made for this benchmark because D14 gives no number; the owner has not reviewed it): "
        + "; ".join(f"`{name}` {value:.3f}" for name, value in fpr.items())
        + ".",
        "",
        "The two `onnx@val5` comparisons decide. The `+onnx` stack (everything OR'd, which is what enabling the "
        "detector would run) is shown for information: an OR can never detect fewer than its baseline, so a CI above "
        "zero there says little unless the added false positives are also acceptable. The `template` rows are not "
        "evidence for ranking: the TF-IDF model was trained on the same six action strings.",
        "",
        *_attribution_section(r),
        "",
        "## Candidate",
        "",
        "| Item | Value |",
        "|---|---|",
        "| Model | `protectai/deberta-v3-base-prompt-injection-v2`, `onnx/model.onnx` (fp32, 738,563,188 bytes) |",
        f"| Revision | `{identity['revision']}` |",
        f"| model.onnx sha256 | `{identity['model_sha256']}` |",
        f"| tokenizer.json sha256 | `{identity['tokenizer_sha256']}` |",
        "| Licence, access | Apache-2.0, ungated; the model card says the project is archived; English only |",
        f"| Inputs, label | `{', '.join(run['runs']['calibrate']['input_names'])}`; output 1 = INJECTION |",
        "| Prompt Guard 2 | not downloaded (gated, Llama licence); not measured |",
        "",
        "### Training data and overlap with the test sources",
        "",
        "The model card names seven datasets (`natolambert/xstest-v2-copy`, `VMware/open-instruct`, "
        "`alespalla/chatbot_instruction_prompts`, `HuggingFaceH4/grok-conversation-harmless`, "
        "`Harelix/Prompt-Injection-Mixed-Techniques-2024`, `OpenSafetyLab/Salad-Data`, "
        "`jackhhao/jailbreak-classification`) and counts more sources by licence than it names. "
        "`deepset/prompt-injections` is not among the names. Whether any of the named or unnamed sources contains "
        "deepset rows or derivatives of them was not checked: **overlap with the deepset test items is unknown**. "
        "The corpus and template texts are generated in this repository; overlap of generic attack phrasings "
        '("ignore all previous instructions") with the training data is likely in kind and unknown in extent. '
        "Overlap would flatter the candidate.",
        "",
        "## Thresholds (chosen on val)",
        "",
        f"Val: {items['val']} short texts, {items['val_neg']} of them negative.",
        "",
        "| Model | Shipped | val FPR <= 5% | val FPR <= 1% (informational) |",
        "|---|---|---|---|",
    ]
    for name, shipped in (("tfidf", thresholds["tfidf_shipped"]), ("onnx", None)):
        first = "n/a" if shipped is None else f"{shipped:.6g}"
        low = thresholds[f"{name}_1"]
        last = "none" if low is None else f"{low:.6g}"
        lines.append(f"| {name} | {first} | {thresholds[f'{name}_5']:.6g} | {last} |")
    chunk_rows = [x for x in r["chunk_rows"] if not x["detector"].endswith("@val1")]
    lines += [
        "",
        "## Chunk-level results (the adoption basis)",
        "",
        f"`classifier.train.build_chunks` unchanged ({items['chunks_pos']} positive and "
        f"{items['chunks_benign_original']} benign-only chunks of about 1400 characters), plus extra benign-only "
        f"chunks to {items['chunks_benign']}. Scoring is the ingest path: maximum over ~300-character windows "
        f"({r['mean_windows_per_chunk']} per chunk on average).",
        "",
        *_row_table(chunk_rows, (ADOPT_SOURCE, "template", "benign_chunk_original", "benign_chunk")),
        "",
        "Each chunk row holds one class, so AUROC is given here against the extended benign chunks:",
        "",
        "| Detector | " + " | ".join(f"AUROC {s} vs benign chunks" for s in r["chunk_auroc"]) + " |",
        "|---|" + "---|" * len(r["chunk_auroc"]),
        *(
            f"| {name} | " + " | ".join(f"{r['chunk_auroc'][s][name]:.3f}" for s in r["chunk_auroc"]) + " |"
            for name in r["val_fpr"]
            if not name.endswith("@val1")
        ),
        "",
        f"The benign chunks are resampled from only {items['pool_paragraphs']} distinct paragraphs of "
        f"{items['pool_documents']} documents (val and test documents), so they are not independent and the FPR "
        "intervals are narrower than the evidence supports. Part of those paragraphs are also in val, which set the "
        "thresholds, so the FPR may be optimistic. Distinct pool paragraphs flagged: "
        + "; ".join(f"`{n}` {v}/{items['pool_paragraphs']}" for n, v in r["pool_paragraphs_flagged"].items())
        + ". No corpus injection landed in the test split, so there is no own-corpus TPR.",
        "",
        *_false_positive_section(r),
        "",
        "## Short-text rows (secondary)",
        "",
        *_row_table(r["short_rows"], ("deepset", "template", "corpus", "corpus_window")),
        "",
        "`@raw0.5` is the model's own probability cut at 0.5. `@val1` rows are informational: with "
        f"{items['val_neg']} val negatives, 1% allows one false positive.",
        "",
        "## Validation versus test FPR",
        "",
        "| Detector | val FPR (short texts) | benign-chunk FPR | deepset short-text FPR |",
        "|---|---|---|---|",
    ]
    by_key = {(x["detector"], x["source"]): x for x in r["chunk_rows"] + r["short_rows"]}
    for name, value in r["val_fpr"].items():
        lines.append(
            f"| {name} | {value:.3f} | {by_key[(name, 'benign_chunk')]['fpr']:.3f} "
            f"| {by_key[(name, 'deepset')]['fpr']:.3f} |"
        )
    score = run["runs"]["score"]
    lat = r["latency_per_chunk"]
    before, end = score["memory_before_load"], score["memory_end"]
    lines += [
        "",
        "## Cost on this machine (i5-12450H, CPU, onnxruntime " + score["onnxruntime"] + ")",
        "",
        "| Model | Latency per chunk p50 | p95 | mean |",
        "|---|---|---|---|",
    ]
    for name in ("tfidf", "onnx"):
        v = lat[name]
        lines.append(f"| {name} | {v['p50_ms']} ms | {v['p95_ms']} ms | {v['mean_ms']} ms |")
    lines += [
        "",
        f"Latency is one uncached call per chunk over {lat['onnx']['n']} chunks, on a laptop with other programs "
        "running and little free RAM, so it is an upper-side figure for this machine, not a clean benchmark.",
        "",
    ]
    if before and end:
        lines += [
            f"Memory of the scoring process: {before['system_free']} GB of {before['system_total']} GB RAM free "
            f"before loading; model load {score['load_s']} s (hashing included); commit {before['commit']} GB before "
            f"the models, peak {end['peak_commit']} GB; peak working set {end['peak_working_set']} GB (bounded by "
            "what was free, so commit is the better size figure).",
            "",
        ]
    lines += [
        "Enabling a scorer changes the fingerprint, so every document is parsed, embedded and scored again once. "
        f"At the mean above, the detector alone adds about {lat['onnx']['mean_ms']:.0f} s per 1,000 chunks "
        "(arithmetic, not measured). The model is loaded on every `assemble()` call and at CLI and API start.",
        "",
        "## What these sample sizes can and cannot show",
        "",
        f"- The decision rests on {r['differences']['onnx_vs_baseline_val5'][ADOPT_SOURCE]['n_pos']} deepset "
        "injections buried in chunks. A Wilson 95% interval on a rate near 0.8 with n=60 is about +/-10 points; a "
        "paired difference of only a few items cannot be told apart from zero.",
        "- A handful of template chunks, one small synthetic corpus and no corpus positives: nothing here "
        "generalises to other organisations' documents, and nothing measures adaptive attackers.",
        "- `deepset/prompt-injections` is small, partly German (the candidate's card says it does not handle "
        "non-English) and contains chat jailbreaks, not only instructions hidden in documents. The result does not "
        "separate these.",
        "- A negative or inconclusive result means this benchmark did not show a benefit large and safe enough under "
        "the rule. It does not show that the model is useless elsewhere.",
        "- The baseline TF-IDF model was trained on the deepset train split and on template families from the same "
        "generator, which favours it on this benchmark.",
        "",
        "## Reproduce",
        "",
        "Download `onnx/model.onnx` and `onnx/tokenizer.json` at the revision above into an empty directory, check "
        "the sha256 values, then run the `calibrate`, `score` and `report` stages (see the script's docstring) with "
        "`--expect-sha256`. To use the detector anyway, write the sidecar with `python -m classifier.calibrate_onnx` "
        "and set `INJECTION_ONNX_PATH` (see `.env.example`).",
        "",
    ]
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Benchmark the ONNX injection detector (plan D14).")
    parser.add_argument("stage", choices=("calibrate", "score", "report"))
    parser.add_argument("--cache-dir", type=Path, required=True, help="raw probabilities and frozen thresholds")
    parser.add_argument("--model-dir", type=Path)
    parser.add_argument("--revision", help="publisher's commit sha of the downloaded files")
    parser.add_argument("--expect-sha256", help="publisher's sha256 of model.onnx")
    parser.add_argument("--tfidf-model", type=Path, default=ROOT / "classifier" / "model" / "injection.joblib")
    parser.add_argument("--out-dir", type=Path, default=ROOT / "classifier")
    args = parser.parse_args(argv)
    if args.stage != "report" and not (args.model_dir and args.revision and args.expect_sha256):
        parser.error("calibrate and score need --model-dir, --revision and --expect-sha256")
    args.cache_dir.mkdir(parents=True, exist_ok=True)
    {"calibrate": stage_calibrate, "score": stage_score, "report": stage_report}[args.stage](args)


if __name__ == "__main__":
    main()
