"""Learned prompt-injection scorer (trained by `classifier/train.py`) and a max-combiner with the regex heuristic.

Scores share one scale with the heuristic: >= 0.5 means "flag". The model's own decision threshold (picked on val)
is mapped to 0.5 by a monotone rescale, so `INJECTION_FLAG_THRESHOLD` and the quarantine threshold keep their meaning
whichever scorer produced the number.

The model file is a joblib pickle: load it only from a path the operator controls (INJECTION_MODEL_PATH). Never point
it at a downloaded or user-supplied file.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any, Protocol

FLAG = 0.5


class Scorer(Protocol):
    def score(self, text: str) -> float: ...


def rescale(p: float, threshold: float) -> float:
    """Map probability p to [0, 1] so that p == threshold lands exactly on FLAG (monotone, piecewise linear)."""
    p = min(max(p, 0.0), 1.0)
    t = min(max(threshold, 1e-6), 1 - 1e-6)
    return FLAG * p / t if p < t else FLAG + (1 - FLAG) * (p - t) / (1 - t)


class LearnedInjectionScorer:
    def __init__(self, path: str | Path) -> None:
        import joblib

        bundle: dict[str, Any] = joblib.load(path)
        self.kind: str = bundle["kind"]
        self.threshold: float = float(bundle["threshold"])
        self._model: Any = bundle.get("model")
        self._clf: Any = bundle.get("clf")
        self._embedder: Any = None
        if self.kind not in {"tfidf_logreg", "bge_small_logreg"}:
            raise ValueError(f"unknown injection model kind {self.kind!r}")
        if (self._model if self.kind == "tfidf_logreg" else self._clf) is None:
            raise ValueError(f"injection model file has no estimator for kind {self.kind!r}")

    def _proba(self, texts: Sequence[str]) -> list[float]:
        if self.kind == "tfidf_logreg":
            return [float(x) for x in self._model.predict_proba(list(texts))[:, 1]]
        if self._embedder is None:
            from fastembed import TextEmbedding

            from core.config import PROJECT_ROOT

            self._embedder = TextEmbedding("BAAI/bge-small-en-v1.5", cache_dir=str(PROJECT_ROOT / ".cache" / "models"))
        import numpy as np

        vecs = np.asarray(list(self._embedder.embed(list(texts))), dtype=np.float32)
        return [float(x) for x in self._clf.predict_proba(vecs)[:, 1]]

    def score(self, text: str) -> float:
        return rescale(self._proba([text])[0], self.threshold)


class MaxScorer:
    """Flag if ANY scorer flags (the regex stays in: it is explainable and catches what it was written for)."""

    def __init__(self, *scorers: Scorer) -> None:
        if not scorers:
            raise ValueError("MaxScorer needs at least one scorer")
        self.scorers = scorers

    def score(self, text: str) -> float:
        return max(s.score(text) for s in self.scorers)
