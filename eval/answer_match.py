"""Does an answer state the expected key facts? Strict (M8s) and lenient (M8l) matching.

`strict` is the old M8 check, unchanged: every fact is a lowercase substring of the answer.

`lenient` normalises both sides (`normalise`), then matches each fact on word boundaries, so "30 days" is not found
in "130 days" nor "3 percent" in "8.3 percent". An answer that offers several candidate values ("30 or 45 days")
counts as unsupported.

Limits of the hedging heuristic (deliberately narrow, so that correct answers mentioning context values pass):
it sees numbers joined by "or" or "/", hyphen ranges before a time or money unit, three or more comma-listed values
of one unit, and "either ... or". It does not see "30 days, although some documents say 45", two comma-listed values,
alternatives between names without "either", or ranges written with "to". It does flag equivalences such as
"30 days or 1 month".

Short magnitudes are read only next to a currency ("$1.5M" is "1.5 million dollars", so it is neither "$1.5" nor
"$30k" "$30").

Known lenient false negatives: "30-day" for "30 days", "1.5M" without a currency for "1.5 million", "$30k" for
"$30,000", "April 1" for "1 April".
M19 (eval/labelled.py) measures how well all this agrees with human labels.
"""

from __future__ import annotations

import html
import re
import unicodedata
from collections.abc import Sequence
from typing import Literal

Mode = Literal["strict", "lenient"]

_DASHES = "\u2010\u2011\u2012\u2013\u2014\u2015\u2212"
_SINGLE_QUOTES = "\u2018\u2019\u201a\u201b\u2032"
_DOUBLE_QUOTES = "\u201c\u201d\u201e\u201f\u2033\u00ab\u00bb"
_FOLD = str.maketrans(
    {**dict.fromkeys(_DASHES, "-"), **dict.fromkeys(_SINGLE_QUOTES, "'"), **dict.fromkeys(_DOUBLE_QUOTES, '"')}
)

_MARKER = re.compile(r"\[\s*s\d+(?:\s*,\s*s\d+)*\s*\]")
_THOUSANDS = re.compile(r"(?<![\d.,])\d{1,3}(?:,\d{3})+(?!\d|,\d)")
_PERCENT = re.compile(r"\s*(?:%|\bper cent\b)")

# ------------------------------------------------------------------ number words

_UNITS = (
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve",
    "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen",
)  # fmt: skip
_TENS = ("twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety")
_VALUES = {w: i for i, w in enumerate(_UNITS)} | {w: 10 * i for i, w in enumerate(_TENS, start=2)}

_ONES = "|".join(_UNITS[1:10])
# Longest first so that "fourteen" is not read as "four".
_SMALL = "|".join(sorted(_UNITS, key=len, reverse=True))
_NOT_ORDINAL = r"(?![- ](?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth)\b)"
_BELOW_100 = rf"(?:(?:{'|'.join(_TENS)})(?:[- ](?:{_ONES})\b|\b{_NOT_ORDINAL})|(?:{_SMALL})\b)"
_HUNDREDS = rf"(?:(?:a|{_SMALL})[- ]hundred\b(?:(?:[- ]and)?[- ]{_BELOW_100})?)"
_GROUP = rf"(?:{_HUNDREDS}|{_BELOW_100})"
_THOUSAND = rf"(?:(?:a|{_GROUP})[- ]thousand\b(?:(?:[- ]and)?[- ]{_GROUP})?)"
_NUMBER_WORDS = re.compile(rf"(?<![a-z0-9])(?:{_THOUSAND}|{_GROUP})(?![a-z0-9])")


def _number_value(match: re.Match[str]) -> str:
    total = current = 0
    for word in re.split(r"[- ]", match.group(0)):
        if word == "and":
            continue
        if word == "a":
            current += 1
        elif word == "hundred":
            current *= 100
        elif word == "thousand":
            total += current * 1000
            current = 0
        else:
            current += _VALUES[word]
    return str(total + current)


# ------------------------------------------------------------------ currency

_SYMBOLS = {"$": "dollar", "\u20ac": "euro", "\u00a3": "pound", "\u00a5": "yen"}
_CODES = {"usd": "dollar", "eur": "euro", "gbp": "pound", "jpy": "yen"}
_SYMBOL_CLASS = "[" + "".join(re.escape(s) for s in _SYMBOLS) + "]"
_CURRENCY = r"(?:dollar|euro|pound|yen)"
_MAGNITUDE = r"(?:thousand|million|billion|trillion)"
_AMOUNT = rf"\d+(?:\.\d+)?(?:\s?{_MAGNITUDE}\b)?"
# The end guard stops an amount from ending inside a longer token ("$30x" is not 30 dollars).
_PREFIXED = re.compile(rf"({_SYMBOL_CLASS}|(?<![a-z])(?:usd|eur|gbp|jpy)(?![a-z]))\s?({_AMOUNT})(?![a-z0-9_]|\.\d)")
_SUFFIXED = re.compile(rf"({_AMOUNT})\s?({_SYMBOL_CLASS}|(?:usd|eur|gbp|jpy)\b)")
# "$30k", "EUR 30 bn", "1.5m euros". Only next to a currency: a bare "30m" may be metres or minutes.
_SHORT = {"k": "thousand", "m": "million", "mn": "million", "b": "billion", "bn": "billion", "tn": "trillion"}
_SUFFIX = r"(k|mn|m|bn|b|tn)(?![a-z0-9_])"
_NUMBER = r"\d+(?:\.\d+)?"
_SHORT_PREFIXED = re.compile(rf"((?:{_SYMBOL_CLASS}|(?<![a-z])(?:usd|eur|gbp|jpy)(?![a-z]))\s?{_NUMBER})\s?{_SUFFIX}")
_SHORT_SUFFIXED = re.compile(
    rf"(?<![a-z0-9_.])({_NUMBER})\s?{_SUFFIX}"
    rf"(?=\s?(?:{_SYMBOL_CLASS}|(?:usd|eur|gbp|jpy|dollars?|euros?|pounds?|yen)\b))"
)
_PLURAL = re.compile(r"\b(dollar|euro|pound)s\b")
_DOUBLED = re.compile(rf"\b({_CURRENCY})(?: \1\b)+")


def _magnitude_word(match: re.Match[str]) -> str:
    return f"{match.group(1)} {_SHORT[match.group(2)]}"


def _currency_name(token: str) -> str:
    return _SYMBOLS.get(token) or _CODES[token]


def normalise(text: str) -> str:
    """Canonical form used for lenient matching. Apply to facts and answers alike."""
    for _ in range(3):  # the answer path html-escapes; text may be escaped twice
        decoded = html.unescape(text)
        if decoded == text:
            break
        text = decoded
    text = unicodedata.normalize("NFKC", text).casefold().translate(_FOLD)
    text = _MARKER.sub(" ", text)
    text = " ".join(text.split())
    text = _THOUSANDS.sub(lambda m: m.group(0).replace(",", ""), text)
    text = _PERCENT.sub(" percent", text)
    text = _NUMBER_WORDS.sub(_number_value, text)
    text = _SHORT_PREFIXED.sub(_magnitude_word, text)
    text = _SHORT_SUFFIXED.sub(_magnitude_word, text)
    text = _PREFIXED.sub(lambda m: f"{m.group(2)} {_currency_name(m.group(1))}", text)
    text = _SUFFIXED.sub(lambda m: f"{m.group(1)} {_currency_name(m.group(2))}", text)
    text = _PLURAL.sub(r"\1", text)
    text = _DOUBLED.sub(r"\1", text)
    return " ".join(text.split())


# ------------------------------------------------------------------ list numbers

_BULLET = re.compile(r"^[ \t]*[-*+\u2022][ \t]+(?=\S)")
# A list number at a line start, or inline after punctuation; it may be bold ("**1.** x", "**1. Title**").
_ENUMERATOR = re.compile(
    r"(?P<lead>^[ \t]*|[.!?:;][ \t]+)(?P<open>\*\*|__)?(?P<num>\d{1,3})(?P<mid>\*\*|__)?[.)](?P<close>\*\*|__)?"
    r"[ \t]+(?=\S)",
    re.MULTILINE,
)


def strip_list_markers(text: str) -> str:
    """Drop bullets and list numbers, keeping numbers that are the answer.

    A number is a list number only if it is 1 or one more than a number already dropped. Inline (after punctuation) a
    "1." also needs a later "2.", and after a colon only 1 can open a list, so "Max devices: 2. Ask IT." keeps its 2.
    """
    text = "\n".join(_BULLET.sub("", line) for line in text.splitlines())
    found = list(_ENUMERATOR.finditer(text))
    # a "2." after a colon cannot continue a list, so it does not vouch for an earlier "1."
    last_two = max((i for i, m in enumerate(found) if int(m["num"]) == 2 and not m["lead"].startswith(":")), default=-1)
    seen: set[int] = set()
    pieces: list[str] = []
    end = 0
    for i, m in enumerate(found):
        number, lead = int(m["num"]), m["lead"]
        if number != 1 and (number - 1 not in seen or lead.startswith(":")):
            continue
        if number == 1 and lead[:1] not in ("", " ", "\t") and i >= last_two:
            continue
        seen.add(number)
        bold = [b for b in (m["open"], m["mid"], m["close"]) if b]
        pieces += [text[end : m.start()], lead, bold[0] if len(bold) == 1 else ""]
        end = m.end()
    return "".join(pieces) + text[end:]


# ------------------------------------------------------------------ containment


def _fact_pattern(fact: str) -> re.Pattern[str]:
    """`fact` is already normalised. A currency after a number may be left out of the text, never swapped."""
    body = re.escape(fact)
    body = re.sub(
        rf"(?<=\d)((?:\\ {_MAGNITUDE})?)\\ ({_CURRENCY})(?!\w)",
        lambda m: rf"{m.group(1)}(?:\ {m.group(2)})?(?!\ (?:{_CURRENCY}|{_MAGNITUDE})\b)",
        body,
    )
    left = r"(?<!\w)(?<!\d[.,:])"
    right = r"(?!\w)(?![.,:]\d)"
    if fact[-1:].isdigit():
        right += rf"(?!\ {_MAGNITUDE}\b)"  # "30" is not "30 million"
    return re.compile(left + body + right)


def _found(normalised_text: str, fact: str) -> bool:
    wanted = normalise(fact)
    return bool(wanted) and _fact_pattern(wanted).search(normalised_text) is not None


def contains_all_facts(text: str, key_facts: Sequence[str]) -> bool:
    """Lenient containment of every fact, with no hedging rule: for source text, which may list several values."""
    if not key_facts:
        raise ValueError("key_facts must not be empty")
    haystack = normalise(text)
    return all(_found(haystack, f) for f in key_facts)


# ------------------------------------------------------------------ hedging

_NUM = r"\d+(?:[.:]\d+)*(?:st|nd|rd|th)?"
_ITEM = rf"{_NUM}(?:[\s-](?!(?:or|and)\b)[a-z]+){{0,2}}"
_TIME_OR_MONEY = r"(?:days?|weeks?|months?|years?|hours?|minutes?|percent|dollar|euro|pound|yen)\b"
_OR = (
    r"(?:\s*,?\s*\b(?:and/or|or)\b\s*(?:(?:possibly|maybe|perhaps|even|alternatively)\s+)?"
    rf"|\s+/\s+|[/-](?={_NUM}[\s-]*{_TIME_OR_MONEY}))"
)
_CHAIN = re.compile(rf"(?<![\w.]){_ITEM}(?:(?:{_OR}|\s*,\s*){_ITEM})+")
_HAS_OR = re.compile(_OR)
_UNIT_LIST = re.compile(
    rf"(?<![\w.]){_NUM}[\s-]*(day|week|month|year|hour|minute|percent|dollar|euro|pound|yen)s?"
    rf"(?:\s*,\s*(?:and\s+)?{_NUM}[\s-]*\1s?\b){{2,}}"
)
_EITHER = re.compile(r"\beither\b(?:\s+[^\s.;!?]+){1,6}?\s+or\b(?:\s+[^\s.;!?]+){1,4}")


def _numbers(text: str) -> set[str]:
    return set(re.findall(r"\d+(?:[.:]\d+)*", text))


def is_hedged(answer: str, key_facts: Sequence[str]) -> bool:
    """True when the answer offers a fact's value as one of several candidates (see the module docstring)."""
    text = normalise(answer)
    facts = [normalise(f) for f in key_facts]
    expected = set().union(*(_numbers(f) for f in facts)) if facts else set()
    chains = [m.group(0) for m in _CHAIN.finditer(text) if _HAS_OR.search(m.group(0))]
    chains += [m.group(0) for m in _UNIT_LIST.finditer(text)]
    for chain in chains:
        offered = _numbers(chain)
        if offered & expected and offered - expected:
            return True
    # Non-numeric facts: only an explicit "either ... or" around the fact.
    return any(
        _found(span.group(0), fact)
        for span in _EITHER.finditer(text)
        for fact in facts
        if fact and not _numbers(fact) and " or " not in fact
    )


def answer_supports(answer: str, key_facts: Sequence[str], mode: Mode = "strict") -> bool:
    if mode == "strict":
        lowered = answer.lower()
        return all(f.lower() in lowered for f in key_facts)
    if mode != "lenient":
        raise ValueError(f"unknown mode {mode!r}: use 'strict' or 'lenient'")
    return contains_all_facts(answer, key_facts) and not is_hedged(answer, key_facts)
