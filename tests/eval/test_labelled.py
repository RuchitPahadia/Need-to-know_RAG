import json
from pathlib import Path
from typing import Any

import pytest

from eval.labelled import DEFAULT_PATH, NOT_AVAILABLE, LabelledSetError, agreement, evaluate_m19, load_labelled


def item(ident: str, answer: str, facts: list[str], supported: bool) -> dict[str, Any]:
    return {"id": ident, "question": "q", "answer": answer, "key_facts": facts, "supported": supported}


# A synthetic fixture to test the arithmetic. It is not the owner's labelled set.
FIXTURE = [
    item("t1", "27 days", ["27 days"], True),
    item("t2", "twenty-seven days", ["27 days"], True),
    item("t3", "130 days", ["30 days"], False),
    item("t4", "30 days or 45 days", ["30 days"], False),
    item("t5", "no idea", ["30 days"], False),
]


def write(tmp_path: Path, lines: list[str]) -> Path:
    path = tmp_path / "answers.jsonl"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_absent_file_reports_not_available(tmp_path: Path) -> None:
    assert load_labelled(tmp_path / "missing.jsonl") is None
    result = evaluate_m19(None)
    assert (result.status, result.strict, result.lenient) == (NOT_AVAILABLE, None, None)
    assert NOT_AVAILABLE == "n/a (no labelled set)"
    assert evaluate_m19(load_labelled(write(tmp_path, [""]))).status == NOT_AVAILABLE
    assert DEFAULT_PATH.parts[-3:] == ("eval", "labelled", "answers.jsonl")


def test_matchers_are_scored_against_the_labels(tmp_path: Path) -> None:
    items = load_labelled(write(tmp_path, [json.dumps(i) for i in FIXTURE]))
    result = evaluate_m19(items, judged=[True, True, False, False, None])
    assert (result.status, result.n) == ("ok", 5)
    assert result.strict is not None
    assert result.lenient is not None
    assert result.judge_vs_lenient is not None
    # strict says yes to t1, t3, t4: one right, and it misses t2.
    assert result.strict.precision == pytest.approx(1 / 3)
    assert result.strict.recall == 0.5
    assert (result.lenient.precision, result.lenient.recall, result.lenient.kappa) == (1.0, 1.0, 1.0)
    assert (result.judge_vs_lenient.n, result.judge_vs_lenient.kappa) == (4, 1.0)


def test_undefined_precision_and_recall() -> None:
    result = agreement([False, False], [False, False])
    assert (result.precision, result.recall, result.kappa) == (None, None, None)


@pytest.mark.parametrize(
    ("line", "problem"),
    [
        ("{SECRET", "not valid JSON"),
        ('["SECRET"]', "need an object"),
        ('{"id": "a", "answer": "SECRET", "key_facts": ["x"]}', "need an object"),
        (json.dumps({**item("a", "SECRET", ["x"], True), "extra": 1}), "need an object"),
        (json.dumps(item("", "SECRET", ["x"], True)), "id"),
        (json.dumps(item("a", "SECRET", [], True)), "key_facts"),
        (json.dumps(item("a", "SECRET", [" "], True)), "key_facts"),
        (json.dumps({**item("a", "SECRET", ["x"], True), "supported": "yes"}), "supported"),
        (json.dumps({**item("a", "SECRET", ["x"], True), "answer": 1}), "answer"),
    ],
)
def test_malformed_lines_name_the_line_not_the_content(tmp_path: Path, line: str, problem: str) -> None:
    path = write(tmp_path, [json.dumps(item("ok", "a", ["a"], True)), line])
    with pytest.raises(LabelledSetError, match=f"line 2: .*{problem}") as caught:
        load_labelled(path)
    assert "SECRET" not in str(caught.value)
    assert caught.value.__cause__ is None


def test_duplicate_ids_are_rejected(tmp_path: Path) -> None:
    line = json.dumps(item("a", "x", ["x"], True))
    with pytest.raises(LabelledSetError, match="line 2: duplicate id"):
        load_labelled(write(tmp_path, [line, line]))
