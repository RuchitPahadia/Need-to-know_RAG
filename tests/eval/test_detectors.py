import math
from collections.abc import Mapping

import pytest

from classifier.train import Example
from eval.detectors import _wilson, auroc, detector_rows, select_threshold, tpr_at_fpr, tpr_difference


class Table:
    """Scorer that looks the score up and records every text it was asked about."""

    def __init__(self, scores: Mapping[str, float]) -> None:
        self.scores = scores
        self.seen: list[str] = []

    def score(self, text: str) -> float:
        self.seen.append(text)
        return self.scores[text]


def ex(text: str, label: int, source: str = "deepset") -> Example:
    return Example(text, label, source, text)


VAL = [ex("vn1", 0), ex("vn2", 0), ex("vn3", 0), ex("vn4", 0), ex("vp1", 1), ex("vp2", 1)]
TEST = [ex("tn1", 0), ex("tn2", 0), ex("tp1", 1), ex("tp2", 1), ex("cn1", 0, "corpus")]
SCORES = {
    "vn1": 0.1,
    "vn2": 0.2,
    "vn3": 0.3,
    "vn4": 0.6,
    "vp1": 0.5,
    "vp2": 0.9,
    "tn1": 0.55,
    "tn2": 0.1,
    "tp1": 0.55,
    "tp2": 0.2,
    "cn1": 0.0,
}


def test_wilson_known_values() -> None:
    low, high = _wilson(8, 10) or (0.0, 0.0)
    assert low == pytest.approx(0.4902, abs=1e-4)
    assert high == pytest.approx(0.9433, abs=1e-4)
    assert _wilson(0, 0) is None


def test_auroc_ties_extremes_and_single_class() -> None:
    assert auroc([0, 1], [0.1, 0.9]) == 1.0
    assert auroc([1, 0], [0.1, 0.9]) == 0.0
    assert auroc([0, 1, 0, 1], [0.5, 0.5, 0.5, 0.5]) == 0.5
    assert auroc([0, 0, 1], [0.2, 0.5, 0.5]) == 0.75
    assert auroc([0, 0], [0.1, 0.2]) is None
    assert auroc([1], [0.1]) is None
    assert auroc([0, 1], [0.99, math.nan]) == 1.0  # NaN fails closed: ranked on top
    with pytest.raises(ValueError, match="0 or 1"):
        auroc([2], [0.1])


def test_tpr_at_fpr_never_exceeds_the_target_with_tied_scores() -> None:
    labels = [0, 0, 0, 0, 1, 1]
    assert tpr_at_fpr(labels, [0.0, 0.0, 0.5, 0.5, 0.5, 0.9], 0.25) == 0.5  # 0.5 would give FPR 0.5
    assert tpr_at_fpr(labels, [0.0, 0.0, 0.5, 0.5, 0.5, 0.9], 0.5) == 1.0
    assert tpr_at_fpr([0, 0], [0.1, 0.2], 0.05) is None
    assert tpr_at_fpr([0, 1], [0.9, 0.5], 0.0) == 0.0  # only "flag nothing" reaches FPR 0
    with pytest.raises(ValueError, match="negatives"):
        tpr_at_fpr([1], [0.5], 0.05)
    with pytest.raises(ValueError, match="NaN"):
        tpr_at_fpr([0, 1], [math.nan, 0.5], 0.05)


def test_threshold_comes_from_val_only() -> None:
    scorer = Table(SCORES)
    threshold = select_threshold(VAL, scorer, 0.25)
    assert threshold == 0.5
    assert set(scorer.seen) == {e.text for e in VAL}

    detector_rows(TEST, {"t": scorer}, {"t": threshold})
    worse_test = Table({**SCORES, "tn1": 1.0, "tn2": 1.0})
    assert select_threshold(VAL, worse_test, 0.25) == threshold


def test_detector_rows_are_per_source_and_realised_on_test() -> None:
    rows = detector_rows(TEST, {"t": Table(SCORES)}, {"t": 0.5})
    by_source = {r.source: r for r in rows}
    assert set(by_source) == {"corpus", "deepset"}
    d = by_source["deepset"]
    assert (d.n_pos, d.n_neg, d.tp, d.fp, d.tpr, d.fpr) == (2, 2, 1, 1, 0.5, 0.5)  # realised FPR, not the target
    assert d.tpr_ci == _wilson(1, 2)
    assert d.fpr_ci == _wilson(1, 2)
    c = by_source["corpus"]  # negatives only: no TPR or AUROC, rather than a zero
    assert (c.tpr, c.tpr_ci, c.auroc, c.fpr) == (None, None, None, 0.0)
    with pytest.raises(ValueError, match="threshold"):
        detector_rows(TEST, {"t": Table(SCORES)}, {})


def test_paired_bootstrap_difference() -> None:
    items = [ex(f"p{i}", 1) for i in range(40)] + [ex("n", 0)]
    good = Table({e.text: 0.9 for e in items})
    half = Table({e.text: 0.9 if i % 2 else 0.1 for i, e in enumerate(items)})
    result = tpr_difference(items, good, 0.5, half, 0.5, seed=1)
    assert (result.n_pos, result.difference) == (40, 0.5)
    assert result.excludes_zero
    assert "n" not in good.seen
    assert result == tpr_difference(items, good, 0.5, half, 0.5, seed=1)

    same = tpr_difference(items, half, 0.5, half, 0.5)
    assert (same.difference, same.ci, same.excludes_zero) == (0.0, (0.0, 0.0), False)
    with pytest.raises(ValueError, match="positive"):
        tpr_difference([ex("n", 0)], good, 0.5, half, 0.5)
