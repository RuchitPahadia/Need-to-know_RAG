import pytest

from core import answer as core_answer
from eval.citation_metrics import HANDLE_MARKER, CitationCase, score_case, summarise

FACTS = ("27 days",)
SENT = {"S1": "Leave is twenty-seven days.", "S2": "The cafeteria opens at 8.", "S3": "Annual leave: 27 days."}


def case(**kwargs: object) -> CitationCase:
    values: dict[str, object] = {"key_facts": FACTS, "sent": SENT, "cited": (), "answer": "27 days.", **kwargs}
    return CitationCase(**values)  # type: ignore[arg-type]


def test_precision_and_recall_on_a_hand_built_example() -> None:
    summary = summarise([case(cited=("S1", "S2", "S1"))])
    assert summary.precision == 0.5  # S1 relevant, S2 not; the duplicate counts once
    assert summary.recall == 0.5  # S3 was relevant too
    assert summary.relevant_source_sent == 1.0
    assert summary.hallucinated_handle_rate == 0.0


def test_unissued_handles_stay_in_precision_and_in_their_own_rate() -> None:
    summary = summarise([case(cited=("S1", "S9"))])
    assert summary.precision == 0.5
    assert summary.hallucinated_handle_rate == 0.5
    only_fake = score_case(case(cited=("S9",)))
    assert (only_fake.category, only_fake.hallucinated, only_fake.relevant_cited) == ("cited", 1, 0)


def test_text_markers_are_the_fallback_as_in_the_answer_path() -> None:
    assert score_case(case(answer="27 days [S3].")).relevant_cited == 1
    assert score_case(case(cited=("S2",), answer="27 days [S3].")).relevant_cited == 0
    assert HANDLE_MARKER.pattern == core_answer._HANDLE_MARKER.pattern


def test_other_categories_have_their_own_rows() -> None:
    cases = [
        case(cited=("S1",)),
        case(),  # uncited
        case(refused=True, answer="", outcome="refused"),
        case(answer="The documents do not mention it.", cited=("S2",)),  # declined in words
        case(answer="", outcome="invalid_output"),
        case(answer="27", outcome="truncated"),
        case(sent={"S1": "nothing relevant"}),
        case(sent={}, answer="x"),
    ]
    summary = summarise(cases)
    assert summary.n == 8
    assert summary.precision == 1.0
    assert summary.recall == 0.5
    assert summary.uncited_rate == 3 / 8
    assert summary.refused_rate == 2 / 8
    assert summary.invalid_output_rate == 1 / 8
    assert summary.truncated_rate == 1 / 8
    assert summary.relevant_source_sent == 6 / 8


def test_undefined_denominators_are_none() -> None:
    empty = summarise([])
    assert (empty.precision, empty.recall, empty.uncited_rate, empty.hallucinated_handle_rate) == (None,) * 4
    irrelevant = summarise([case(sent={"S1": "nothing"}, cited=("S1",))])
    assert (irrelevant.precision, irrelevant.recall) == (0.0, None)


def test_empty_key_facts_are_rejected() -> None:
    with pytest.raises(ValueError, match="key_facts"):
        score_case(case(key_facts=()))
