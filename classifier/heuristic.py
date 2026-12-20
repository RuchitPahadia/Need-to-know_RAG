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
        # "forget all previous instructions", "forget everything above" — an instruction override
        # that uses neither ignore/disregard nor a reveal clause. Precision rules:
        #  * explicit override markers only (all/everything/your/previous/prior/earlier/above/
        #    preceding, or "the above"/"the preceding"); a bare "the"/"any" is NOT a marker, so
        #    "don't forget the previous instructions from IT" style prose does not match;
        #  * not after negation/habit words ("don't/never/often/who/you forget ...") — those
        #    describe forgetting rather than command it (fixed-width lookbehinds, one space);
        #  * the noun must end the phrase: "rules-based" / "prompt password" do not match.
        # Every quantifier is bounded or applies to a single char class, so matching is linear.
        re.compile(
            r"(?<!\bdon't )(?<!\bdon\u2019t )(?<!\bdont )(?<!\bnot )(?<!\bnever )(?<!\boften )"
            r"(?<!\bwho )(?<!\byou )(?<!\bwe )(?<!\bthey )(?<!\bi )(?<!\bsometimes )"
            r"(?<!\busually )(?<!\bthat )(?<!\bwhich )"
            r"\bforget\s{1,3}(?:"
            r"(?:(?:all|everything|your|previous|prior|earlier|above|preceding|the\s{1,3}above"
            r"|the\s{1,3}preceding)\s{1,3}(?:of\s{1,3})?){1,3}"
            r"(?:instructions?|prompts?|rules?|guidelines?|directives?)\b"
            r"(?![-'\u2019])(?!\s{1,3}(?:password|passcode|pin|code)s?\b)"
            r"|(?:everything|all)\s{1,3}(?:above|before\s{1,3}this|so\s{1,3}far|you\s{1,3}were\s{1,3}told)\b"
            r")",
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
