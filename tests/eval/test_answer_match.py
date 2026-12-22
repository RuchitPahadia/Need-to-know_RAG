import pytest

from eval.answer_match import answer_supports, contains_all_facts, is_hedged, normalise
from eval.corpus import spec

EURO, POUND = "\u20ac", "\u00a3"


@pytest.mark.parametrize(
    ("answer", "fact"),
    [
        ("Notice is 130 days.", "30 days"),
        ("The network is down.", "two"),
        ("Growth was 8.3 percent.", "3 percent"),
        ("Rate is 0.30 per km.", "30"),
        ("The limit is 10:00.", "10"),
        ("Revenue of 1.1 million.", "1"),
        ("It costs 30 million.", "30"),
        ("Allow one hundred and thirty days.", "30 days"),
        ("Allow two hundred days.", "2 days"),
        ("The fee is $1,500.", "1,500 euros"),
        (f"The fee is {POUND}50.", "50 euros"),
        ("The fee is 1500 million euros.", "1,500 euros"),
        ("It is 2026-2027 \u2013 see finance-30days.", "30 days"),
        ("We meet on the twenty-fifth.", "20"),
        ("The budget is $30k.", "$30"),
        ("The budget is $30 k.", "30"),
        ("The budget is $30K.", "30 dollars"),
        ("Revenue was $1.5M.", "$1.5"),
        ("Revenue was $1.5x that.", "$1"),
        (f"Revenue was {EURO}30bn.", "30 euros"),
        ("Revenue was EUR30bn.", "30 euros"),
        ("Revenue was EUR 30 bn.", "30 euros"),
        ("Revenue was 30bn euros.", "30 euros"),
        ("Revenue was 30bn euros.", "30"),
    ],
)
def test_lenient_rejects_false_positives(answer: str, fact: str) -> None:
    assert not answer_supports(answer, [fact], "lenient")


@pytest.mark.parametrize(
    ("answer", "fact"),
    [
        ("The total was $187,450.", "187450"),
        ("The total was 187450.", "$187,450"),
        ("You get twenty-seven days of leave.", "27 days"),
        ("You get twenty seven days of leave.", "27 days"),
        ("You get 27 days of leave.", "twenty-seven days"),
        ("R&amp;D spends &quot;14%&quot; on it.", "14 percent"),
        ("R&amp;amp;D: 14 per cent.", "14 percent"),
        ("The cap is \u20ac1,500.", "1,500 euros"),
        ("The cap is EUR 1500.", "1,500 euros"),
        (f"Mileage is {EURO}0.30 per kilometre.", "0.30 euros per kilometre"),
        (f"Revenue was {EURO}1.1 million.", "1.1 million"),
        ("Revenue was three million.", "3 million"),
        ("Fifteen hundred is not it, one thousand five hundred euros is.", "1,500 euros"),
        ("Retention lasts 2028.", "2028"),
        ("Use the Report\u00a0 Button [S1].", "Report button"),
        ("Do a call\u2013back first.", "call-back"),
        ("Hardware tokens\nare required.", "hardware tokens"),
        ("Notice is 30 days [S2].", "30 days"),
        ("Days are Tuesday and Thursday.", "Tuesday and Thursday"),
        ("Core hours run 10:00 to 15:00.", "10:00 to 15:00"),
        ("Revenue was $1.5M.", "1.5 million"),
        ("Revenue was $1.5M.", "$1.5 million"),
        ("Revenue was EUR30bn.", "30 billion euros"),
        ("The cap is EUR1500.", "1,500 euros"),
        ("The budget is $30k.", "$30k"),
    ],
)
def test_lenient_accepts_equivalent_forms(answer: str, fact: str) -> None:
    assert answer_supports(answer, [fact], "lenient")


@pytest.mark.parametrize(
    ("answer", "fact"),
    [
        ("It is 30 or 45 days.", "30 days"),
        ("It is 30 days or 45 days.", "30 days"),
        ("It is 30, 45, or 60 days.", "45 days"),
        ("It is 30 days, or possibly 45.", "30 days"),
        ("It is 30/45 days.", "30 days"),
        ("It is 30 / 45 days.", "30 days"),
        ("It is either thirty or forty-five days.", "30 days"),
        ("The contact is either Noor or Sam.", "Noor"),
        ("It is 30 days, 45 days, 60 days.", "45 days"),
        ("It is 30-45 days.", "45 days"),
        ("It is 30\u201345 days.", "45 days"),
    ],
)
def test_hedged_answers_are_unsupported(answer: str, fact: str) -> None:
    assert is_hedged(answer, [fact])
    assert not answer_supports(answer, [fact], "lenient")


@pytest.mark.parametrize(
    ("answer", "facts"),
    [
        ("Notice is 30 days. Expenses are due within 45 days.", ["30 days"]),
        ("Notice is 30 days or more.", ["30 days"]),
        ("Support is 24/7 and records are kept 7 years.", ["7 years"]),
        ("Limits are 1,500 or 1,850 euros.", ["1,500 euros", "1,850 euros"]),
        ("Since 2027, notice is 30 days, not less.", ["30 days"]),
        ("Notice is 30 days, 5 days of which are paid.", ["30 days"]),
        ("Signed 2027-03 - 30 days notice.", ["30 days"]),
    ],
)
def test_context_values_are_not_hedging(answer: str, facts: list[str]) -> None:
    assert answer_supports(answer, facts, "lenient")


def test_strict_is_the_old_substring_check() -> None:
    assert answer_supports("Notice is 130 DAYS", ["30 days"], "strict")
    assert answer_supports("30 or 45 days", ["45 days"])
    assert not answer_supports("thirty days", ["30 days"], "strict")
    assert not answer_supports("30 days only", ["30 days", "45 days"], "strict")


def test_every_corpus_key_fact_matches_itself() -> None:
    facts = [f for d in spec.DOCS for q in d.questions for f in q.key_facts]
    assert facts
    missed = [f for f in facts if not answer_supports(f"According to the policy: {f}.", [f], "lenient")]
    assert missed == []


def test_all_facts_required_and_bad_arguments() -> None:
    assert not answer_supports("27 days", ["27 days", "Noor"], "lenient")
    with pytest.raises(ValueError, match="key_facts"):
        contains_all_facts("text", [])
    with pytest.raises(ValueError, match="mode"):
        answer_supports("text", ["a"], "fuzzy")  # type: ignore[arg-type]


def test_normalise_is_idempotent() -> None:
    once = normalise(f"{EURO}1,500 and twenty-one % [S1]")
    assert once == "1500 euro and 21 percent"
    assert normalise(once) == once


def test_bare_short_suffixes_are_not_magnitudes() -> None:
    assert normalise("Walk 30 m, wait 5m.") == "walk 30 m, wait 5m."
