"""Small statistics for the eval report: Wilson intervals, bootstrap of a difference, Cohen's kappa."""

from __future__ import annotations

import math
from collections.abc import Hashable, Sequence
from dataclasses import dataclass

import numpy as np

Z95 = 1.959963984540054


def wilson_ci(successes: int, n: int, z: float = Z95) -> tuple[float, float]:
    """Wilson score interval for a proportion. With no trials nothing is known: (0.0, 1.0)."""
    if n < 0 or not 0 <= successes <= n:
        raise ValueError("need 0 <= successes <= n")
    if n == 0:
        return (0.0, 1.0)
    p = successes / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


@dataclass(frozen=True)
class BootstrapResult:
    diff: float  # mean(a) - mean(b)
    low: float
    high: float


def bootstrap_diff(
    a: Sequence[float],
    b: Sequence[float],
    *,
    clusters: Sequence[Hashable] | None = None,
    n_resamples: int = 10_000,
    seed: int = 0,
    confidence: float = 0.95,
) -> BootstrapResult:
    """Percentile bootstrap CI of mean(a) - mean(b) for paired items (a[i] and b[i] are the same item).

    With `clusters` (one label per item, e.g. a document or question repeated across personas) whole clusters are
    resampled, which is the honest interval when items within a cluster are correlated.
    """
    if len(a) != len(b) or not a:
        raise ValueError("a and b must be non-empty and the same length")
    if clusters is not None and len(clusters) != len(a):
        raise ValueError("clusters must have one label per item")
    if n_resamples < 1 or not 0 < confidence < 1:
        raise ValueError("need n_resamples >= 1 and 0 < confidence < 1")
    diffs = np.asarray(a, dtype=float) - np.asarray(b, dtype=float)
    # Plain paired resampling is the cluster case with one item per cluster.
    labels: Sequence[Hashable] = clusters if clusters is not None else range(len(a))
    index: dict[Hashable, int] = {}
    member = np.asarray([index.setdefault(label, len(index)) for label in labels], dtype=np.intp)
    sums = np.bincount(member, weights=diffs)
    sizes = np.bincount(member).astype(float)
    picks = np.random.default_rng(seed).integers(0, len(index), size=(n_resamples, len(index)))
    samples = sums[picks].sum(axis=1) / sizes[picks].sum(axis=1)
    tail = (1 - confidence) / 2
    low, high = np.quantile(samples, [tail, 1 - tail])
    return BootstrapResult(float(diffs.mean()), float(low), float(high))


def cohen_kappa(a: Sequence[Hashable], b: Sequence[Hashable]) -> float | None:
    """Agreement beyond chance between two raters. None when undefined (both used one and the same label)."""
    if len(a) != len(b) or not a:
        raise ValueError("a and b must be non-empty and the same length")
    n = len(a)
    observed = sum(1 for x, y in zip(a, b, strict=True) if x == y) / n
    expected = sum((list(a).count(k) / n) * (list(b).count(k) / n) for k in set(a) | set(b))
    if math.isclose(expected, 1.0):
        return None
    return (observed - expected) / (1 - expected)
