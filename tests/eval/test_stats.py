import pytest
from sklearn.metrics import cohen_kappa_score

from eval.stats import bootstrap_diff, cohen_kappa, wilson_ci


@pytest.mark.parametrize(
    ("k", "n", "low", "high"),
    [(8, 10, 0.4902, 0.9433), (0, 10, 0.0, 0.2775), (10, 10, 0.7225, 1.0), (50, 100, 0.4038, 0.5962)],
)
def test_wilson_known_values(k: int, n: int, low: float, high: float) -> None:
    assert wilson_ci(k, n) == pytest.approx((low, high), abs=1e-4)


def test_wilson_edges() -> None:
    assert wilson_ci(0, 0) == (0.0, 1.0)
    for bad in [(1, 0), (-1, 5), (6, 5)]:
        with pytest.raises(ValueError, match="successes"):
            wilson_ci(*bad)


def test_bootstrap_paired_constant_difference_has_no_width() -> None:
    result = bootstrap_diff([1, 2, 3, 4], [0, 1, 2, 3], n_resamples=200)
    assert (result.diff, result.low, result.high) == (1.0, 1.0, 1.0)


def test_bootstrap_is_seeded_and_brackets_the_estimate() -> None:
    a = [1.0] * 20 + [0.0] * 10
    b = [0.0, 1.0] * 15
    first = bootstrap_diff(a, b, seed=3)
    assert first == bootstrap_diff(a, b, seed=3)
    assert first.diff == pytest.approx(2 / 3 - 0.5)
    assert first.low < first.diff < first.high


def test_cluster_bootstrap_is_wider_when_items_repeat() -> None:
    a = [1.0, 0.0, 1.0, 0.0, 1.0, 0.0, 1.0, 1.0]
    b = [0.0] * 8
    repeated_a = [x for x in a for _ in range(5)]
    repeated_b = [x for x in b for _ in range(5)]
    clusters = [i for i in range(8) for _ in range(5)]
    paired = bootstrap_diff(repeated_a, repeated_b)
    clustered = bootstrap_diff(repeated_a, repeated_b, clusters=clusters)
    assert clustered.diff == paired.diff == pytest.approx(0.625)
    assert clustered.high - clustered.low > paired.high - paired.low


def test_bootstrap_rejects_bad_input() -> None:
    with pytest.raises(ValueError, match="same length"):
        bootstrap_diff([1.0], [1.0, 2.0])
    with pytest.raises(ValueError, match="same length"):
        bootstrap_diff([], [])
    with pytest.raises(ValueError, match="clusters"):
        bootstrap_diff([1.0], [1.0], clusters=[1, 2])
    with pytest.raises(ValueError, match="confidence"):
        bootstrap_diff([1.0], [1.0], confidence=1.0)


def test_cohen_kappa_known_value() -> None:
    # 2x2 table yes/yes 20, yes/no 5, no/yes 10, no/no 15: po = 0.7, pe = 0.5.
    a = [True] * 25 + [False] * 25
    b = [True] * 20 + [False] * 5 + [True] * 10 + [False] * 15
    assert cohen_kappa(a, b) == pytest.approx(0.4)
    assert cohen_kappa(a, b) == pytest.approx(cohen_kappa_score(a, b))


def test_cohen_kappa_edges() -> None:
    assert cohen_kappa([True, False], [True, False]) == pytest.approx(1.0)
    assert cohen_kappa([True, True], [True, True]) is None
    with pytest.raises(ValueError, match="same length"):
        cohen_kappa([], [])
