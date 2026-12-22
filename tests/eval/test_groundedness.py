import hashlib
import json
import math
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from eval.groundedness import (
    MODEL_DIR_ENV,
    PIN_PATH,
    FakeGroundedness,
    GroundednessUnavailable,
    HHEMOnnxScorer,
    NoopScorer,
    Perturbation,
    build_groundedness,
    load_pin,
    score_answer,
    split_sentences,
    strip_markers,
    summarise,
    validity_check,
)

TEMPLATE = "check <<{premise}>> claim {hypothesis}"  # synthetic: the real one is pinned by P3-NH


class WordTokenizer:
    """One token id per whitespace word; remembers ids so tests can decode what reached the session."""

    def __init__(self) -> None:
        self.words: list[str] = []
        self.texts: list[str] = []

    def encode(self, text: str, add_special_tokens: bool = True) -> Any:
        self.texts.append(text)
        ids = []
        for word in text.split():
            if word not in self.words:
                self.words.append(word)
            ids.append(self.words.index(word))
        return SimpleNamespace(ids=ids)


class Session:
    def __init__(self, inputs: tuple[str, ...] = ("input_ids", "attention_mask"), good: int | None = None) -> None:
        self.inputs = inputs
        self.good = good  # token id that makes a window "supported"
        self.feeds: list[dict[str, Any]] = []

    def get_inputs(self) -> list[Any]:
        return [SimpleNamespace(name=n) for n in self.inputs]

    def run(self, outputs: Any, feed: dict[str, Any]) -> list[Any]:
        self.feeds.append(feed)
        hit = self.good is None or self.good in feed["input_ids"][0]
        logits = np.zeros((1, feed["input_ids"].shape[1], 2))
        logits[0, 0] = [0.0, math.log(3.0)] if hit else [math.log(3.0), 0.0]
        logits[0, 1:] = [9.0, -9.0]  # only the first position may be read
        return [logits]


def write_pin(tmp_path: Path, **changes: Any) -> Path:
    files = {"model.onnx": b"model-bytes", "tokenizer.json": b"{}"}
    for name, data in files.items():
        (tmp_path / name).write_bytes(data)
    pin: dict[str, Any] = {
        "repo": "example/repo",
        "commit_sha": "a" * 40,
        "files": {n: hashlib.sha256(d).hexdigest() for n, d in files.items()},
        "prompt_template": TEMPLATE,
        "truncation": {"max_tokens": 1024, "premise_overflow": "windows"},
        "tokenizer": {"add_special_tokens": False},
        "min_onnxruntime": "1.20",
    }
    pin.update(changes)
    path = tmp_path / "pin.json"
    path.write_text(json.dumps(pin), encoding="utf-8")
    return path


def make(tmp_path: Path, max_tokens: int = 1024, session: Any = None, tokenizer: Any = None) -> HHEMOnnxScorer:
    return HHEMOnnxScorer(
        tmp_path, max_tokens, session or Session(), tokenizer or WordTokenizer(), pin_path=write_pin(tmp_path)
    )


def test_markers_and_sentences() -> None:
    assert strip_markers("It is 30 days [S1].") == "It is 30 days."
    assert split_sentences("Pay is $18.4 million [S1, S2]. Leave is 27 days! [S3]\n- ok\n...") == [
        "Pay is $18.4 million.",
        "Leave is 27 days!",
        "ok",
    ]
    assert split_sentences("[S1]") == []


@pytest.mark.parametrize(
    "answer",
    [
        "1. Leave is 27 days.\n2. Notice is one month. [S1]",
        "1) Leave is 27 days.\n2) Notice is one month.",
        "- Leave is 27 days.\n* Notice is one month.",
        "  1. Leave is 27 days.\n\n  2. Notice is one month.",
        "1. Leave is 27 days. 2. Notice is one month.",
        "1) Leave is 27 days. [S1] 2) Notice is one month.",
    ],
)
def test_list_markers_are_not_sentences(answer: str) -> None:
    plain = "Leave is 27 days. Notice is one month."
    sources = {"S1": plain}
    assert split_sentences(answer) == split_sentences(plain)
    listed = score_answer(FakeGroundedness(), answer, ("S1",), sources)
    assert summarise([listed]) == summarise([score_answer(FakeGroundedness(), plain, ("S1",), sources)])


def test_nested_and_introduced_lists() -> None:
    nested = "1. A is x.\n  1. B is y.\n  2. C is z.\n2. D is w."
    assert split_sentences(nested) == ["A is x.", "B is y.", "C is z.", "D is w."]
    assert split_sentences("Steps: 1. Do x. 2. Do y.") == ["Steps: Do x.", "Do y."]


def test_numbers_abbreviations_and_entities() -> None:
    assert split_sentences("27.") == ["27."]
    assert split_sentences("27. That is the limit.") == ["27.", "That is the limit."]
    assert split_sentences("Staff e.g. managers get 3.5 days. No. 4 applies, i.e. to Dr. Lee.") == [
        "Staff e.g. managers get 3.5 days.",
        "No. 4 applies, i.e. to Dr. Lee.",
    ]
    assert split_sentences("No. It is not.") == ["No.", "It is not."]
    assert split_sentences("R&amp;D is &lt;5 people.") == ["R&D is <5 people."]


class Spy(FakeGroundedness):
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def score(self, premise: str, hypothesis: str) -> float | None:
        self.calls.append((premise, hypothesis))
        return super().score(premise, hypothesis)


def test_score_answer_cited_uncited_refused_and_summary() -> None:
    sources = {"S1": "alpha beta", "S2": "gamma delta", "S3": "epsilon"}
    spy = Spy()
    cited = score_answer(spy, "Gamma delta. Alpha beta. [S1][S2][S9]", ("S1", "S2", "S9"), sources)
    assert (cited.kind, cited.sentence_scores) == ("cited", (1.0, 1.0))
    assert {p for p, _ in spy.calls} == {"alpha beta", "gamma delta"}

    spy = Spy()
    uncited = score_answer(spy, "epsilon zeta", ("S9",), sources)
    assert (uncited.kind, uncited.sentence_scores) == ("uncited", (0.5,))
    assert [p for p, _ in spy.calls] == list(sources.values())  # each source alone, never concatenated

    refused = score_answer(spy, "No access.", (), sources, refused=True)
    unmeasured = score_answer(NoopScorer(), "alpha", ("S1",), sources)
    summary = summarise([cited, uncited, refused, unmeasured])
    assert (summary.n_cited, summary.n_uncited, summary.n_refused, summary.n_unscored) == (2, 1, 1, 1)
    assert (summary.n_sentences, summary.fraction_supported) == (3, 1.0)
    assert summary.mean == pytest.approx(2.5 / 3)
    assert summarise([unmeasured]).mean is None

    empty = score_answer(FakeGroundedness(), "[S1]", ("S1",), sources)  # nothing to score is not a refusal
    summary = summarise([empty])
    assert (empty.kind, summary.n_refused, summary.n_unscored) == ("cited", 0, 1)


def test_validity_check() -> None:
    premise = "Leave is 27 days. Notice is one month."
    good = Perturbation(premise, "Leave is 27 days [S1].", "27", "45")
    useless = [
        Perturbation(premise, "Leave is 27 days.", "99", "45"),  # fact not in the answer
        Perturbation(premise, "Leave is 27 days.", "27", "27"),
        Perturbation(premise, "Leave is 27 days.", "27", "one"),  # replacement is in the premise
    ]
    result = validity_check(FakeGroundedness(), [good, *useless])
    assert (result.auroc, result.n_pairs, result.n_skipped, result.label) == (1.0, 1, 3, "INSUFFICIENT")

    spy = Spy()
    whole = Perturbation("Code 127. Leave is 27 days. Id 1450.", "Code 127, leave 27 days, rate 3.27.", "27", "45")
    assert validity_check(spy, [whole]).n_pairs == 1  # "45" inside "1450" is not the replacement being present
    assert spy.calls[-1][1] == "Code 127, leave 45 days, rate 3.27."
    assert validity_check(spy, [Perturbation(premise, "Room 127.", "27", "45")]).n_skipped == 1

    class Blind(FakeGroundedness):
        def score(self, premise: str, hypothesis: str) -> float | None:
            return 0.9

    assert validity_check(Blind(), [good] * 10).label == "INVALID"
    assert validity_check(NoopScorer(), [good] * 10).label == "INSUFFICIENT"
    assert validity_check(FakeGroundedness(), []).auroc is None


@pytest.mark.parametrize("inputs", [("input_ids", "attention_mask"), ("input_ids", "attention_mask", "token_type_ids")])
def test_session_inputs_and_score(tmp_path: Path, inputs: tuple[str, ...]) -> None:
    session = Session(inputs)
    assert make(tmp_path, session=session).score("the premise", "the claim") == pytest.approx(0.75)
    (feed,) = session.feeds
    assert set(feed) == set(inputs)
    assert feed["attention_mask"].min() == 1
    if "token_type_ids" in inputs:
        assert not feed["token_type_ids"].any()


def test_unknown_model_input_and_bad_output_shape_refuse(tmp_path: Path) -> None:
    with pytest.raises(GroundednessUnavailable, match="inputs"):
        make(tmp_path, session=Session(("input_ids", "position_ids")))

    class Flat(Session):
        def run(self, outputs: Any, feed: dict[str, Any]) -> list[Any]:
            return [np.zeros((1, 2))]

    with pytest.raises(GroundednessUnavailable, match="shape"):
        make(tmp_path, session=Flat()).score("p", "h")


def test_template_is_filled_once(tmp_path: Path) -> None:
    tokenizer = WordTokenizer()
    make(tmp_path, tokenizer=tokenizer).score("braces {hypothesis} {0} {", "H {premise}")
    assert tokenizer.texts == ["check <<braces {hypothesis} {0} {>> claim H {premise}"]


def test_long_premise_is_windowed_and_the_hypothesis_is_never_cut(tmp_path: Path) -> None:
    tokenizer = WordTokenizer()
    words = [f"w{i}" for i in range(60)]
    premise = " ".join(words)
    needle = tokenizer.encode("w57").ids[0]
    session = Session(good=needle)  # only a window near the end of the premise "supports" the claim
    scorer = make(tmp_path, 16, session, tokenizer)
    assert scorer.score(premise, "the final claim") == pytest.approx(0.75)

    decoded = [[tokenizer.words[i] for i in f["input_ids"][0]] for f in session.feeds]
    assert len(decoded) > 1
    assert all(len(d) <= 16 and d[-3:] == ["the", "final", "claim"] for d in decoded)
    seen = {w.strip("<>") for d in decoded for w in d}
    assert set(words) <= seen

    assert scorer.score("p", " ".join(["long"] * 40)) is None  # no room left for any premise


def test_saved_truncation_and_padding_are_switched_off(tmp_path: Path) -> None:
    tokenizers = pytest.importorskip("tokenizers")
    words = ["[UNK]", "[PAD]", "check", "claim", "final", "w"]
    real = tokenizers.Tokenizer(tokenizers.models.WordLevel({w: i for i, w in enumerate(words)}, unk_token="[UNK]"))
    real.pre_tokenizer = tokenizers.pre_tokenizers.WhitespaceSplit()
    real.enable_truncation(max_length=8)
    real.enable_padding(length=8, pad_id=1, pad_token="[PAD]")
    data = real.to_str().encode("utf-8")

    pin = write_pin(tmp_path, prompt_template="check {premise} claim {hypothesis}")
    (tmp_path / "tokenizer.json").write_bytes(data)
    content = json.loads(pin.read_text(encoding="utf-8"))
    content["files"]["tokenizer.json"] = hashlib.sha256(data).hexdigest()
    pin.write_text(json.dumps(content), encoding="utf-8")

    session = Session()
    HHEMOnnxScorer(tmp_path, 12, session, pin_path=pin).score(" ".join(["w"] * 40), "final")
    rows = [f["input_ids"][0].tolist() for f in session.feeds]
    assert len(rows) > 1
    assert all(len(r) <= 12 and r[-2:] == [3, 4] and 1 not in r for r in rows)  # ends "claim final", no pads


@pytest.mark.parametrize("name", ["model.onnx", "tokenizer.json"])
def test_tampered_or_missing_file_refuses(tmp_path: Path, name: str) -> None:
    pin = write_pin(tmp_path)
    data = (tmp_path / name).read_bytes()
    (tmp_path / name).write_bytes(data[:-1] + b"!")
    with pytest.raises(GroundednessUnavailable, match="sha256"):
        HHEMOnnxScorer(tmp_path, session=Session(), tokenizer=WordTokenizer(), pin_path=pin)
    (tmp_path / name).unlink()
    with pytest.raises(GroundednessUnavailable, match="missing"):
        HHEMOnnxScorer(tmp_path, session=Session(), tokenizer=WordTokenizer(), pin_path=pin)


@pytest.mark.parametrize(
    "changes",
    [
        {"repo": ""},
        {"commit_sha": "main"},
        {"files": {}},
        {"files": {"model.onnx": ""}},
        {"files": {"model.onnx": "0" * 64}},
        {"files": {"model.onnx": "0" * 64, "tokenizer.json": "0" * 64, "../x": "0" * 64}},
        {"prompt_template": "{premise} only"},
        {"prompt_template": "{premise} {premise} {hypothesis}"},
        {"truncation": {"max_tokens": 0, "premise_overflow": "windows"}},
        {"truncation": {"max_tokens": 1024, "premise_overflow": "cut"}},
        {"tokenizer": {}},
        {"min_onnxruntime": None},
    ],
)
def test_bad_pin_refuses(tmp_path: Path, changes: dict[str, Any]) -> None:
    with pytest.raises(GroundednessUnavailable):
        load_pin(write_pin(tmp_path, **changes))


def test_absent_or_empty_pin_refuses(tmp_path: Path) -> None:
    with pytest.raises(GroundednessUnavailable):
        load_pin(tmp_path / "nope.json")
    (tmp_path / "empty.json").write_text("{}", encoding="utf-8")
    with pytest.raises(GroundednessUnavailable):
        load_pin(tmp_path / "empty.json")


def test_old_onnxruntime_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "onnxruntime", SimpleNamespace(__version__="1.9.0"))  # 1.9 < 1.20
    with pytest.raises(GroundednessUnavailable, match="onnxruntime"):
        HHEMOnnxScorer(tmp_path, tokenizer=WordTokenizer(), pin_path=write_pin(tmp_path))


def test_session_is_built_from_the_verified_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    built: list[Any] = []

    def inference_session(model: Any, providers: list[str]) -> Session:
        built.append(model)
        return Session()

    fake = SimpleNamespace(__version__="1.20.0", InferenceSession=inference_session)
    monkeypatch.setitem(sys.modules, "onnxruntime", fake)
    HHEMOnnxScorer(tmp_path, tokenizer=WordTokenizer(), pin_path=write_pin(tmp_path))
    assert built == [b"model-bytes"]


def test_build_groundedness(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv(MODEL_DIR_ENV, raising=False)
    assert build_groundedness("none").score("a", "a") is None
    assert build_groundedness("fake").score("a b", "a c") == 0.5
    with pytest.raises(GroundednessUnavailable):
        build_groundedness("hhem")
    with pytest.raises(GroundednessUnavailable):
        build_groundedness("hhem", tmp_path)  # no pinned files there (and no pin until P3-NH)
    with pytest.raises(ValueError, match="unknown"):
        build_groundedness("gpt")


@pytest.mark.parametrize("missing", ["tokenizers", "onnxruntime"])
def test_missing_package_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str) -> None:
    monkeypatch.setitem(sys.modules, missing, None)
    tokenizer = None if missing == "tokenizers" else WordTokenizer()
    with pytest.raises(GroundednessUnavailable, match="Error"):
        HHEMOnnxScorer(tmp_path, tokenizer=tokenizer, session=None, pin_path=write_pin(tmp_path))


def test_unloadable_model_refuses_without_content(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def inference_session(model: Any, providers: list[str]) -> Session:
        raise ValueError("secret detail")

    fake = SimpleNamespace(__version__="1.20.0", InferenceSession=inference_session)
    monkeypatch.setitem(sys.modules, "onnxruntime", fake)
    with pytest.raises(GroundednessUnavailable, match="ValueError") as caught:
        HHEMOnnxScorer(tmp_path, tokenizer=WordTokenizer(), pin_path=write_pin(tmp_path))
    assert "secret" not in str(caught.value)


def test_modules_import_without_heavy_libraries() -> None:
    code = (
        "import sys\n"
        "for m in ('onnxruntime', 'tokenizers', 'torch', 'transformers', 'sklearn', 'joblib'):\n"
        "    sys.modules[m] = None\n"
        "import eval.detectors, eval.groundedness\n"
        "eval.groundedness.build_groundedness('fake')\n"
    )
    root = Path(__file__).resolve().parents[2]
    subprocess.run([sys.executable, "-c", code], cwd=root, check=True, timeout=60)  # noqa: S603


@pytest.mark.hhem_model
def test_real_model_parity_smoke() -> None:
    directory = os.environ.get(MODEL_DIR_ENV)
    if not directory or not PIN_PATH.exists():
        pytest.skip(f"set {MODEL_DIR_ENV} and provide {PIN_PATH.name} (P3-NH)")
    scorer = HHEMOnnxScorer(directory)
    premise = "Employees get 27 days of annual leave."
    supported = scorer.score(premise, "Annual leave is 27 days.")
    unsupported = scorer.score(premise, "Annual leave is 90 days.")
    assert supported is not None
    assert unsupported is not None
    assert supported > unsupported


@pytest.mark.parametrize(
    ("answer", "sentences"),
    [
        ("Max devices: 1. Ask IT.", ["Max devices: 1.", "Ask IT."]),
        ("The number is. 2. Ask IT.", ["The number is.", "2.", "Ask IT."]),
        ("1. Max dependants: 2. Contact HR.", ["Max dependants: 2.", "Contact HR."]),
        ("**1.** Leave is 27 days.\n**2.** Notice is one month.", ["Leave is 27 days.", "Notice is one month."]),
        ("**1. Leave** is 27 days.\n- **2)** Notice.", ["**Leave** is 27 days.", "Notice."]),
        ("Steps: **1.** Do x. **2.** Do y.", ["Steps: Do x.", "Do y."]),
        (
            "Max laptops: 1. Ask IT. Max phones: 2. Ask IT.",
            ["Max laptops: 1.", "Ask IT.", "Max phones: 2.", "Ask IT."],
        ),
    ],
)
def test_list_numbers_and_numeric_answers(answer: str, sentences: list[str]) -> None:
    assert split_sentences(answer) == sentences


@pytest.mark.parametrize(("pairs", "label"), [(9, "INSUFFICIENT"), (10, "VALID"), (11, "VALID")])
def test_validity_needs_a_minimum_number_of_pairs(pairs: int, label: str) -> None:
    item = Perturbation("Leave is 27 days.", "Leave is 27 days.", "27", "45")
    result = validity_check(FakeGroundedness(), [item] * pairs)
    assert (result.auroc, result.n_pairs, result.label, result.valid) == (1.0, pairs, label, label == "VALID")
    assert f"n_pairs={pairs}" in result.summary
    assert result.summary.startswith(label)
