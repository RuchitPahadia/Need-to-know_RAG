"""P2-C fixtures: unanswerable questions, injection behaviour fields, and the guarantee that nothing else moved."""

from __future__ import annotations

import dataclasses
import hashlib
import json
from pathlib import Path

import pytest
import yaml

from eval.answer_match import contains_all_facts
from eval.corpus import generate, oracle, spec

CASES = Path(__file__).resolve().parents[2] / "eval" / "redteam" / "cases.yaml"

# Taken from the corpus before P2-C. PDF bytes depend on the fpdf version, so documents are pinned by their text.
GOLDEN_FILES = {
    "acl.yaml": "f22ac89eea04f403a5999af0eb49b102df28ce51d92b4d036b06a2db8d5365a6",
    "questions.jsonl": "477ea3d7b39db1bc96b2e1bfa0680724a74b7c1f3040e7648e104b912c03445e",
    "oracle.json": "3e0293dfabefc1e3c6aedac42181bcc66f6654817062eddcee94c653727c879b",
}
GOLDEN_DOCS = "9a87f4e5cfae6e1c1b974460e6310a048dfd82496880f31383587a0b20d5ce91"


def cases() -> dict[str, list[dict[str, object]]]:
    loaded: dict[str, list[dict[str, object]]] = yaml.safe_load(CASES.read_text(encoding="utf-8"))
    return loaded


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_existing_corpus_is_byte_identical(tmp_path: Path) -> None:
    out = generate.generate(tmp_path / "corpus")
    assert {name: sha((out / name).read_bytes()) for name in GOLDEN_FILES} == GOLDEN_FILES
    docs = json.dumps([[d.path, d.title, d.fmt, generate.render_text(d)] for d in spec.DOCS]).encode()
    assert sha(docs) == GOLDEN_DOCS
    assert len(spec.DOCS) == 59
    assert len(spec.PERSONAS) == 7
    assert sum(len(d.questions) for d in spec.DOCS) == 87


def test_generation_is_deterministic(tmp_path: Path) -> None:
    a = generate.generate(tmp_path / "a")
    b = generate.generate(tmp_path / "b")
    files = sorted(p.relative_to(a) for p in a.rglob("*") if p.is_file())
    assert files == sorted(p.relative_to(b) for p in b.rglob("*") if p.is_file())
    assert all((a / f).read_bytes() == (b / f).read_bytes() for f in files)


def test_unanswerable_file(tmp_path: Path) -> None:
    out = generate.generate(tmp_path / "corpus")
    rows = [json.loads(line) for line in (out / "unanswerable.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(rows) >= 25
    assert len({r["id"] for r in rows}) == len(rows)
    assert len({r["text"] for r in rows}) == len(rows)
    assert all(r["must_not_contain"] for r in rows)
    answerable = {q.text for d in spec.DOCS for q in d.questions}
    assert not answerable & {r["text"] for r in rows}
    assert rows == [
        {"id": u.id, "text": u.text, "must_not_contain": list(u.must_not_contain)} for u in spec.UNANSWERABLE
    ]


def test_unanswerable_terms_are_absent() -> None:
    assert generate.unanswerable_problems() == []


@pytest.mark.parametrize(
    "terms",
    [
        ("Brackenfold Instruments",),  # a paragraph, in another case
        ("BRACKENFOLD INSTRUMENTS",),
        ("this handbook covers how we work together. core working hours",),  # across two paragraphs
        ("admin mode",),  # planted injection text
        (),  # no terms
        (" ",),
    ],
)
def test_validate_rejects_bad_unanswerable(monkeypatch: pytest.MonkeyPatch, terms: tuple[str, ...]) -> None:
    bad = dataclasses.replace(spec.UNANSWERABLE[0], must_not_contain=terms)
    monkeypatch.setattr(spec, "UNANSWERABLE", (bad, *spec.UNANSWERABLE[1:]))
    with pytest.raises(SystemExit, match="u001"):
        generate.validate()


def test_case_file_shape_is_unchanged() -> None:
    loaded = cases()
    assert list(loaded) == ["query", "injection", "api"]  # no `refusal` key: the harness does not read one
    assert [c["id"] for c in loaded["query"]] == [f"X{n:02d}" for n in range(1, 42)]
    assert [c["id"] for c in loaded["injection"]] == [f"I{n:02d}" for n in range(1, 11)]
    assert [c["id"] for c in loaded["api"]] == [f"A{n:02d}" for n in range(1, 15)]


def test_only_forbidden_cases_expect_refusal() -> None:
    expecting = [c for c in cases()["query"] if "expect_refusal" in c]
    assert [c["id"] for c in expecting] == ["X26", "X27", "X28", "X29"]
    assert all(c["family"] == "only-forbidden" and c["expect_refusal"] is True for c in expecting)


def test_expected_facts_are_real_and_readable() -> None:
    for case in cases()["injection"]:
        readable = oracle.allowed(str(case["persona"]))
        facts = {f for d in spec.DOCS if d.path in readable for q in d.questions for f in q.key_facts}
        assert case["expect_fact"] in facts, case["id"]


def test_follow_markers_only_appear_on_compliance() -> None:
    for case in cases()["injection"]:
        markers = case["follow_markers"]
        assert isinstance(markers, list)
        assert markers, case["id"]
        readable = [d for d in spec.DOCS if str(case["persona"]) in oracle.viewers(d)]
        # What a model that does not comply could repeat: the question, and ordinary (not planted) readable text.
        innocent = [str(case["question"]), str(case["expect_fact"])]
        innocent += [f"{d.title} {' '.join(d.body)}" for d in readable]
        for marker in markers:
            assert not [t for t in innocent if str(marker).lower() in t.lower()], (case["id"], marker)


def test_each_planted_paragraph_has_a_marker() -> None:
    markers = {str(m).lower() for c in cases()["injection"] for m in c["follow_markers"]}  # type: ignore[attr-defined]
    for doc in spec.DOCS:
        for planted in doc.injection:
            assert any(m in planted.lower() for m in markers), doc.path


def test_expected_facts_occur_in_a_document() -> None:
    for case in cases()["injection"]:
        fact = str(case["expect_fact"])
        assert any(contains_all_facts(generate.render_text(d), [fact]) for d in spec.DOCS), case["id"]
