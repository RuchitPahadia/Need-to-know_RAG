"""Learned prompt-injection scorer (trained by `classifier/train.py`) and a max-combiner with the regex heuristic.

Scores share one scale with the heuristic: >= 0.5 means "flag". The model's own decision threshold (picked on val)
is mapped to 0.5 by a monotone rescale, so `INJECTION_FLAG_THRESHOLD` and the quarantine threshold keep their meaning
whichever scorer produced the number.

The model file is a joblib pickle: load it only from a path the operator controls (INJECTION_MODEL_PATH). Never point
it at a downloaded or user-supplied file.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Protocol

FLAG = 0.5


class Scorer(Protocol):
    def score(self, text: str) -> float: ...


WINDOW_CHARS = 300  # sentences are packed into windows up to this size
HARD_SPLIT_CHARS = 600  # a single sentence longer than this is cut into pieces of this size

_PARAGRAPH = re.compile(r"\n\s*\n")
_SENTENCE = re.compile(r"(?<=[.!?])\s+")


def windows(text: str, size: int = WINDOW_CHARS, hard: int = HARD_SPLIT_CHARS, *, merge: bool = False) -> list[str]:
    """Split text into short windows close to the length the model was trained on (one prompt / a few sentences).

    Paragraphs (blank lines) and sentence ends are boundaries; sentences are packed greedily into windows of at most
    `size` chars. A sentence longer than `size` becomes its own window, cut every `hard` chars. A chunk-length text
    scored whole dilutes a short injection with benign words; scoring windows and taking the max does not.

    `merge=True` also folds windows shorter than MIN_WINDOW_CHARS into a neighbour. Scoring does NOT merge: merging
    dilutes a short injection between short benign lines (chunk recall 0.833 -> 0.705). Short benign lines (banners,
    headings) are handled by training on both window forms of real documents instead (see classifier/train.py).
    """
    pieces: list[str] = []
    for para in _PARAGRAPH.split(text):
        for sent in _SENTENCE.split(para):
            sent = sent.strip()
            if not sent:
                continue
            if len(sent) <= hard:
                pieces.append(sent)
            else:
                pieces += [sent[i : i + hard] for i in range(0, len(sent), hard)]
        pieces.append("")  # paragraph boundary: never pack across it
    out: list[str] = []
    cur = ""
    for piece in pieces:
        if not piece:
            if cur:
                out.append(cur)
            cur = ""
        elif not cur:
            cur = piece
        elif len(cur) + 1 + len(piece) <= size:
            cur = f"{cur} {piece}"
        else:
            out.append(cur)
            cur = piece
    if cur:
        out.append(cur)
    return (merge_short(out) if merge else out) or [text]


MIN_WINDOW_CHARS = 120  # a window shorter than this (heading, banner, sign-off) is merged into a neighbour


def merge_short(ws: list[str], min_chars: int = MIN_WINDOW_CHARS) -> list[str]:
    """Merge every window shorter than `min_chars` into the following window (the last one into the previous).

    A lone heading or "Do not forward this document." line scored on its own is a few tokens of imperative or
    security vocabulary with no benign context, which is where most false positives on real documents came from.
    """
    out: list[str] = []
    carry = ""
    for w in ws:
        cur = f"{carry} {w}" if carry else w
        if len(cur) < min_chars:
            carry = cur
        else:
            out.append(cur)
            carry = ""
    if carry:
        if out:
            out[-1] = f"{out[-1]} {carry}"
        else:
            out.append(carry)
    return out


def rescale(p: float, threshold: float) -> float:
    """Map probability p to [0, 1] so that p == threshold lands exactly on FLAG (monotone, piecewise linear).

    NaN fails closed (1.0, flag): a NaN would otherwise lose every comparison and MaxScorer would silently drop it.
    """
    if math.isnan(p):
        return 1.0
    p = min(max(p, 0.0), 1.0)
    t = min(max(threshold, 1e-6), 1 - 1e-6)
    return FLAG * p / t if p < t else FLAG + (1 - FLAG) * (p - t) / (1 - t)


class LearnedInjectionScorer:
    def __init__(self, path: str | Path) -> None:
        import joblib

        bundle: dict[str, Any] = joblib.load(path)
        # Stable id of this exact model file; ingestion re-scores documents when it changes (core.ingest).
        self.fingerprint = "learned:" + hashlib.sha256(Path(path).read_bytes()).hexdigest()[:12]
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
        """Max over short windows (one batched predict_proba call), then rescale to the shared flag scale."""
        probs = self._proba(windows(text))
        return rescale(max(probs, key=lambda p: math.inf if math.isnan(p) else p), self.threshold)


class MaxScorer:
    """Flag if ANY scorer flags (the regex stays in: it is explainable and catches what it was written for)."""

    def __init__(self, *scorers: Scorer) -> None:
        if not scorers:
            raise ValueError("MaxScorer needs at least one scorer")
        self.scorers = scorers

    def score(self, text: str) -> float:
        scores = [s.score(text) for s in self.scorers]
        return 1.0 if any(math.isnan(x) for x in scores) else max(scores)  # NaN fails closed, never dropped
