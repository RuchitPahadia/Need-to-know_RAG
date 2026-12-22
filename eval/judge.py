"""Optional answer judges. `none` and `fake` are offline; a network judge (P3-S) registers its own factory.

`JUDGES` maps a name to a zero-argument factory, so a judge's imports and configuration happen only when it is
built. The CLI takes its choices from this mapping.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

from eval.answer_match import answer_supports


@dataclass(frozen=True)
class Verdict:
    supported: bool | None  # None: not judged
    rationale: str = ""  # free model text: keep it out of JSON reports


class Judge(Protocol):
    name: str

    async def judge(self, question: str, answer: str, key_facts: Sequence[str], sources: Sequence[str]) -> Verdict: ...


class NoopJudge:
    name = "none"

    async def judge(self, question: str, answer: str, key_facts: Sequence[str], sources: Sequence[str]) -> Verdict:
        return Verdict(None)


class FakeJudge:
    """Deterministic stand-in for tests: the lenient matcher's verdict."""

    name = "fake"

    async def judge(self, question: str, answer: str, key_facts: Sequence[str], sources: Sequence[str]) -> Verdict:
        return Verdict(answer_supports(answer, key_facts, "lenient"), "fake judge: lenient match")


JUDGES: dict[str, Callable[[], Judge]] = {"none": NoopJudge, "fake": FakeJudge}


def build_judge(name: str) -> Judge:
    try:
        factory = JUDGES[name]
    except KeyError:
        raise ValueError(f"unknown judge {name!r}: choose from {', '.join(JUDGES)}") from None
    return factory()
