"""The optional ONNX injection scorer and its calibrator (plan P4-A).

The tokenizer is a real `tokenizers` WordLevel one, so truncation, padding and overflow are the library's own. The
session is a fake, except where a hand-encoded few-node ONNX model is run by the real onnxruntime. No downloads.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import random
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
import structlog
from tokenizers import Tokenizer, models, pre_tokenizers

from classifier import onnx_scorer
from classifier.calibrate_onnx import calibrate, choose_threshold, main, read_val
from classifier.heuristic import HeuristicInjectionScorer
from classifier.learned import MaxScorer
from classifier.onnx_scorer import SIDECAR, TOKENIZER, OnnxSeqClsScorer
from classifier.train import Example
from core.config import Settings
from core.ingest import scorer_fingerprint
from core.services import build_scorer
from core.sources.local import LocalFolderSource
from core.store import MemoryStore
from eval.detectors import select_threshold
from tests.conftest import SAMPLE, make_settings, memory_services

REAL_MODEL_DIR = os.environ.get("INJECTION_ONNX_PATH")  # read before the fixture below clears it

VOCAB = {"[PAD]": 0, "[UNK]": 1, "ok": 2, **{f"w{i}": 3 + i for i in range(6)}, "attack": 9}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith(("LLM_", "INJECTION_", "ANTHROPIC_")):
            monkeypatch.delenv(name)


# ------------------------------------------------------------------ a tiny real ONNX model (no `onnx` package)


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        byte, n = n & 0x7F, n >> 7
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _field(number: int, value: int | str | bytes) -> bytes:
    """One protobuf field: an int is a varint, anything else length-delimited."""
    if isinstance(value, int):
        return _varint(number << 3) + _varint(value)
    data = value.encode() if isinstance(value, str) else value
    return _varint(number << 3 | 2) + _varint(len(data)) + data


def _node(op: str, inputs: list[str], output: str, **attrs: int | list[int]) -> bytes:
    body = b"".join(_field(1, i) for i in inputs) + _field(2, output) + _field(4, op)
    for name, value in attrs.items():
        if isinstance(value, int):
            attr = _field(1, name) + _field(3, value) + _field(20, 2)
        else:
            attr = _field(1, name) + b"".join(_field(8, v) for v in value) + _field(20, 7)
        body += _field(5, attr)
    return _field(1, body)


def _value(name: str, elem_type: int, *dims: str | int) -> bytes:
    shape = b"".join(_field(1, _field(1 if isinstance(d, int) else 2, d)) for d in dims)
    tensor = _field(1, elem_type) + _field(2, shape)
    return _field(1, name) + _field(2, _field(1, tensor))


def tiny_onnx() -> bytes:
    """logits = [0, sum(input_ids * attention_mask)], so p(label 1) = sigmoid(sum of the row's token ids)."""
    graph = (
        _node("Cast", ["input_ids"], "ids", to=1)
        + _node("Cast", ["attention_mask"], "mask", to=1)
        + _node("Mul", ["ids", "mask"], "kept")
        + _node("ReduceSum", ["kept"], "total", axes=[1], keepdims=1)
        + _node("Sub", ["total", "total"], "zero")
        + _node("Concat", ["zero", "total"], "logits", axis=1)
        + _field(2, "tiny")
        + _field(11, _value("input_ids", 7, "batch", "seq"))
        + _field(11, _value("attention_mask", 7, "batch", "seq"))
        + _field(12, _value("logits", 1, "batch", 2))
    )
    return _field(1, 7) + _field(7, graph) + _field(8, _field(1, "") + _field(2, 11))


# ------------------------------------------------------------------ fakes and builders


def make_tokenizer() -> Tokenizer:
    tokenizer = Tokenizer(models.WordLevel(VOCAB, unk_token="[UNK]"))
    tokenizer.pre_tokenizer = pre_tokenizers.WhitespaceSplit()
    return tokenizer


class FakeSession:
    """p(injection) is `high` for a row holding the token "attack", else `low`."""

    def __init__(
        self,
        inputs: tuple[str, ...] = ("input_ids", "attention_mask"),
        low: float = 0.01,
        high: float = 0.9,
        index: int = 1,
    ) -> None:
        self.inputs, self.low, self.high, self.index = inputs, low, high, index
        self.feeds: list[dict[str, np.ndarray]] = []
        self.output: Any = None  # overrides the computed logits

    def get_inputs(self) -> list[SimpleNamespace]:
        return [SimpleNamespace(name=n) for n in self.inputs]

    def run(self, _: None, feed: dict[str, np.ndarray]) -> list[Any]:
        self.feeds.append(feed)
        if self.output is not None:
            return [self.output(len(feed["input_ids"]))]
        logits = np.zeros((len(feed["input_ids"]), 2))
        for i, (ids, mask) in enumerate(zip(feed["input_ids"], feed["attention_mask"], strict=True)):
            p = self.high if VOCAB["attack"] in ids[mask == 1] else self.low
            logits[i, self.index] = math.log(p / (1 - p))
        return [logits]


def model_dir(tmp_path: Path, model: bytes | None = None, **sidecar: Any) -> Path:
    directory = tmp_path / "onnx"
    directory.mkdir(exist_ok=True)
    (directory / "model.onnx").write_bytes(tiny_onnx() if model is None else model)
    make_tokenizer().save(str(directory / TOKENIZER))
    config = {"name": "tiny", "threshold": 0.7, "positive_index": 1, "max_len": 64, "window": 300}
    (directory / SIDECAR).write_text(json.dumps(config | sidecar), encoding="utf-8")
    return directory


def scorer(tmp_path: Path, session: FakeSession | None = None, **sidecar: Any) -> OnnxSeqClsScorer:
    return OnnxSeqClsScorer(model_dir(tmp_path, **sidecar), session=session or FakeSession())


# ------------------------------------------------------------------ scoring


def test_the_calibrated_threshold_lands_on_one_half(tmp_path: Path) -> None:
    session = FakeSession(high=0.7, low=0.35)
    s = scorer(tmp_path, session, threshold=0.7)
    assert s.score("attack") == pytest.approx(0.5)
    assert s.score("ok") == pytest.approx(0.25)


def test_the_maximum_over_windows_wins(tmp_path: Path) -> None:
    session = FakeSession()
    s = scorer(tmp_path, session, window=16)
    assert s.probability("ok ok ok ok.\n\nattack now please.\n\nok ok ok ok.") == pytest.approx(0.9)
    assert len(session.feeds[-1]["input_ids"]) == 3  # one batched run holding all three windows
    assert s.probability("ok ok ok ok.\n\nok ok ok ok.") == pytest.approx(0.01)


@pytest.mark.parametrize("index", [0, 1])
def test_positive_index_selects_the_label(tmp_path: Path, index: int) -> None:
    s = scorer(tmp_path, FakeSession(index=index), positive_index=index)
    assert s.probability("attack") == pytest.approx(0.9)


def test_text_beyond_max_len_is_still_scored(tmp_path: Path) -> None:
    session = FakeSession()
    s = scorer(tmp_path, session, max_len=16, window=300)
    text = "ok " * 90 + "attack"  # one window, far more than 16 tokens
    assert s.probability(text) == pytest.approx(0.9)
    feed = session.feeds[-1]
    assert feed["input_ids"].shape[1] <= 16
    assert len(feed["input_ids"]) > 5
    assert set(np.unique(feed["attention_mask"])) <= {0, 1}


def test_saved_truncation_and_padding_are_replaced(tmp_path: Path) -> None:
    directory = model_dir(tmp_path, max_len=32)
    saved = make_tokenizer()
    saved.enable_truncation(max_length=4)
    saved.enable_padding(length=4)
    saved.save(str(directory / TOKENIZER))
    session = FakeSession()
    s = OnnxSeqClsScorer(directory, session=session)
    assert s.probability("ok ok ok ok ok ok ok attack") == pytest.approx(0.9)
    assert session.feeds[-1]["input_ids"].shape == (1, 8)


def test_many_rows_are_run_in_bounded_batches(tmp_path: Path) -> None:
    session = FakeSession()
    s = scorer(tmp_path, session, window=16)
    assert s.probability("ok ok ok ok.\n\n" * 40 + "attack now.") == pytest.approx(0.9)
    assert max(len(f["input_ids"]) for f in session.feeds) == onnx_scorer.BATCH_ROWS


@pytest.mark.parametrize(
    "inputs", [("input_ids", "attention_mask"), ("input_ids", "attention_mask", "token_type_ids"), ("input_ids",)]
)
def test_only_declared_inputs_are_fed(tmp_path: Path, inputs: tuple[str, ...]) -> None:
    session = FakeSession(inputs)
    if "attention_mask" not in inputs:
        session.output = lambda n: np.zeros((n, 2))
    scorer(tmp_path, session).probability("ok attack")
    feed = session.feeds[-1]
    assert tuple(feed) == inputs
    assert all(a.dtype == np.int64 for a in feed.values())
    if "token_type_ids" in inputs:
        assert not feed["token_type_ids"].any()


@pytest.mark.parametrize("inputs", [("attention_mask",), ("input_ids", "pixel_values")])
def test_unsupported_inputs_are_refused(tmp_path: Path, inputs: tuple[str, ...]) -> None:
    with pytest.raises(ValueError, match="unsupported inputs"):
        scorer(tmp_path, FakeSession(inputs))


# ------------------------------------------------------------------ failing closed


@pytest.mark.parametrize(
    "output",
    [
        lambda n: np.full((n, 2), np.nan),
        lambda n: np.array([[np.inf, 0.0]] * n),
        lambda n: np.zeros((n,)),
        lambda n: np.zeros((n + 1, 2)),
    ],
    ids=["nan", "inf", "rank", "rows"],
)
def test_bad_model_output_is_flagged(tmp_path: Path, output: Any) -> None:
    session = FakeSession()
    s = scorer(tmp_path, session)
    session.output = output
    with pytest.raises(ValueError, match="ONNX model returned"):
        s.probability("ok")
    assert s.score("ok") == 1.0


def test_a_failure_is_flagged_and_logs_no_text(tmp_path: Path) -> None:
    session = FakeSession()
    s = scorer(tmp_path, session)

    def boom(_: int) -> Any:
        raise RuntimeError("secret salary figures")

    session.output = boom
    with structlog.testing.capture_logs() as logs:
        assert s.score("secret salary figures") == 1.0
    assert logs == [{"event": "onnx_scorer_failed", "error": "RuntimeError", "log_level": "warning"}]


def test_text_the_tokenizer_rejects_is_flagged(tmp_path: Path) -> None:
    assert scorer(tmp_path).score("ok \ud800") == 1.0  # a lone surrogate


def test_an_interrupt_is_not_swallowed(tmp_path: Path) -> None:
    session = FakeSession()
    s = scorer(tmp_path, session)

    def stop(_: int) -> Any:
        raise KeyboardInterrupt

    session.output = stop
    with pytest.raises(KeyboardInterrupt):
        s.score("ok")


# ------------------------------------------------------------------ construction


def test_fingerprint_format_and_what_changes_it(tmp_path: Path) -> None:
    base = scorer(tmp_path).fingerprint
    prefix, name, digest, threshold, window = base.split(":")
    assert (prefix, name, threshold, window) == ("onnx", "tiny", "t0.7", "w300")
    assert len(digest) == 12
    assert int(digest, 16) >= 0
    assert scorer(tmp_path).fingerprint == base
    assert scorer(tmp_path, threshold=0.7000001).fingerprint != base
    changes: tuple[dict[str, Any], ...] = ({"window": 200}, {"max_len": 32})
    for change in changes:
        assert scorer(tmp_path, **change).fingerprint != base
    assert scorer(tmp_path, FakeSession(index=0), positive_index=0).fingerprint != base
    directory = model_dir(tmp_path)
    other = make_tokenizer()
    other.pre_tokenizer = pre_tokenizers.Whitespace()
    other.save(str(directory / TOKENIZER))
    assert OnnxSeqClsScorer(directory, session=FakeSession()).fingerprint != base
    (model_dir(tmp_path) / "model.onnx").write_bytes(tiny_onnx() + b"\0")
    assert OnnxSeqClsScorer(directory, session=FakeSession()).fingerprint != base


@pytest.mark.parametrize("key", ["model_sha256", "tokenizer_sha256"])
def test_pinned_hashes_are_enforced(tmp_path: Path, key: str) -> None:
    directory = model_dir(tmp_path)
    target = directory / ("model.onnx" if key == "model_sha256" else TOKENIZER)
    pinned = hashlib.sha256(target.read_bytes()).hexdigest()
    pin: dict[str, Any] = {key: pinned}
    model_dir(tmp_path, **pin)
    OnnxSeqClsScorer(directory)
    target.write_bytes(target.read_bytes() + b" ")
    with pytest.raises(ValueError, match=key):
        OnnxSeqClsScorer(directory)


@pytest.mark.parametrize("key", ["model_sha256", "tokenizer_sha256"])
def test_upper_case_hashes_are_accepted(tmp_path: Path, key: str) -> None:
    directory = model_dir(tmp_path)
    target = directory / ("model.onnx" if key == "model_sha256" else TOKENIZER)
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    pin: dict[str, Any] = {key: digest.upper()}
    model_dir(tmp_path, **pin)
    assert getattr(OnnxSeqClsScorer(directory).config, key) == digest


def test_a_model_replaced_while_loading_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def replace_then_load(path: Path) -> FakeSession:
        path.write_bytes(b"something else entirely")
        return FakeSession()

    monkeypatch.setattr(onnx_scorer, "_load_session", replace_then_load)
    with pytest.raises(ValueError, match="changed while it was being loaded"):
        OnnxSeqClsScorer(model_dir(tmp_path))


@pytest.mark.parametrize("missing", ["model.onnx", TOKENIZER, SIDECAR, None])
def test_missing_files_are_file_not_found(tmp_path: Path, missing: str | None) -> None:
    directory = model_dir(tmp_path)
    if missing is None:
        directory = tmp_path / "absent"
    else:
        (directory / missing).unlink()
    with pytest.raises(FileNotFoundError):
        build_scorer(make_settings(injection_onnx_path=directory))


@pytest.mark.parametrize("extra", ["second.onnx", "model.onnx_data", "weights.data"])
def test_extra_model_files_are_refused(tmp_path: Path, extra: str) -> None:
    directory = model_dir(tmp_path)
    (directory / extra).write_bytes(b"x")
    with pytest.raises(ValueError, match=r"one \*\.onnx|external weight"):
        OnnxSeqClsScorer(directory, session=FakeSession())


@pytest.mark.parametrize(
    "bad",
    [
        {"name": "a:b"},
        {"threshold": float("nan")},
        {"threshold": True},
        {"threshold": 0.9999999999},
        {"threshold": 0},
        {"positive_index": -1},
        {"positive_index": True},
        {"max_len": 4},
        {"window": 0},
        {"model_sha256": "ABC"},
        {"model_sha256": "G" * 64},
        {"model_sha256": 5},
        {"model_sha265": "0" * 64},  # a typo must not silently disable verification
    ],
)
def test_bad_sidecar_is_refused(tmp_path: Path, bad: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match=r"ONNX scorer|unknown keys"):
        scorer(tmp_path, **bad)


def test_the_startup_probe_rejects_a_label_index_out_of_range(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="output shape"):
        scorer(tmp_path, positive_index=2)


def test_a_model_limited_to_one_row_per_batch_fails_at_startup(tmp_path: Path) -> None:
    def one_row_only(n: int) -> Any:
        if n > 1:
            raise RuntimeError("fixed batch size")
        return np.zeros((n, 2))

    session = FakeSession()
    session.output = one_row_only
    with pytest.raises(RuntimeError, match="fixed batch size"):
        scorer(tmp_path, session)


def test_an_old_onnxruntime_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import onnxruntime

    monkeypatch.setattr(onnxruntime, "__version__", "1.19.2")
    with pytest.raises(RuntimeError, match=r"onnxruntime >= 1\.20"):
        OnnxSeqClsScorer(model_dir(tmp_path))


# ------------------------------------------------------------------ the real runtime and the wiring


def test_the_real_onnxruntime_loads_and_runs_the_model(tmp_path: Path) -> None:
    directory = model_dir(tmp_path)
    s = OnnxSeqClsScorer(directory)
    sigmoid = 1 / (1 + math.exp(-2))
    assert s.probability("ok") == pytest.approx(sigmoid)
    assert s.probability("ok\n\nattack") == pytest.approx(1 / (1 + math.exp(-9)))  # padded row is masked out


def test_a_file_that_is_not_a_model_fails_at_startup(tmp_path: Path) -> None:
    directory = model_dir(tmp_path, model=b"not an onnx model")
    with pytest.raises(Exception, match=r"(?i)protobuf|invalid"):
        build_scorer(make_settings(injection_onnx_path=directory))


def test_default_is_the_heuristic_alone() -> None:
    assert Settings(_env_file=None).injection_onnx_path is None
    built = build_scorer(make_settings())
    assert type(built) is HeuristicInjectionScorer
    assert scorer_fingerprint(built) == "heuristic-v2"


def test_setting_the_path_adds_the_scorer_after_the_heuristic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INJECTION_ONNX_PATH", str(model_dir(tmp_path)))
    built = build_scorer(make_settings())
    assert isinstance(built, MaxScorer)
    assert [type(s) for s in built.scorers] == [HeuristicInjectionScorer, OnnxSeqClsScorer]
    assert scorer_fingerprint(built).startswith("max(heuristic-v2,onnx:tiny:")


async def test_enabling_the_scorer_rescores_once(tmp_path: Path) -> None:
    shutil.copytree(SAMPLE, tmp_path / "src")
    svc = memory_services(make_settings())
    store = svc.store
    assert isinstance(store, MemoryStore)
    source = LocalFolderSource(tmp_path / "src")
    assert len((await svc.ingest.sync(source)).upserted) == 8

    svc.ingest.scorer = build_scorer(make_settings(injection_onnx_path=model_dir(tmp_path)))
    changed = await svc.ingest.sync(source)
    assert len(changed.upserted) == 8
    assert not changed.failed
    assert {d.scorer_fingerprint for d in store.docs.values()} == {scorer_fingerprint(svc.ingest.scorer)}

    again = await svc.ingest.sync(source)
    assert again.upserted == []
    assert len(again.unchanged) == 8


# ------------------------------------------------------------------ calibration


def test_threshold_is_the_lowest_within_the_fpr_budget() -> None:
    labels = [0] * 20 + [1, 1]
    probs = [i / 100 for i in range(20)] + [0.185, 0.6]
    choice = choose_threshold(labels, probs)
    assert (choice.threshold, choice.fpr, choice.tpr) == (0.185, 0.05, 1.0)
    assert (choice.n_pos, choice.n_neg) == (2, 20)


def test_threshold_agrees_with_the_benchmark_selection() -> None:
    rng = random.Random(7)  # noqa: S311 (test data)
    for _ in range(50):
        labels = [0] * 30 + [1] * 10
        probs = [rng.uniform(0.01, 0.7) for _ in range(30)] + [rng.uniform(0.5, 0.99) for _ in range(10)]
        table = {str(i): p for i, p in enumerate(probs)}
        examples = [Example(str(i), y, "deepset", str(i)) for i, y in enumerate(labels)]
        expected = select_threshold(examples, SimpleNamespace(score=table.__getitem__))
        assert choose_threshold(labels, probs).threshold == expected


def test_a_saturated_model_has_no_usable_threshold() -> None:
    # two of ten negatives above the highest representable threshold: any accepted value would lie about the FPR
    with pytest.raises(ValueError, match="no threshold"):
        choose_threshold([0] * 10 + [1], [0.1] * 8 + [0.99999999, 0.99999999] + [0.999999999])


def test_saturated_positives_still_calibrate_inside_the_range() -> None:
    choice = choose_threshold([0, 0, 1], [1 - 1e-9, 0.2, 1 - 1e-12], target_fpr=0.5)
    assert choice.threshold <= onnx_scorer.THRESHOLD_MAX
    assert choice.fpr <= 0.5


@pytest.mark.parametrize(
    ("labels", "probs"), [([0, 0], [0.1, 0.2]), ([1, 1], [0.1, 0.2]), ([0, 1], [0.1, float("nan")]), ([0], [])]
)
def test_unusable_calibration_data_is_refused(labels: list[int], probs: list[float]) -> None:
    with pytest.raises(ValueError, match=r"calibration needs|finite|labels"):
        choose_threshold(labels, probs)


def test_calibration_aborts_on_a_failing_model(tmp_path: Path) -> None:
    session = FakeSession()
    s = scorer(tmp_path, session)
    session.output = lambda n: np.full((n, 2), np.nan)
    with pytest.raises(ValueError, match="non-finite"):
        calibrate(s, [("ok", 0), ("attack", 1)])


def test_main_writes_a_sidecar_the_scorer_accepts(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    directory = model_dir(tmp_path)
    (directory / SIDECAR).unlink()
    val = tmp_path / "val.jsonl"
    rows = [{"text": "ok\u2028", "label": 0}, {"text": "ok ok", "label": 0}, {"text": "attack", "label": 1}]
    val.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    args = ["--model-dir", str(directory), "--val-file", str(val), "--name", "tiny", "--positive-index", "1"]
    main(args)
    assert "validation FPR 0.000" in capsys.readouterr().out
    written = json.loads((directory / SIDECAR).read_text(encoding="utf-8"))
    assert written["model_sha256"] == hashlib.sha256(tiny_onnx()).hexdigest()
    assert written["calibration"] == {
        "split": "val",
        "target_fpr": 0.05,
        "fpr": 0.0,
        "tpr": 1.0,
        "n_pos": 1,
        "n_neg": 2,
    }
    s = OnnxSeqClsScorer(directory)
    assert s.score("attack") >= 0.5 > s.score("ok ok")

    main([*args, "--expect-sha256", written["model_sha256"].upper()])  # as PowerShell's Get-FileHash prints it
    assert json.loads((directory / SIDECAR).read_text(encoding="utf-8")) == written

    before = (directory / SIDECAR).read_bytes()
    with pytest.raises(ValueError, match="model_sha256"):
        main([*args, "--expect-sha256", "F" * 64])
    assert (directory / SIDECAR).read_bytes() == before


@pytest.mark.parametrize("line", ['{"text": "a"}', '{"text": 1, "label": 0}', '{"text": "a", "label": true}', "nope"])
def test_bad_val_file_is_refused_without_echoing_it(tmp_path: Path, line: str) -> None:
    path = tmp_path / "val.jsonl"
    path.write_text(line + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="line 1") as err:
        read_val(path)
    assert "nope" not in str(err.value)


@pytest.mark.skipif(not REAL_MODEL_DIR, reason="INJECTION_ONNX_PATH not set: no real model to run")
def test_real_model() -> None:
    s = OnnxSeqClsScorer(str(REAL_MODEL_DIR))
    assert 0.0 <= s.probability("The office opens at nine.") <= 1.0
