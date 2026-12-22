"""Injection-detector metrics on labelled splits (plan M9x).

The input is a list of labelled `classifier.train.Example`s. A threshold is chosen on **val** data by
`select_threshold`, then handed to `detector_rows`, which reports the realised test FPR and TPR with Wilson CIs, one
row per detector and source (sources are never pooled). Nothing here selects anything on test data.

A chunk is flagged when `score >= threshold`. A NaN score fails closed (flagged, and ranked above every number), as in
`classifier.learned.MaxScorer`.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:  # classifier.train imports sklearn and joblib at module level: never import it at runtime
    from classifier.learned import Scorer
    from classifier.train import Example

DECISION_FPR = 0.05  # adoption decision point
INFORMATIONAL_FPR = 0.01  # reported only: ~95 negatives give a resolution of about one false positive
_Z95 = 1.959963984540054

Interval = tuple[float, float]


@dataclass(frozen=True)
class DetectorRow:
    """One detector on one source. A rate (and its CI) is None when the source has no item of that class."""

    detector: str
    source: str
    threshold: float
    n_pos: int
    n_neg: int
    tp: int
    fp: int
    tpr: float | None
    tpr_ci: Interval | None
    fpr: float | None
    fpr_ci: Interval | None
    auroc: float | None


@dataclass(frozen=True)
class TprDifference:
    """TPR(a) - TPR(b) on the same positive items, with a paired percentile-bootstrap CI."""

    n_pos: int
    difference: float
    ci: Interval

    @property
    def excludes_zero(self) -> bool:
        return self.ci[0] > 0 or self.ci[1] < 0


def _wilson(successes: int, n: int, z: float = _Z95) -> Interval | None:
    if n == 0:
        return None
    p = successes / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def _ranked(score: float) -> float:
    return math.inf if math.isnan(score) else score


def _check(labels: Sequence[int], scores: Sequence[float]) -> None:
    if len(labels) != len(scores):
        raise ValueError("labels and scores differ in length")
    if any(y not in (0, 1) for y in labels):
        raise ValueError("labels must be 0 or 1")


def auroc(labels: Sequence[int], scores: Sequence[float]) -> float | None:
    """P(a positive scores above a negative), ties counted half. None when only one class is present."""
    _check(labels, scores)
    pos = [_ranked(s) for y, s in zip(labels, scores, strict=True) if y == 1]
    neg = np.sort([_ranked(s) for y, s in zip(labels, scores, strict=True) if y == 0])
    if not pos or not len(neg):
        return None
    below = np.searchsorted(neg, pos, side="left")
    not_above = np.searchsorted(neg, pos, side="right")
    return float((below + not_above).sum() / (2 * len(pos) * len(neg)))


def _threshold_for_fpr(labels: Sequence[int], scores: Sequence[float], max_fpr: float) -> float:
    """Lowest observed threshold whose FPR is <= max_fpr (lowest threshold = highest TPR)."""
    _check(labels, scores)
    if not 0.0 <= max_fpr <= 1.0:
        raise ValueError("target FPR must be between 0 and 1")
    negatives = [_ranked(s) for y, s in zip(labels, scores, strict=True) if y == 0]
    if not negatives:
        raise ValueError("cannot target an FPR without negatives")
    candidates = sorted({s for s in scores if math.isfinite(s)})
    # one step above the maximum: "flag nothing", needed when even the top score is too often a negative
    candidates.append(math.nextafter(candidates[-1], math.inf) if candidates else 1.0)
    for threshold in candidates:
        if sum(s >= threshold for s in negatives) / len(negatives) <= max_fpr:
            return threshold
    raise ValueError("no threshold reaches the target FPR: too many negatives have a NaN or infinite score")


def tpr_at_fpr(labels: Sequence[int], scores: Sequence[float], max_fpr: float) -> float | None:
    """Best TPR reachable on THESE data with FPR <= max_fpr (a ROC point, no interpolation). None without positives.

    For a realised test-set rate at a val-chosen threshold use `detector_rows`, not this.
    """
    threshold = _threshold_for_fpr(labels, scores, max_fpr)
    flagged = [_ranked(s) >= threshold for y, s in zip(labels, scores, strict=True) if y == 1]
    return sum(flagged) / len(flagged) if flagged else None


def select_threshold(val: Sequence[Example], scorer: Scorer, target_fpr: float = DECISION_FPR) -> float:
    """Threshold for `scorer` chosen on the validation split only."""
    return _threshold_for_fpr([e.label for e in val], [scorer.score(e.text) for e in val], target_fpr)


def detector_rows(
    examples: Sequence[Example], scorers: Mapping[str, Scorer], thresholds: Mapping[str, float]
) -> list[DetectorRow]:
    """One row per (detector, source) on `examples` (the test split) at the preselected thresholds."""
    missing = sorted(set(scorers) - set(thresholds))
    if missing:
        raise ValueError(f"no threshold for detector(s): {', '.join(missing)}")
    by_source: dict[str, list[Example]] = {}
    for ex in examples:
        by_source.setdefault(ex.source, []).append(ex)

    rows = []
    for name, scorer in scorers.items():
        threshold = thresholds[name]
        for source, items in sorted(by_source.items()):
            labels = [e.label for e in items]
            scores = [scorer.score(e.text) for e in items]
            area = auroc(labels, scores)  # also validates the labels
            flags = [_ranked(s) >= threshold for s in scores]
            n_pos = sum(labels)
            n_neg = len(labels) - n_pos
            tp = sum(f for f, y in zip(flags, labels, strict=True) if y == 1)
            fp = sum(f for f, y in zip(flags, labels, strict=True) if y == 0)
            rows.append(
                DetectorRow(
                    detector=name,
                    source=source,
                    threshold=threshold,
                    n_pos=n_pos,
                    n_neg=n_neg,
                    tp=tp,
                    fp=fp,
                    tpr=tp / n_pos if n_pos else None,
                    tpr_ci=_wilson(tp, n_pos),
                    fpr=fp / n_neg if n_neg else None,
                    fpr_ci=_wilson(fp, n_neg),
                    auroc=area,
                )
            )
    return rows


def tpr_difference(
    examples: Sequence[Example],
    a: Scorer,
    threshold_a: float,
    b: Scorer,
    threshold_b: float,
    *,
    n_boot: int = 2000,
    seed: int = 0,
    alpha: float = 0.05,
) -> TprDifference:
    """Paired bootstrap of TPR(a) - TPR(b): each replicate resamples items once and applies them to both detectors.

    The caller picks the items (for adoption: the chunk-level test positives of one source).
    """
    positives = [e.text for e in examples if e.label == 1]
    if not positives:
        raise ValueError("TPR difference needs at least one positive example")
    delta = np.array(
        [int(_ranked(a.score(t)) >= threshold_a) - int(_ranked(b.score(t)) >= threshold_b) for t in positives]
    )
    picks = np.random.default_rng(seed).integers(0, len(delta), size=(n_boot, len(delta)))
    low, high = np.quantile(delta[picks].mean(axis=1), [alpha / 2, 1 - alpha / 2])
    return TprDifference(n_pos=len(positives), difference=float(delta.mean()), ci=(float(low), float(high)))
