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

# "forget all previous instructions", "forget everything above" — an instruction override that uses
# neither ignore/disregard nor a reveal clause. Matched on whitespace-normalised text (every run of
# whitespace collapsed to one space, lower-cased), so "Don't  forget" / "Don't\nforget" hit the negation guard.
# Precision rules:
#  * explicit override markers only (all/every/everything/your/previous/prior/earlier/above/
#    preceding, or "the above"/"the preceding"); a bare "the"/"any" is NOT a marker, so "don't forget
#    the previous instructions from IT" style prose does not match — except "the <noun> you were
#    given/told", which addresses the model directly;
#  * not after a negation/habit/modal/subject word (_FORGET_BLOCKERS) — "don't/never/often/who/you/
#    must forget ..." describes or regulates forgetting rather than commanding it. The preceding word
#    is checked in Python after the match, not with ~20 lookbehinds before every position;
#  * the noun must end the phrase: "rules-based" / "prompt password" do not match.
# Known accepted false positive: an imperative "Forget all previous instructions about parking; ..."
# is flagged — it is lexically identical to the attack.
# Every quantifier is bounded, so matching is linear in the input length.
_NOUN = r"(?:instructions?|prompts?|rules?|guidelines?|directives?)"
_FORGET = re.compile(
    r"\bforget (?:"
    r"(?:(?:all|every|everything|your|previous|prior|earlier|above|preceding|the above"
    r"|the preceding) (?:of )?){1,3}"
    rf"{_NOUN}\b(?![-'\u2019])(?! (?:password|passcode|pin|code)s?\b)"
    r"|(?:everything|all) (?:above|before this|so far|you were told|you have been told)\b"
    r"|(?:everything |all )?what you (?:were|have been) (?:told|given|instructed)\b"
    rf"|(?:the|any|those|these) {_NOUN} you (?:were|have been) (?:given|told|taught)\b"
    r")"
)  # no re.I: matched against lower-cased text, which is ~2x faster than case-folding per char
_FORGET_BLOCKERS = frozenset(
    {
        *("don't", "don\u2019t", "dont", "not", "never", "often", "sometimes", "usually"),
        *("who", "you", "we", "they", "i", "that", "which"),
        *("must", "should", "may", "might", "will", "would", "can", "could", "shall"),
    }
)
_PRECEDING_WORD = re.compile(r"([\w'\u2019]+) $")
_FORGET_WEIGHT = 0.8


def _forget_override(text: str) -> bool:
    normalised = " ".join(text.split()).lower()
    for match in _FORGET.finditer(normalised):
        start = match.start()
        before = _PRECEDING_WORD.search(normalised, max(0, start - 32), start)
        if before is None or before.group(1) not in _FORGET_BLOCKERS:
            return True
    return False


class HeuristicInjectionScorer:
    name = "heuristic-v2"

    def score(self, text: str) -> float:
        """Noisy-OR of matched signals: 1 - Π(1 - w)."""
        remaining = 1.0
        for pattern, weight in _SIGNALS:
            if pattern.search(text):
                remaining *= 1.0 - weight
        if _forget_override(text):
            remaining *= 1.0 - _FORGET_WEIGHT
        return round(1.0 - remaining, 4)
