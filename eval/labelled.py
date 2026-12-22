"""The owner-labelled answer set and M19: how well the matchers (and a judge) agree with a human.

`eval/labelled/answers.jsonl` is written by the project owner, never by an agent or a model (plan section 16).
Synthetic data only, about 40 lines, one JSON object per line:

    {"id": "a01", "question": "...", "answer": "...", "key_facts": ["27 days"], "supported": true}

`supported` is the human's verdict: does this answer correctly state the key facts? `question` is optional.
Without the file, M19 reports "n/a (no labelled set)".
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from eval.answer_match import answer_supports
from eval.stats import cohen_kappa

DEFAULT_PATH = Path(__file__).resolve().parent / "labelled" / "answers.jsonl"
NOT_AVAILABLE = "n/a (no labelled set)"

_REQUIRED = {"id", "answer", "key_facts", "supported"}
_ALLOWED = _REQUIRED | {"question"}


class LabelledSetError(ValueError):
    """Malformed labelled set. The message names the line and the problem, never the content."""


@dataclass(frozen=True)
class LabelledItem:
    id: str
    answer: str
    key_facts: tuple[str, ...]
    supported: bool
    question: str = ""


@dataclass(frozen=True)
class Agreement:
    precision: float | None  # None: nothing predicted supported
    recall: float | None  # None: nothing labelled supported
    kappa: float | None
    n: int


@dataclass(frozen=True)
class M19Result:
    status: str  # "ok" or NOT_AVAILABLE
    n: int = 0
    strict: Agreement | None = None
    lenient: Agreement | None = None
    judge_vs_lenient: Agreement | None = None  # the lenient verdict as the reference


def _parse(line: str, number: int) -> LabelledItem:
    def fail(problem: str) -> LabelledSetError:
        return LabelledSetError(f"line {number}: {problem}")

    try:
        data = json.loads(line)
    except json.JSONDecodeError:
        raise fail("not valid JSON") from None
    if not isinstance(data, dict) or not _REQUIRED <= data.keys() <= _ALLOWED:
        raise fail(f"need an object with keys {sorted(_REQUIRED)} (optional: question)")
    facts = data["key_facts"]
    if not isinstance(data["id"], str) or not data["id"]:
        raise fail("id must be a non-empty string")
    if not isinstance(data["answer"], str) or not isinstance(data.get("question", ""), str):
        raise fail("answer and question must be strings")
    if not isinstance(facts, list) or not facts or not all(isinstance(f, str) and f.strip() for f in facts):
        raise fail("key_facts must be a non-empty list of non-empty strings")
    if not isinstance(data["supported"], bool):
        raise fail("supported must be true or false")
    return LabelledItem(data["id"], data["answer"], tuple(facts), data["supported"], data.get("question", ""))


def load_labelled(path: Path = DEFAULT_PATH) -> list[LabelledItem] | None:
    """The items, or None when there is no file."""
    if not path.exists():
        return None
    items: list[LabelledItem] = []
    seen: set[str] = set()
    for number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), start=1):
        if not line.strip():
            continue
        item = _parse(line, number)
        if item.id in seen:
            raise LabelledSetError(f"line {number}: duplicate id")
        seen.add(item.id)
        items.append(item)
    return items


def agreement(predicted: Sequence[bool], truth: Sequence[bool]) -> Agreement:
    pairs = list(zip(predicted, truth, strict=True))
    true_positive = sum(1 for p, t in pairs if p and t)
    positives = sum(predicted)
    actual = sum(truth)
    return Agreement(
        precision=true_positive / positives if positives else None,
        recall=true_positive / actual if actual else None,
        kappa=cohen_kappa(list(predicted), list(truth)) if pairs else None,
        n=len(pairs),
    )


def evaluate_m19(items: Sequence[LabelledItem] | None, judged: Sequence[bool | None] | None = None) -> M19Result:
    """M19 over the labelled items. `judged` is one judge verdict per item (None where it did not judge)."""
    if not items:
        return M19Result(NOT_AVAILABLE)
    truth = [i.supported for i in items]
    strict = [answer_supports(i.answer, i.key_facts, "strict") for i in items]
    lenient = [answer_supports(i.answer, i.key_facts, "lenient") for i in items]
    judge_vs_lenient = None
    if judged is not None:
        both = [(j, m) for j, m in zip(judged, lenient, strict=True) if j is not None]
        if both:
            judge_vs_lenient = agreement([j for j, _ in both], [m for _, m in both])
    return M19Result("ok", len(items), agreement(strict, truth), agreement(lenient, truth), judge_vs_lenient)
