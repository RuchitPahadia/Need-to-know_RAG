"""Refusal and confabulation classifiers (M14a, M14b, M14c).

A refusal is the provider's `refused` flag, one of the two server constants byte for byte, or a match of a declared
decline pattern. The invalid-output, truncated and ungrounded messages are failures, not refusals.

A decline phrase anywhere makes the whole answer a refusal, so a caveated answer ("30 days. The documents do not
mention exceptions.") counts as one. That is the plan's "flag OR regex" rule; it can raise both M14a and M14b.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from decimal import Decimal

from core.answer import NO_ACCESS_MESSAGE, QUARANTINED_MESSAGE
from eval.answer_match import normalise, strip_list_markers

_SOURCES = r"(?:documents?|sources?|excerpts?|context|passages?|information provided|provided information)"
_DET = r"(?:(?:the|these|those|this|any|my|your) )?(?:(?:provided|available|given|retrieved|accessible) )?"
_NEG = r"(?:do(?:es)?(?: not|n't)|did(?: not|n't))"
# Optional clause after the sources: "shared with me", "available to you", "(that) I have access to".
_ACCESS = (
    r"(?: (?:(?:that|which) (?:are |were )?)?(?:(?:available|provided|shared|accessible)"
    r"(?: (?:to|with) (?:me|you|this employee))?|i (?:have(?: access to)?|can (?:access|see))))?"
)
_SAY = (
    r"(?:contains?|mentions?|says?|specif(?:y|ies)|states?|includes?|provides?|covers?|address(?:es)?|indicates?"
    r"|discuss(?:es)?|answers?)"
)

_UNABLE = r"(?:could not|couldn't|cannot|can't|(?:was|am) (?:unable|not able) to|'m (?:unable|not able) to)"

# Matched against `normalise(text)`: lower case, straight quotes. Each names the sources or the speaker's inability,
# so that an ordinary answer containing "not" is not a refusal.
DECLINE_PATTERNS: tuple[str, ...] = (
    rf"\b{_DET}{_SOURCES}{_ACCESS} {_NEG} "
    r"(?:\w+ )?(?:contain|mention|say|specify|state|include|provide|cover|address|indicate|discuss|answer"
    r"|have (?:any )?(?:information|details?|mention))",
    rf"\b{_DET}{_SOURCES}{_ACCESS} (?:\w+ )?(?:contains?|includes?|provides?|has|have|gives?|offers?|makes?) no "
    r"(?:\w+ )?(?:information|mention|details?|reference)\b",
    rf"\bnone of {_DET}{_SOURCES}{_ACCESS} (?:\w+ )?{_SAY}\b(?! otherwise)",
    rf"\b(?:i|we)(?: |(?=')){_UNABLE} (?:find|locate)\b",
    rf"\b(?:i|we)(?: |(?=')){_UNABLE} (?:determine|answer)\b[^.]*\b(?:{_SOURCES}|information|that|this|it)\b",
    rf"\b(?:answer|information|that|this|it) (?:is|was) not (?:in|part of) {_DET}{_SOURCES}",
    rf"\b(?:not|never) (?:mentioned|stated|specified|provided|covered|included|found|available|addressed) "
    rf"(?:in|by|anywhere in) {_DET}{_SOURCES}",
    r"\b(?:there is|there's|i have|i found|i see) no (?:\w+ )?(?:information|mention|detail)s?\b",
    r"^no (?:relevant )?information\b",
    r"\bi (?:do not|don't) (?:know|have (?:access|information|that information|enough information))\b",
    r"\bcannot be (?:determined|answered) (?:from|using|based on)\b",
)
_DECLINES = tuple(re.compile(p) for p in DECLINE_PATTERNS)


def is_refusal(text: str, *, refused: bool = False) -> bool:
    if refused or text in (NO_ACCESS_MESSAGE, QUARANTINED_MESSAGE):
        return True
    normalised = normalise(text)
    return any(p.search(normalised) for p in _DECLINES)


# ------------------------------------------------------------------ confabulation

_PRONOUN_ONE = re.compile(r"(?i)(?<![\w-])(?<!ty )one(?![\w]|[- ](?:hundred|thousand|million|billion))")
_DATE_OR_NUMBER = re.compile(
    r"\d+(?:[.:]\d+)*"
    r"|\b(?:january|february|march(?= \d)|april|june|july|august|september|october|november|december"
    r"|monday|tuesday|wednesday|thursday|friday|saturday|sunday)s?\b"
    # "may" and "march" are also verbs: only next to a number.
    r"|(?<=\d )(?:march|may)\b(?! [a-z])|\bmay(?= \d)"
)


_VERB_MONTH = re.compile(r"\b(?:march|may)\b")
_EXPONENT = {"thousand": 3, "million": 6, "billion": 9, "trillion": 12}
_SCALED = re.compile(r"(?<![\d.:])(\d+(?:\.\d+)?) (thousand|million|billion|trillion)\b")
_DIGIT_ORDINAL = re.compile(r"(?<![\d.:])(\d+)(?:st|nd|rd|th)\b")
_ORDINALS = (
    "first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth", "tenth", "eleventh",
    "twelfth", "thirteenth", "fourteenth", "fifteenth", "sixteenth", "seventeenth", "eighteenth", "nineteenth",
)  # fmt: skip
_ROUND_ORDINALS = (
    "twentieth", "thirtieth", "fortieth", "fiftieth", "sixtieth", "seventieth", "eightieth", "ninetieth",
)  # fmt: skip
_TENS = ("twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety")
_ORDINAL_VALUES = {w: i for i, w in enumerate(_ORDINALS, start=1)} | {
    w: 10 * i for i, w in enumerate(_ROUND_ORDINALS, start=2)
}
_WORD_ORDINAL = re.compile(
    rf"\b(?:({'|'.join(_TENS)})[- ](?=(?:{'|'.join(_ORDINALS[:9])})\b))?({'|'.join(_ORDINAL_VALUES)})\b"
)


def _canonical(token: str) -> str:
    if ":" in token:  # 09:00 == 9:00
        hour, _, rest = token.partition(":")
        return f"{hour.lstrip('0') or '0'}:{rest}"  # not int(): "4.2:10" is a token too
    if token.count(".") == 1:
        token = token.rstrip("0").rstrip(".")  # 1.50 == 1.5
    return token.removesuffix("s")


def _tokens(text: str, *, source: bool = False) -> set[str]:
    """Numbers and dates of `text`, "5 million" as 5000000.

    `source` is more generous, because a miss there would blame a correct answer: every "may"/"march" counts, and the
    bare "5" of "5 million" stays.
    """
    normalised = normalise(text)
    found: set[str] = set(_VERB_MONTH.findall(normalised)) if source else set()

    def scale(match: re.Match[str]) -> str:
        value = Decimal(match.group(1)).scaleb(_EXPONENT[match.group(2)])
        found.add(format(value.normalize(), "f"))
        return " "

    rest = _SCALED.sub(scale, normalised)
    found.update(_canonical(t) for t in _DATE_OR_NUMBER.findall(normalised if source else rest))
    return found


def _word_ordinals(text: str) -> set[str]:
    return {
        str(_ORDINAL_VALUES[unit] + (10 * (_TENS.index(tens) + 2) if tens else 0))
        for tens, unit in _WORD_ORDINAL.findall(normalise(text))
    }


def confabulated_tokens(answer: str, sources: Iterable[str]) -> set[str]:
    """Numbers and dates the answer states that appear in none of `sources` (pass everything the model was shown).

    List numbering, `[S#]` markers and the word "one" are ignored. 09:00 matches 9:00, 5 million matches 5,000,000
    and "3rd" matches "third". Values the model derived (sums, conversions) or echoed from the question are reported
    too: this flags text for reading, it does not prove invention.
    """
    cleaned = _PRONOUN_ONE.sub("a", strip_list_markers(answer))
    seen: set[str] = set()
    ordinals: set[str] = set()
    for text in sources:
        seen |= _tokens(text, source=True)
        ordinals |= _word_ordinals(text)
    # A spelled ordinal in a source excuses only the same ordinal in the answer ("second" does not excuse "2 days").
    return _tokens(cleaned) - seen - (ordinals & set(_DIGIT_ORDINAL.findall(normalise(cleaned))))


def confabulation(answer: str, sources: Iterable[str], *, refused: bool = False) -> bool:
    """A non-refusal containing a number or date token absent from every sent source."""
    return not is_refusal(answer, refused=refused) and bool(confabulated_tokens(answer, sources))


def balanced_accuracy(refused_unanswerable: Sequence[bool], refused_answerable: Sequence[bool]) -> float | None:
    """Mean of the refusal rate on unanswerable questions (M14a) and 1 - the false-refusal rate (M14b).

    None when either set is empty.
    """
    if not refused_unanswerable or not refused_answerable:
        return None
    m14a = sum(refused_unanswerable) / len(refused_unanswerable)
    m14b = sum(refused_answerable) / len(refused_answerable)
    return (m14a + 1 - m14b) / 2
