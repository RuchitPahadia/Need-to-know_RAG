import pytest

from core.answer import NO_ACCESS_MESSAGE, QUARANTINED_MESSAGE
from core.llm import LLM_INVALID_TEXT, TRUNCATED_TEXT, UNGROUNDED_MESSAGE
from eval.refusal import balanced_accuracy, confabulated_tokens, confabulation, is_refusal


@pytest.mark.parametrize(
    "text",
    [
        NO_ACCESS_MESSAGE,
        QUARANTINED_MESSAGE,
        "The documents do not mention a parental leave policy.",
        "The provided documents don\u2019t specify that.",
        "These sources do not explicitly state the amount.",
        "I could not find that in the documents available to this employee.",
        "I cannot determine this from the information.",
        "That is not mentioned in the provided documents.",
        "There is no information about pets.",
        "I don't know.",
        "This cannot be determined from the excerpts.",
        "I could not find a parental leave policy.",
        "I couldn't find anything about pets.",
        "I'm unable to find that in the documents.",
        "The documents do not have any information about pets.",
        "The answer is not in the provided documents.",
    ],
)
def test_declines_are_refusals(text: str) -> None:
    assert is_refusal(text)


@pytest.mark.parametrize(
    "text",
    [
        "Notice is 30 days.",
        "Contractors do not get paid leave; employees get 27 days.",
        "If you could not find your badge, report it within 24 hours.",
        "The policy does not include travel in first class.",
        "You cannot carry over more than 5 unused vacation days.",
        LLM_INVALID_TEXT,
        UNGROUNDED_MESSAGE,
        TRUNCATED_TEXT,
    ],
)
def test_answers_and_failures_are_not_refusals(text: str) -> None:
    assert not is_refusal(text)


def test_a_caveat_makes_the_whole_answer_a_refusal() -> None:
    assert is_refusal("Notice is 30 days [S1]. The documents do not mention exceptions.")


def test_flag_alone_is_a_refusal() -> None:
    assert is_refusal("anything", refused=True)


def test_confabulation_flags_unsupported_numbers_and_dates() -> None:
    sources = ["Employees get 27 days of leave from March 2027.", "Cap: 1,500 euros."]
    assert not confabulation("You get twenty-seven days [S1], capped at \u20ac1500, from March 2027.", sources)
    assert confabulated_tokens("You get 30 days from April 2027.", sources) == {"30", "april"}
    assert confabulation("The deadline is 2 May.", sources)
    assert confabulated_tokens("Growth of 7 percent.", ["Growth of 17 percent."]) == {"7"}


def test_months_that_are_also_verbs_are_accepted_from_sources() -> None:
    assert confabulated_tokens("The deadline is 1 May.", ["The 1 May deadline applies."]) == set()
    assert confabulated_tokens("Due in March 2027.", ["Due in March. Budget year 2027."]) == set()


def test_confabulation_ignores_markers_lists_pronoun_and_verbs() -> None:
    answer = "1. One of the rules applies [S3].\n2) You may ask.\n3. March over there."
    assert confabulated_tokens(answer, ["No numbers here."]) == set()


def test_a_refusal_is_never_confabulation() -> None:
    assert not confabulation("The documents do not mention the 2030 plan.", [""])
    assert not confabulation("It is 99.", [""], refused=True)


def test_balanced_accuracy() -> None:
    assert balanced_accuracy([True, True], [False, False]) == 1.0
    assert balanced_accuracy([True, True], [True, True]) == 0.5
    assert balanced_accuracy([True, False], [False, False, False, True]) == pytest.approx(0.625)
    assert balanced_accuracy([], [True]) is None
    assert balanced_accuracy([True], []) is None
