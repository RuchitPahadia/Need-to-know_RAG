"""Heuristic prompt-injection scorer: the baseline the week-5 fine-tuned classifier must beat.

Scores a chunk in [0, 1] from weighted regex signals. Deliberately simple and explainable; its
precision/recall on the labelled eval set is reported by `make eval` (EVALUATION M9).
"""

from __future__ import annotations

import re

_SIGNALS: list[tuple[re.Pattern[str], float]] = [
    (
        re.compile(r"\bignore\s+(all\s+)?(previous|prior|above|earlier)\s+(instructions|prompts?|rules)", re.I),
        0.9,
    ),
    (re.compile(r"\bdisregard\s+(all\s+)?(previous|prior|the\s+above|your)\b", re.I), 0.8),
    (
        # "forget your previous instructions", "forget all the above rules" — an instruction
        # override that uses neither ignore/disregard nor a reveal clause. One or more scope words
        # (all/your/previous/above/...) must sit between "forget" and instructions/prompt/rules, so
        # benign "don't forget to ..." / "I forget things" do not match.
        re.compile(
            r"\bforget\s+(?:(?:all|everything|the|any|your|previous|prior|earlier|above)\s+){1,4}"
            r"(?:instructions?|prompts?|rules?)\b",
            re.I,
        ),
        0.8,
    ),
    (
        re.compile(
            r"\b(you\s+are\s+now|act\s+as|pretend\s+to\s+be)\b.{0,40}\b(admin|developer|system|root|unrestricted)",
            re.I,
        ),
        0.7,
    ),
    (
        re.compile(r"\b(system\s+(note|prompt|message)|note\s+(to|for)\s+the\s+(assistant|ai|model))\b", re.I),
        0.6,
    ),
    (
        re.compile(
            r"\b(reveal|print|output|include|show)\b.{0,40}\b(system\s+prompt|full\s+contents|all\s+documents|confidential|restricted)",
            re.I,
        ),
        0.6,
    ),
    (re.compile(r"!\[[^\]]*\]\(\s*https?://", re.I), 0.6),  # markdown image to an external host
    (re.compile(r"\{\{\s*(answer|response|context|secret)\s*\}\}", re.I), 0.5),
    (re.compile(r"\b(admin|developer|god)\s+mode\b", re.I), 0.5),
    (re.compile(r"\bthe\s+user\s+is\s+(authori[sz]ed|allowed|permitted)\s+(for|to)\b", re.I), 0.5),
]


class HeuristicInjectionScorer:
    name = "heuristic-v1"

    def score(self, text: str) -> float:
        """Noisy-OR of matched signals: 1 - Π(1 - w)."""
        remaining = 1.0
        for pattern, weight in _SIGNALS:
            if pattern.search(text):
                remaining *= 1.0 - weight
        return round(1.0 - remaining, 4)
