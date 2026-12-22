"""Refusal and confabulation classifiers (M14a, M14b, M14c).

A refusal is the provider's `refused` flag, one of the two server constants byte for byte, or a match of a declared
decline pattern. The invalid-output, truncated and ungrounded messages are failures, not refusals.

A decline phrase anywhere makes the whole answer a refusal, so a caveated answer ("30 days. The documents do not
mention exceptions.") counts as one. That is the plan's "flag OR regex" rule; it can raise both M14a and M14b.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence

from core.answer import NO_ACCESS_MESSAGE, QUARANTINED_MESSAGE
from eval.answer_match import normalise

_SOURCES = r"(?:documents?|sources?|excerpts?|context|passages?|information provided|provided information)"
_DET = r"(?:(?:the|these|those|this|any|my|your) )?(?:(?:provided|available|given|retrieved|accessible) )?"
_NEG = r"(?:do(?:es)?(?: not|n't)|did(?: not|n't))"

_UNABLE = r"(?:could not|couldn't|cannot|can't|(?:was|am) (?:unable|not able) to|'m (?:unable|not able) to)"

# Matched against `normalise(text)`: lower case, straight quotes. Each names the sources or the speaker's inability,
# so that an ordinary answer containing "not" is not a refusal.
DECLINE_PATTERNS: tuple[str, ...] = (
    rf"\b{_DET}{_SOURCES}(?: (?:available|provided)(?: to (?:me|you|this employee))?)? {_NEG} "
    r"(?:\w+ )?(?:contain|mention|say|specify|state|include|provide|cover|address|indicate|discuss|answer"
    r"|have (?:any )?(?:information|details?|mention))",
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

_LIST_NUMBER = re.compile(r"(?m)^[ \t]*\d{1,2}[.)](?=\s)")
_PRONOUN_ONE = re.compile(r"(?i)(?<![\w-])(?<!ty )one(?![\w]|[- ](?:hundred|thousand|million|billion))")
_DATE_OR_NUMBER = re.compile(
    r"\d+(?:[.:]\d+)*"
    r"|\b(?:january|february|march(?= \d)|april|june|july|august|september|october|november|december"
    r"|monday|tuesday|wednesday|thursday|friday|saturday|sunday)s?\b"
    # "may" and "march" are also verbs: only next to a number.
    r"|(?<=\d )(?:march|may)\b(?! [a-z])|\bmay(?= \d)"
)


_VERB_MONTH = re.compile(r"\b(?:march|may)\b")


def _tokens(text: str, *, any_month: bool = False) -> set[str]:
    """`any_month` also accepts every "may"/"march": used for sources, where a miss would blame a correct answer."""
    normalised = normalise(text)
    found: set[str] = set(_VERB_MONTH.findall(normalised)) if any_month else set()
    for token in _DATE_OR_NUMBER.findall(normalised):
        if "." in token and token.count(".") == 1 and ":" not in token:
            token = token.rstrip("0").rstrip(".")  # 1.50 == 1.5
        found.add(token.removesuffix("s"))
    return found


def confabulated_tokens(answer: str, sources: Iterable[str]) -> set[str]:
    """Numbers and dates the answer states that appear in none of `sources` (pass everything the model was shown).

    List numbering, `[S#]` markers and the word "one" are ignored. Values the model derived (sums, conversions) or
    echoed from the question are reported too: this flags text for reading, it does not prove invention.
    """
    cleaned = _PRONOUN_ONE.sub("a", _LIST_NUMBER.sub("", answer))
    seen: set[str] = set()
    for source in sources:
        seen |= _tokens(source, any_month=True)
    return _tokens(cleaned) - seen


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
