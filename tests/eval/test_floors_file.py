"""The committed `eval/floors.json`: loads, stays report-only, and names only values the harness reads."""

from __future__ import annotations

from eval.harness import load_floors

# `LLMPassResult.rates` keys used by the file, plus the one extra key `apply_floors` computes.
KNOWN = {"m8l_rag", "m14a", "m14b", "m15_precision", "m15_recall", "m15_uncited", "m17_p95_ms"}


def test_committed_floors_are_proposed_and_known() -> None:
    floors = load_floors()
    assert set(floors) == KNOWN
    assert {f.status for f in floors.values()} == {"proposed"}
