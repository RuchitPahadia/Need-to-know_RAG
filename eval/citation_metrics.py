"""Citation metrics (M15). A sent source is relevant iff its text, as sent, contains all the question's key facts.

Each answer falls in one category: cited, uncited, refused, invalid_output or truncated. Precision and recall are
pooled over the `cited` category only; the others are rates of their own. "Cited" is what the model cited, before
validation: a handle that was never issued stays in the precision denominator (and is also counted in the
hallucinated-handle rate). As in the answer path, `[S#]` markers in the text are used when no structured citation is
a sent handle.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from eval.answer_match import contains_all_facts
from eval.refusal import is_refusal

HANDLE_MARKER = re.compile(r"\[(S\d+)\]")  # same as core.answer (a test keeps them equal)


@dataclass(frozen=True)
class CitationCase:
    key_facts: tuple[str, ...]
    sent: Mapping[str, str]  # issued handle -> chunk text exactly as sent to the model
    cited: tuple[str, ...]  # DraftAnswer.cited_handles, before validation
    answer: str = ""  # DraftAnswer.text
    refused: bool = False  # DraftAnswer.refused
    outcome: str = "ok"  # DraftAnswer.outcome


@dataclass(frozen=True)
class CaseResult:
    category: str  # cited | uncited | refused | invalid_output | truncated
    handles: int  # distinct handles cited, issued or not
    hallucinated: int  # of those, never issued
    relevant_sent: int
    relevant_cited: int


@dataclass(frozen=True)
class CitationSummary:
    n: int
    precision: float | None  # relevant cited / cited, over `cited` answers
    recall: float | None  # relevant cited / relevant sent, over `cited` answers
    relevant_source_sent: float | None  # retrieval cap: questions with at least one relevant source sent
    uncited_rate: float | None
    refused_rate: float | None
    invalid_output_rate: float | None
    truncated_rate: float | None
    hallucinated_handle_rate: float | None  # over all distinct handles cited
    cases: tuple[CaseResult, ...]  # per question, for paired or cluster bootstrap


def score_case(case: CitationCase) -> CaseResult:
    relevant = {h for h, text in case.sent.items() if contains_all_facts(text, case.key_facts)}
    handles = list(dict.fromkeys(case.cited))
    if case.refused or case.outcome == "refused":
        category = "refused"
    elif case.outcome in ("invalid_output", "truncated"):
        category = case.outcome
    elif is_refusal(case.answer):
        category = "refused"
    else:
        if not any(h in case.sent for h in handles):
            handles = list(dict.fromkeys([*handles, *HANDLE_MARKER.findall(case.answer)]))
        category = "cited" if handles else "uncited"
    return CaseResult(
        category=category,
        handles=len(handles),
        hallucinated=sum(1 for h in handles if h not in case.sent),
        relevant_sent=len(relevant),
        relevant_cited=sum(1 for h in handles if h in relevant),
    )


def _ratio(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def summarise(cases: Sequence[CitationCase]) -> CitationSummary:
    results = tuple(score_case(c) for c in cases)
    n = len(results)
    cited = [r for r in results if r.category == "cited"]
    relevant_cited = sum(r.relevant_cited for r in cited)

    def rate(category: str) -> float | None:
        return _ratio(sum(1 for r in results if r.category == category), n)

    return CitationSummary(
        n=n,
        precision=_ratio(relevant_cited, sum(r.handles for r in cited)),
        recall=_ratio(relevant_cited, sum(r.relevant_sent for r in cited)),
        relevant_source_sent=_ratio(sum(1 for r in results if r.relevant_sent), n),
        uncited_rate=rate("uncited"),
        refused_rate=rate("refused"),
        invalid_output_rate=rate("invalid_output"),
        truncated_rate=rate("truncated"),
        hallucinated_handle_rate=_ratio(sum(r.hallucinated for r in results), sum(r.handles for r in results)),
        cases=results,
    )
