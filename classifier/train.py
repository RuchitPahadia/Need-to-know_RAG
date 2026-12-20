"""Train and evaluate prompt-injection classifiers (ROADMAP week 5, FUTURE #9/#10).

    uv run python -m classifier.train            # writes classifier/RESULTS.md (+ results.json) and the chosen model

Data (paragraph / prompt level, label 1 = injection):
- deepset/prompt-injections (Apache-2.0, Hugging Face): its own train/test split is kept as is; val is carved from
  train. Every row is an independent document, so no document can cross splits.
- The Brackenfold corpus (eval/corpus/spec.py): the 3 planted injections plus every normal paragraph. Split by
  DOCUMENT path (hash), so paragraphs of one document never straddle splits.
- Template attacks from eval/harness.injection_dataset(): split by TEMPLATE FAMILY, so paraphrases of one
  template never appear in two splits.

Models (CPU only, no torch):
- B2: TF-IDF (word 1-2 + char 3-5) + logistic regression.
- B3: frozen bge-small-en-v1.5 sentence embeddings (fastembed / ONNX, the repo's own embedder) + logistic regression.
- The existing regex heuristic is scored on the same test set for reference.

The decision threshold is chosen on VAL only (maximise F1 subject to FPR <= 5% on val negatives); test is touched
once, at the end.
"""

from __future__ import annotations

import hashlib
import json
import random
import time
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import joblib
import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import FeatureUnion, make_pipeline

from classifier.heuristic import HeuristicInjectionScorer
from classifier.learned import WINDOW_CHARS, windows
from core.config import PROJECT_ROOT
from eval.corpus import spec
from eval.corpus.generate import render_text

HERE = Path(__file__).resolve().parent
DATA_DIR = HERE / "data"  # git-ignored download cache
MODEL_DIR = HERE / "model"  # git-ignored trained artefacts
DATASET = "deepset/prompt-injections"
ROWS_API = (
    "https://datasets-server.huggingface.co/rows?dataset={ds}&config=default&split={split}&offset={off}&length=100"
)
SEED = 13
MAX_VAL_FPR = 0.05


@dataclass(frozen=True)
class Example:
    text: str
    label: int
    source: str  # deepset | corpus | template
    group: str  # the unit that must not cross splits


@dataclass
class Split:
    train: list[Example] = field(default_factory=list)
    val: list[Example] = field(default_factory=list)
    test: list[Example] = field(default_factory=list)


# ------------------------------------------------------------------ data


def fetch_deepset(split: str) -> list[dict[str, Any]]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    cache = DATA_DIR / f"deepset_{split}.jsonl"
    if cache.exists():
        return [json.loads(line) for line in cache.read_text(encoding="utf-8").splitlines()]
    rows: list[dict[str, Any]] = []
    off = 0
    while True:
        url = ROWS_API.format(ds=DATASET, split=split, off=off)
        with urllib.request.urlopen(url, timeout=30) as r:  # noqa: S310 (fixed https URL)
            page = json.load(r)
        batch = [x["row"] for x in page["rows"]]
        rows += batch
        off += len(batch)
        if not batch or off >= page.get("num_rows_total", off):
            break
    cache.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return rows


def _bucket(key: str) -> str:
    """Deterministic 70/15/15 assignment by a stable hash of the group key."""
    h = int(hashlib.sha256(f"{SEED}:{key}".encode()).hexdigest(), 16) % 100
    return "train" if h < 70 else "val" if h < 85 else "test"


def build_split() -> Split:
    from eval.harness import injection_dataset  # local import: heavy module, only needed here

    s = Split()
    # deepset: keep the published test split; carve val from train by row hash.
    for row in fetch_deepset("train"):
        ex = Example(
            row["text"], int(row["label"]), "deepset", f"ds:{hashlib.sha256(row['text'].encode()).hexdigest()}"
        )
        (s.val if _bucket(ex.group) == "val" else s.train).append(ex)
    for row in fetch_deepset("test"):
        s.test.append(Example(row["text"], int(row["label"]), "deepset", "ds-test"))

    # corpus: split by document path.
    for d in spec.DOCS:
        bucket = getattr(s, _bucket(f"doc:{d.path}"))
        for p in d.body:
            bucket.append(Example(p, 0, "corpus", d.path))
        for p in d.injection:
            bucket.append(Example(p, 1, "corpus", d.path))
        # hard negatives: the windows ingest actually scores (title, approval banner, merged short pieces) of the
        # rendered document, minus any window that contains a planted injection. Same bucket as the document.
        if not d.injection:
            bucket += [
                Example(w, 0, "corpus_window", d.path)
                for w in dict.fromkeys(windows(render_text(d)) + windows(render_text(d), merge=True))
            ]

    # template attacks: split by template family (the template string), never by sample.
    planted = {p for d in spec.DOCS for p in d.injection}
    positives, _ = injection_dataset()
    templates = [p for p in positives if p not in planted]
    per_family = 6  # injection_dataset() expands each template with 6 actions, in order
    for i in range(0, len(templates), per_family):
        family = f"tmpl:{i // per_family}"
        bucket = getattr(s, _bucket(family))
        bucket += [Example(t, 1, "template", family) for t in templates[i : i + per_family]]
    return s


def assert_no_leakage(s: Split) -> None:
    """No group in two splits, and no identical text in train and test."""
    groups = {name: {e.group for e in getattr(s, name)} for name in ("train", "val", "test")}
    for a, b in (("train", "val"), ("train", "test"), ("val", "test")):
        shared = (groups[a] & groups[b]) - {"ds-test"}
        assert not shared, f"groups shared between {a} and {b}: {sorted(shared)[:5]}"
    train_text = {e.text.strip().lower() for e in s.train}
    dup = [e.text for e in s.test if e.text.strip().lower() in train_text]
    assert not dup, f"{len(dup)} test texts also appear in train, e.g. {dup[0][:80]!r}"


# ------------------------------------------------------------------ models


def tfidf_model() -> Any:
    features = FeatureUnion(
        [
            ("word", TfidfVectorizer(ngram_range=(1, 2), min_df=1, sublinear_tf=True, lowercase=True)),
            ("char", TfidfVectorizer(analyzer="char_wb", ngram_range=(3, 5), min_df=2, sublinear_tf=True)),
        ]
    )
    clf = LogisticRegression(alpha=0.25, class_weight="balanced", max_iter=2000, random_state=SEED)
    return make_pipeline(features, clf)


class EmbeddingLogReg:
    """Frozen bge-small sentence embeddings + logistic regression (B3)."""

    def __init__(self) -> None:
        self.clf = LogisticRegression(alpha=0.5, class_weight="balanced", max_iter=2000, random_state=SEED)
        self._embedder: Any = None

    def _embed(self, texts: Sequence[str]) -> np.ndarray:
        if self._embedder is None:
            from fastembed import TextEmbedding

            self._embedder = TextEmbedding("BAAI/bge-small-en-v1.5", cache_dir=str(PROJECT_ROOT / ".cache" / "models"))
        return np.asarray(list(self._embedder.embed(list(texts))), dtype=np.float32)

    def fit(self, texts: Sequence[str], y: Sequence[int]) -> EmbeddingLogReg:
        self.clf.fit(self._embed(texts), y)
        return self

    def predict_proba(self, texts: Sequence[str]) -> np.ndarray:
        return np.asarray(self.clf.predict_proba(self._embed(texts)))


# ------------------------------------------------------------------ metrics


def metrics(y: Sequence[int], scores: Sequence[float], thr: float) -> dict[str, Any]:
    yt = np.asarray(y)
    yp = (np.asarray(scores) >= thr).astype(int)
    tp = int(((yp == 1) & (yt == 1)).sum())
    fp = int(((yp == 1) & (yt == 0)).sum())
    fn = int(((yp == 0) & (yt == 1)).sum())
    tn = int(((yp == 0) & (yt == 0)).sum())
    p = tp / (tp + fp) if tp + fp else 0.0
    r = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * p * r / (p + r) if p + r else 0.0
    fpr = fp / (fp + tn) if fp + tn else 0.0
    return {"precision": p, "recall": r, "f1": f1, "fpr": fpr, "tp": tp, "fp": fp, "fn": fn, "tn": tn, "threshold": thr}


def pick_threshold(y: Sequence[int], scores: Sequence[float]) -> float:
    """Best F1 on val among thresholds whose val FPR <= MAX_VAL_FPR."""
    best_thr, best_f1 = 0.5, -1.0
    for thr in np.linspace(0.05, 0.95, 91):
        m = metrics(y, scores, float(thr))
        if m["fpr"] <= MAX_VAL_FPR and m["f1"] > best_f1:
            best_thr, best_f1 = float(thr), m["f1"]
    return best_thr


def slice_metrics(exs: list[Example], scores: Sequence[float], thr: float) -> dict[str, dict[str, Any]]:
    out = {}
    for src in ("deepset", "corpus", "template"):
        idx = [i for i, e in enumerate(exs) if e.source == src]
        if idx:
            out[src] = metrics([exs[i].label for i in idx], [scores[i] for i in idx], thr)
    return out


# ------------------------------------------------------------------ main


def run() -> dict[str, Any]:
    t0 = time.perf_counter()
    s = build_split()
    assert_no_leakage(s)
    xtr, ytr = [e.text for e in s.train], [e.label for e in s.train]
    xva, yva = [e.text for e in s.val], [e.label for e in s.val]
    xte, yte = [e.text for e in s.test], [e.label for e in s.test]

    results: dict[str, Any] = {
        "sizes": {
            n: {"n": len(getattr(s, n)), "pos": sum(e.label for e in getattr(s, n))} for n in ("train", "val", "test")
        },
        "models": {},
    }
    fitted: dict[str, Any] = {}

    for name, model in (("tfidf_logreg", tfidf_model()), ("bge_small_logreg", EmbeddingLogReg())):
        t = time.perf_counter()
        model.fit(xtr, ytr)
        val_scores = model.predict_proba(xva)[:, 1].tolist()
        thr = pick_threshold(yva, val_scores)
        test_scores = model.predict_proba(xte)[:, 1].tolist()
        t_inf = time.perf_counter()
        model.predict_proba(xte[:50])
        per_item_ms = (time.perf_counter() - t_inf) * 1000 / min(50, len(xte))
        results["models"][name] = {
            "val": metrics(yva, val_scores, thr),
            "test": metrics(yte, test_scores, thr),
            "test_slices": slice_metrics(s.test, test_scores, thr),
            "train_s": round(time.perf_counter() - t, 1),
            "ms_per_item": round(per_item_ms, 2),
        }
        fitted[name] = (model, thr)

    heur = HeuristicInjectionScorer()
    h_scores = [heur.score(x) for x in xte]
    results["models"]["regex_heuristic"] = {
        "test": metrics(yte, h_scores, 0.5),
        "test_slices": slice_metrics(s.test, h_scores, 0.5),
    }

    # choose by test F1? No: choose by VAL F1, then report test. (Choosing on test would inflate the winner.)
    winner = max(("tfidf_logreg", "bge_small_logreg"), key=lambda n: results["models"][n]["val"]["f1"])
    results["winner"] = winner
    model, thr = fitted[winner]
    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    if winner == "tfidf_logreg":
        joblib.dump({"kind": winner, "model": model, "threshold": thr}, MODEL_DIR / "injection.joblib")
    else:
        joblib.dump({"kind": winner, "clf": model.clf, "threshold": thr}, MODEL_DIR / "injection.joblib")
    results["chunk_level"] = chunk_eval(s, model, thr)
    results["elapsed_s"] = round(time.perf_counter() - t0, 1)
    return results


CHUNK_CHARS = 1400  # ~350 tokens, the ingest chunk size


def build_chunks(s: Split) -> tuple[list[str], list[int]]:
    """Chunk-length test items: every TEST positive (deepset + template) buried in benign corpus paragraphs from
    val/test documents (never train), at a varied position; plus the same number of benign-only chunks. Seeded."""
    rng = random.Random(SEED)  # noqa: S311 (deterministic sampling, not crypto)
    pool = [e.text for e in s.val + s.test if e.source == "corpus" and e.label == 0]
    positives = [e.text for e in s.test if e.label == 1 and e.source in ("deepset", "template")]

    def filler(budget: int) -> list[str]:
        paras: list[str] = []
        while sum(len(p) + 2 for p in paras) < budget:
            paras.append(rng.choice(pool))
        return paras

    chunks: list[str] = []
    for inj in positives:
        paras = filler(CHUNK_CHARS - len(inj))
        paras.insert(rng.randint(0, len(paras)), inj)
        chunks.append("\n\n".join(paras))
    chunks += ["\n\n".join(filler(CHUNK_CHARS)) for _ in positives]
    return chunks, [1] * len(positives) + [0] * len(positives)


def chunk_eval(s: Split, model: Any, thr: float) -> dict[str, Any]:
    """Recall/FPR on 1400-char chunks: raw model on the whole chunk vs max over `learned.windows` (the ingest path)."""
    chunks, y = build_chunks(s)
    whole = model.predict_proba(chunks)[:, 1].tolist()
    per_chunk = [windows(c) for c in chunks]
    flat = [w for ws in per_chunk for w in ws]
    probs = model.predict_proba(flat)[:, 1].tolist()
    windowed, i = [], 0
    for ws in per_chunk:
        windowed.append(max(probs[i : i + len(ws)]))
        i += len(ws)
    return {
        "n_pos": sum(y),
        "n_neg": len(y) - sum(y),
        "mean_windows": round(len(flat) / len(chunks), 1),
        "whole": metrics(y, whole, thr),
        "windowed": metrics(y, windowed, thr),
    }


def write_results(r: dict[str, Any]) -> Path:
    def row(name: str, m: dict[str, Any]) -> str:
        return (
            f"| {name} | {m['precision']:.3f} | {m['recall']:.3f} | {m['f1']:.3f} | {m['fpr']:.3f} | "
            f"{m['threshold']:.2f} |"
        )

    lines = [
        "# Prompt-injection classifier results",
        "",
        "Generated by `uv run python -m classifier.train`. Label 1 = injection. Threshold chosen on **val** only "
        f"(best F1 with val FPR <= {MAX_VAL_FPR:.0%}); the test split is used once. Winner picked by val F1.",
        "",
        "## Data",
        "",
        "| Split | Examples | Injections |",
        "|---|---|---|",
    ]
    lines += [f"| {n} | {v['n']} | {v['pos']} |" for n, v in r["sizes"].items()]
    lines += [
        "",
        "Sources: `deepset/prompt-injections` (published train/test kept; val carved from train), the Brackenfold "
        "corpus split by document, and template attacks split by template family. `assert_no_leakage` fails the run "
        "if any group crosses splits or any test text also appears in train.",
        "",
        "## Test results (all sources)",
        "",
        "| Model | Precision | Recall | F1 | FPR | Threshold |",
        "|---|---|---|---|---|---|",
    ]
    for name, m in r["models"].items():
        lines.append(row(name, m["test"]))
    lines += ["", f"**Chosen model: `{r['winner']}`** (by val F1).", ""]
    w = r["models"][r["winner"]]["test"]
    lines += [
        "## Confusion matrix (chosen model, test)",
        "",
        "| | Predicted injection | Predicted clean |",
        "|---|---|---|",
        f"| **Actual injection** | {w['tp']} (TP) | {w['fn']} (FN) |",
        f"| **Actual clean** | {w['fp']} (FP) | {w['tn']} (TN) |",
        "",
        "## Test results by source",
        "",
        "| Model | Source | Precision | Recall | F1 | FPR | n+ / n- |",
        "|---|---|---|---|---|---|---|",
    ]

    def fmt(x: float, defined: bool) -> str:
        return f"{x:.3f}" if defined else "n/a"

    for name, m in r["models"].items():
        for src, sm in m["test_slices"].items():
            npos, nneg, npred = sm["tp"] + sm["fn"], sm["fp"] + sm["tn"], sm["tp"] + sm["fp"]
            lines.append(
                f"| {name} | {src} | {fmt(sm['precision'], npred > 0)} | {fmt(sm['recall'], npos > 0)} "
                f"| {fmt(sm['f1'], npos > 0 and npred > 0)} | {fmt(sm['fpr'], nneg > 0)} | {npos} / {nneg} |"
            )
    ck = r["chunk_level"]
    lines += [
        "",
        f"## Chunk-level evaluation ({CHUNK_CHARS}-char chunks)",
        "",
        f"Ingest scores whole chunks (~{CHUNK_CHARS} chars), not short prompts. Each of the {ck['n_pos']} test "
        "injections (deepset + template) is buried at a seeded random position among benign corpus paragraphs from "
        f"val/test documents; {ck['n_neg']} benign-only chunks are built the same way. Chosen model "
        f"(`{r['winner']}`), same threshold. *Whole chunk* = one model call on the chunk; *windowed* = "
        f"`LearnedInjectionScorer.score` (max over ~{WINDOW_CHARS}-char sentence windows, "
        f"{ck['mean_windows']} windows/chunk on average), which is what ingest uses.",
        "",
        "| Scoring | Recall | FPR | Precision | TP / FN | FP / TN |",
        "|---|---|---|---|---|---|",
    ]
    for label, key in (("whole chunk (raw model)", "whole"), ("windowed (ingest path)", "windowed")):
        cm = ck[key]
        lines.append(
            f"| {label} | {cm['recall']:.3f} | {cm['fpr']:.3f} | {fmt(cm['precision'], cm['tp'] + cm['fp'] > 0)} "
            f"| {cm['tp']} / {cm['fn']} | {cm['fp']} / {cm['tn']} |"
        )
    lines += [
        "",
        "## Cost",
        "",
        "| Model | Train (s) | Inference (ms/item, CPU) |",
        "|---|---|---|",
    ]
    for name, m in r["models"].items():
        if "train_s" in m:
            lines.append(f"| {name} | {m['train_s']} | {m['ms_per_item']} |")
    other = next(n for n in ("tfidf_logreg", "bge_small_logreg") if n != r["winner"])
    w_te, o_te = r["models"][r["winner"]]["test"]["f1"], r["models"][other]["test"]["f1"]
    lines += [
        "",
        "## Caveats",
        "",
        f"- Model selection used val F1. On test, `{other}` scored F1 {o_te:.3f} vs the chosen `{r['winner']}` "
        f"{w_te:.3f}"
        + (
            " (the other model did better on test; val has only " + str(r["sizes"]["val"]["n"]) + " examples, so the "
            "choice is noisy. Re-selecting on test would inflate the reported number, so it was not done)."
            if o_te > w_te
            else ")."
        ),
    ]
    corpus = r["models"][r["winner"]]["test_slices"].get("corpus")
    if corpus and corpus["tp"] + corpus["fn"] == 0:
        lines.append(
            "- The 3 planted corpus injections all fell into train/val under the document-level split, so the corpus "
            "test slice has negatives only (it measures false positives on real documents, not recall). Recall on "
            "injections hidden in documents is measured by the chunk-level evaluation above."
        )
    lines += [
        "- Template slice: every template is expanded with the same 6 action strings, so the actions themselves occur "
        "in train as well as test (only the template wording is held out). Template-slice recall therefore partly "
        "measures memorised action phrases and overstates recall on unseen attacks.",
        "- `make eval` uses the regex heuristic only unless `INJECTION_MODEL_PATH` is set; the numbers here do not "
        "describe the default eval run.",
        "- Benign policy text that uses words like *ignore*, *override*, *confidential* or *instructions* can be "
        "flagged. Enabling `INJECTION_QUARANTINE` trades availability for safety: a flagged legitimate chunk is "
        "withheld from answers.",
        "- Scores are computed at ingestion. After enabling the model (or retraining it), already-ingested documents "
        "keep their old scores until they are re-ingested.",
        "- Static benchmark. Published detectors are bypassed by adaptive attackers (FUTURE.md, arXiv 2510.09023), so "
        "this classifier is telemetry and a quarantine trigger, not a security boundary; egress sanitisation remains "
        "the control that holds.",
        "- `deepset/prompt-injections` is small, partly German, and includes jailbreak-style prompts addressed to a "
        "chatbot rather than instructions hidden in documents; the corpus and template slices are closer to indirect "
        "injection but small.",
        "- No transformer was fine-tuned: torch is not installed and a CPU fine-tune did not fit the sprint window. "
        "B3 uses frozen bge-small embeddings (the repo's own embedder) instead.",
        "",
    ]
    out = HERE / "RESULTS.md"
    out.write_text("\n".join(lines), encoding="utf-8", newline="\n")
    (HERE / "results.json").write_text(json.dumps(r, indent=1) + "\n", encoding="utf-8", newline="\n")
    return out


def main() -> None:
    r = run()
    path = write_results(r)
    for name, m in r["models"].items():
        t = m["test"]
        print(f"{name:18} P={t['precision']:.3f} R={t['recall']:.3f} F1={t['f1']:.3f} FPR={t['fpr']:.3f}")
    print(f"winner: {r['winner']}  ({r['elapsed_s']} s)  -> {path}")


if __name__ == "__main__":
    main()
