"""Groundedness scoring of answers against the sources actually sent to the model (plan D13, M13, M13v).

The real scorer is HHEM-2.1-Open through its community ONNX export. It is indicative only (never a gate) and loads
only when `eval/hhem_pin.json` pins every byte it reads. onnxruntime and tokenizers are imported lazily; torch and
transformers are never imported.

Pin file schema (every field required and non-empty)::

    {
      "repo": "<hugging face repo id>",
      "commit_sha": "<40 hex chars>",
      "files": {"model.onnx": "<sha256>", "tokenizer.json": "<sha256>", "<every other file read>": "<sha256>"},
      "prompt_template": "<text holding {premise} and {hypothesis} exactly once each>",
      "truncation": {"max_tokens": 1024, "premise_overflow": "windows"},
      "tokenizer": {"add_special_tokens": true},
      "min_onnxruntime": "1.20.0"
    }
"""

from __future__ import annotations

import hashlib
import html
import importlib
import json
import math
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

import numpy as np

from eval.answer_match import strip_list_markers
from eval.detectors import auroc

PIN_PATH = Path(__file__).resolve().parent / "hhem_pin.json"
MODEL_DIR_ENV = "NKRAG_HHEM_DIR"
SUPPORTED_AT = 0.5  # uncalibrated cut, indicative only
MIN_VALIDITY_AUROC = 0.80
# Fewer pairs than this decide nothing. With 10 originals and 10 swaps a chance-level scorer reaches an AUROC of 0.80
# about 1 time in 100, and the standard error at 0.80 is about 0.10 (Hanley-McNeil), so the lower bound stays above
# chance; with 5 pairs it does not. Higher would leave a --quick run (10 questions) no room at all.
MIN_VALIDITY_PAIRS = 10
MAX_TOKENS = 1024

_MARKER = re.compile(r"\[\s*S\d+(?:\s*,\s*S\d+)*\s*\]")
_SPACE_BEFORE_PUNCT = re.compile(r"[ \t]+([.,;:!?])")
# a sentence end that is not a common abbreviation ("No." only before a number), or a line break
_SENTENCE_END = re.compile(
    r"(?<=[.!?])(?<!\be\.g\.)(?<!\bi\.e\.)(?<!\bvs\.)(?<!\bDr\.)(?<!\bMr\.)(?<!\bMrs\.)(?<!\bMs\.)"
    r"(?!(?<=\b[Nn]o\.)\s+\d)\s+|\n+"
)
_WORD = re.compile(r"\w+")
_PIECE = re.compile(r"\S{1,64}")  # a word; a very long unbroken run is cut so it can still be windowed
_PLACEHOLDER = re.compile(r"\{(premise|hypothesis)\}")
_HEX40 = re.compile(r"[0-9a-f]{40}")
_HEX64 = re.compile(r"[0-9a-f]{64}")


class GroundednessUnavailable(RuntimeError):
    """The scorer cannot be used (no pin, missing or altered files, unusable model). The message carries no content."""


class GroundednessScorer(Protocol):
    name: str

    def score(self, premise: str, hypothesis: str) -> float | None:
        """Support for `hypothesis` in `premise`, in [0, 1]; None = not measured."""
        ...


class NoopScorer:
    name = "none"

    def score(self, premise: str, hypothesis: str) -> float | None:
        return None


class FakeGroundedness:
    """Deterministic stand-in: the share of hypothesis tokens that occur in the premise."""

    name = "fake"

    def score(self, premise: str, hypothesis: str) -> float | None:
        wanted = _WORD.findall(hypothesis.lower())
        if not wanted:
            return None
        have = set(_WORD.findall(premise.lower()))
        return sum(t in have for t in wanted) / len(wanted)


# ------------------------------------------------------------------ answers


def strip_markers(text: str) -> str:
    return _SPACE_BEFORE_PUNCT.sub(r"\1", _MARKER.sub("", text)).strip()


def split_sentences(text: str) -> list[str]:
    """HTML entities decoded (served answers are escaped, sources are not), `[S#]` and list markers removed, then
    split at sentence ends and line breaks. Pieces with no word are dropped."""
    plain = strip_list_markers(strip_markers(html.unescape(text)))
    parts = (p.strip() for p in _SENTENCE_END.split(plain))
    return [p for p in parts if _WORD.search(p)]


@dataclass(frozen=True)
class AnswerGrounding:
    kind: str  # cited | uncited | refused
    sentence_scores: tuple[float, ...]  # empty when refused or not measured


@dataclass(frozen=True)
class GroundednessSummary:
    n_cited: int
    n_uncited: int
    n_refused: int
    n_unscored: int  # non-refused answers without any score
    n_sentences: int
    mean: float | None
    fraction_supported: float | None


def _best(scorer: GroundednessScorer, premises: Sequence[str], hypothesis: str) -> float | None:
    scores = [s for p in premises if (s := scorer.score(p, hypothesis)) is not None]
    return max(scores) if scores else None


def score_answer(
    scorer: GroundednessScorer,
    answer: str,
    cited_handles: Sequence[str],
    sources: Mapping[str, str],
    *,
    refused: bool = False,
) -> AnswerGrounding:
    """Score each sentence against each cited source that was actually sent and keep the maximum.

    `sources` maps handle -> text as sent. An answer citing none of them is scored against every sent source, one at a
    time (never concatenated, so nothing is truncated away).
    """
    sentences = split_sentences(answer)
    if refused:
        return AnswerGrounding("refused", ())
    cited = [sources[h] for h in dict.fromkeys(cited_handles) if h in sources]
    premises = cited or list(sources.values())
    scores = (_best(scorer, premises, s) for s in sentences)
    return AnswerGrounding("cited" if cited else "uncited", tuple(s for s in scores if s is not None))


def summarise(results: Sequence[AnswerGrounding]) -> GroundednessSummary:
    """Sentence-level mean and fraction >= SUPPORTED_AT, with the cited/uncited/refused answer split."""
    scores = [s for r in results for s in r.sentence_scores]
    kinds = [r.kind for r in results]
    return GroundednessSummary(
        n_cited=kinds.count("cited"),
        n_uncited=kinds.count("uncited"),
        n_refused=kinds.count("refused"),
        n_unscored=sum(r.kind != "refused" and not r.sentence_scores for r in results),
        n_sentences=len(scores),
        mean=sum(scores) / len(scores) if scores else None,
        fraction_supported=sum(s >= SUPPORTED_AT for s in scores) / len(scores) if scores else None,
    )


# ------------------------------------------------------------------ validity control (M13v)


@dataclass(frozen=True)
class Perturbation:
    """An extractive-good answer on `premise`, and a swap of its key fact for a corpus value not in that premise."""

    premise: str
    answer: str
    fact: str
    replacement: str


@dataclass(frozen=True)
class Validity:
    auroc: float | None
    n_pairs: int
    n_skipped: int

    @property
    def sufficient(self) -> bool:
        return self.n_pairs >= MIN_VALIDITY_PAIRS

    @property
    def valid(self) -> bool:
        return self.sufficient and self.auroc is not None and self.auroc >= MIN_VALIDITY_AUROC

    @property
    def label(self) -> str:
        """VALID, INVALID, or INSUFFICIENT (too few pairs to say either)."""
        if not self.sufficient:
            return "INSUFFICIENT"
        return "VALID" if self.valid else "INVALID"

    @property
    def summary(self) -> str:
        """The report cell: the label never appears without the number of pairs behind it."""
        area = "n/a" if self.auroc is None else f"{self.auroc:.2f}"
        need = "" if self.sufficient else f", need {MIN_VALIDITY_PAIRS}"
        return f"{self.label} (AUROC {area}, n_pairs={self.n_pairs}{need}, skipped {self.n_skipped})"


def _whole(term: str, flags: int = 0) -> re.Pattern[str]:
    """`term` as a whole word or number: "27" is not found inside "127" or "3.27"."""
    return re.compile(rf"(?<!\w)(?<!\d[.,]){re.escape(term)}(?!\w)(?![.,]\d)", flags)


def validity_check(scorer: GroundednessScorer, items: Sequence[Perturbation]) -> Validity:
    """AUROC of original over perturbed scores, on the sentences holding the fact (the lowest of them).

    A pair is skipped when the swap proves nothing: the fact is not in the answer, the replacement equals it or is
    itself in the premise (so the perturbed answer may be supported), or the scorer returns no score.
    """
    labels: list[int] = []
    scores: list[float] = []
    skipped = 0
    for item in items:
        fact = _whole(item.fact)
        holding = [s for s in split_sentences(item.answer) if item.fact and fact.search(s)]
        new = item.replacement.strip()
        if (
            not holding
            or not new
            or new.lower() == item.fact.lower()
            or _whole(new, re.IGNORECASE).search(item.premise)
        ):
            skipped += 1
            continue
        original = [scorer.score(item.premise, s) for s in holding]
        swapped = [scorer.score(item.premise, fact.sub(new.replace("\\", "\\\\"), s)) for s in holding]
        ok_original = [x for x in original if x is not None]
        ok_swapped = [x for x in swapped if x is not None]
        if len(ok_original) != len(holding) or len(ok_swapped) != len(holding):
            skipped += 1
            continue
        labels += [1, 0]
        scores += [min(ok_original), min(ok_swapped)]
    return Validity(auroc=auroc(labels, scores), n_pairs=len(labels) // 2, n_skipped=skipped)


# ------------------------------------------------------------------ HHEM (ONNX)


@dataclass(frozen=True)
class Pin:
    repo: str
    commit_sha: str
    files: dict[str, str]
    prompt_template: str
    max_tokens: int
    add_special_tokens: bool
    min_onnxruntime: str


def _empty(value: object) -> bool:
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, dict):
        return not value or any(_empty(v) for v in value.values())
    if isinstance(value, list):
        return not value or any(_empty(v) for v in value)
    return value is None


def load_pin(path: Path = PIN_PATH) -> Pin:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise GroundednessUnavailable(f"HHEM pin file is absent or unreadable: {path.name}") from None
    if not isinstance(raw, dict) or _empty(raw):
        raise GroundednessUnavailable("HHEM pin is empty or has an empty field")
    try:
        files = {str(k): str(v).lower() for k, v in raw["files"].items()}
        max_tokens = raw["truncation"]["max_tokens"]
        overflow = raw["truncation"]["premise_overflow"]
        add_special = raw["tokenizer"]["add_special_tokens"]
        pin = Pin(
            repo=str(raw["repo"]),
            commit_sha=str(raw["commit_sha"]).lower(),
            files=files,
            prompt_template=str(raw["prompt_template"]),
            max_tokens=max_tokens,
            add_special_tokens=add_special,
            min_onnxruntime=str(raw["min_onnxruntime"]),
        )
    except (KeyError, TypeError, AttributeError):
        raise GroundednessUnavailable("HHEM pin is missing a required field") from None
    if not _HEX40.fullmatch(pin.commit_sha):
        raise GroundednessUnavailable("HHEM pin commit_sha is not a full commit hash")
    if not {"model.onnx", "tokenizer.json"} <= set(files) or not all(_HEX64.fullmatch(h) for h in files.values()):
        raise GroundednessUnavailable("HHEM pin needs a sha256 for model.onnx, tokenizer.json and every file")
    for name in files:
        rel = PurePosixPath(name)
        if rel.is_absolute() or ".." in rel.parts or ":" in name or "\\" in name:
            raise GroundednessUnavailable("HHEM pin file names must be relative paths inside the model directory")
    if sorted(_PLACEHOLDER.findall(pin.prompt_template)) != ["hypothesis", "premise"]:
        raise GroundednessUnavailable("HHEM prompt_template needs {premise} and {hypothesis} exactly once each")
    if type(max_tokens) is not int or max_tokens < 1 or type(add_special) is not bool or overflow != "windows":
        raise GroundednessUnavailable("HHEM pin truncation or tokenizer settings are not supported")
    return pin


def _read_verified(model_dir: Path, pin: Pin) -> dict[str, bytes]:
    """Each pinned file is read once; the bytes that were hashed are the bytes that get used."""
    out = {}
    for name, digest in pin.files.items():
        try:
            data = (model_dir / name).read_bytes()
        except OSError:
            raise GroundednessUnavailable(f"HHEM file is missing: {name}") from None
        if hashlib.sha256(data).hexdigest() != digest:
            raise GroundednessUnavailable(f"HHEM file does not match its pinned sha256: {name}")
        out[name] = data
    return out


def _version(text: str) -> tuple[int, ...]:
    parts = [int(m.group()) for p in text.split(".")[:3] if (m := re.match(r"\d+", p))]
    return tuple(parts + [0] * (3 - len(parts)))


class HHEMOnnxScorer:
    """HHEM-2.1-Open on onnxruntime. `session` and `tokenizer` are injectable; the pin and files are always verified.

    A premise too long for `max_tokens` is scored in overlapping windows (maximum wins), so the hypothesis is never
    truncated. If the hypothesis alone leaves no room, the pair is not measured (None).
    """

    name = "hhem"

    def __init__(
        self,
        model_dir: str | Path,
        max_tokens: int = MAX_TOKENS,
        session: Any = None,
        tokenizer: Any = None,
        *,
        pin_path: Path = PIN_PATH,
    ) -> None:
        self.pin = load_pin(pin_path)
        files = _read_verified(Path(model_dir), self.pin)
        self.max_tokens = min(max_tokens, self.pin.max_tokens)
        try:
            if tokenizer is None:
                tokenizers = importlib.import_module("tokenizers")
                tokenizer = tokenizers.Tokenizer.from_str(files["tokenizer.json"].decode("utf-8"))
                # a saved truncation or padding setting would silently cut the hypothesis off or add attended pads
                tokenizer.no_truncation()
                tokenizer.no_padding()
            if session is None:
                ort = importlib.import_module("onnxruntime")
                if _version(ort.__version__) < _version(self.pin.min_onnxruntime):
                    raise GroundednessUnavailable(f"HHEM needs onnxruntime >= {self.pin.min_onnxruntime}")
                session = ort.InferenceSession(files["model.onnx"], providers=["CPUExecutionProvider"])
            self._inputs = [i.name for i in session.get_inputs()]
        except GroundednessUnavailable:
            raise
        except Exception as exc:  # missing package or unloadable file: callers catch only our class
            raise GroundednessUnavailable(f"HHEM could not be loaded ({type(exc).__name__})") from None
        self._tokenizer = tokenizer
        self._session = session
        unknown = set(self._inputs) - {"input_ids", "attention_mask", "token_type_ids"}
        if unknown or "input_ids" not in self._inputs:
            raise GroundednessUnavailable("HHEM model declares unexpected inputs")

    def _encode(self, premise: str, hypothesis: str) -> list[int]:
        values = {"premise": premise, "hypothesis": hypothesis}
        # one pass over the template: braces or placeholder text inside a chunk are never expanded
        text = _PLACEHOLDER.sub(lambda m: values[m.group(1)], self.pin.prompt_template)
        return list(self._tokenizer.encode(text, add_special_tokens=self.pin.add_special_tokens).ids)

    def _windows(self, premise: str, hypothesis: str) -> list[list[int]]:
        whole = self._encode(premise, hypothesis)
        if len(whole) <= self.max_tokens:
            return [whole]
        spans = [m.span() for m in _PIECE.finditer(premise)]
        out: list[list[int]] = []
        start = 0
        while start < len(spans):
            low, high, best = start + 1, len(spans), None
            while low <= high:  # longest run of words from `start` that still fits
                mid = (low + high) // 2
                ids = self._encode(premise[spans[start][0] : spans[mid - 1][1]], hypothesis)
                if len(ids) <= self.max_tokens:
                    best, low = (mid, ids), mid + 1
                else:
                    high = mid - 1
            if best is None:
                return []
            end, ids = best
            out.append(ids)
            if end >= len(spans):
                break
            start = max(start + 1, end - (end - start) // 5)  # overlap so a fact on a boundary is seen whole
        return out

    def _run(self, ids: list[int]) -> float:
        row = np.array([ids], dtype=np.int64)
        arrays = {"input_ids": row, "attention_mask": np.ones_like(row), "token_type_ids": np.zeros_like(row)}
        logits = np.asarray(self._session.run(None, {n: arrays[n] for n in self._inputs})[0], dtype=np.float64)
        if logits.ndim != 3 or logits.shape[2] < 2:
            raise GroundednessUnavailable("HHEM model returned an unexpected output shape")
        first = logits[0, 0, :]
        exp = np.exp(first - first.max())
        score = float(exp[1] / exp.sum())
        if math.isnan(score):
            raise GroundednessUnavailable("HHEM model returned a non-numeric score")
        return score

    def score(self, premise: str, hypothesis: str) -> float | None:
        windows = self._windows(premise, hypothesis)
        return max(self._run(ids) for ids in windows) if windows else None


def build_groundedness(name: str, model_dir: str | Path | None = None) -> GroundednessScorer:
    """`none`, `fake` or `hhem` (model files from `model_dir`, else $NKRAG_HHEM_DIR)."""
    if name == "none":
        return NoopScorer()
    if name == "fake":
        return FakeGroundedness()
    if name == "hhem":
        directory = model_dir or os.environ.get(MODEL_DIR_ENV)
        if not directory:
            raise GroundednessUnavailable(f"HHEM model directory not set ({MODEL_DIR_ENV})")
        return HHEMOnnxScorer(directory)
    raise ValueError(f"unknown groundedness scorer {name!r}")
