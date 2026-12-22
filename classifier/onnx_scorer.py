"""Optional ONNX sequence-classification injection scorer (plan D14). Default off: INJECTION_ONNX_PATH enables it.

The model directory is supplied by the operator; nothing here downloads. It holds exactly one `*.onnx` file,
`tokenizer.json` and the sidecar `onnx_scorer.json`::

    {
      "name": "<letters, digits, . _ ->",
      "threshold": 0.73,          // raw probability that maps to the shared flag score 0.5
      "positive_index": 1,        // output label that means "injection"
      "max_len": 512,             // tokens per model row, special tokens included
      "window": 300,              // characters per text window (classifier.learned.windows)
      "model_sha256": "<64 hex>",       // optional
      "tokenizer_sha256": "<64 hex>",   // optional
      "calibration": {...}              // optional, written by classifier.calibrate_onnx, not read here
    }

Text is cut into windows, each window is tokenised (a window longer than `max_len` tokens becomes several
overlapping rows, so nothing is silently cut off), and the score is the maximum over all rows, rescaled so that
`threshold` lands on 0.5.

Hashing and loading. `tokenizer.json` is read once and the hashed bytes are the bytes used. The model is different:
it is hashed as a stream and then opened by onnxruntime by path, because an InferenceSession built from bytes keeps
those bytes alive next to its own copy of the weights (several hundred extra MB for a DeBERTa-base export). The gap
this leaves: a file swapped between hashing and loading would be loaded. A size/mtime/inode comparison around the
load catches ordinary replacement, not a deliberate swap-and-restore, so the directory must be writable only by the
operator. `model_sha256` also covers only the `.onnx` file: a model with external weight files is not supported
(the usual names are refused; other names are not detected).

onnxruntime and tokenizers are imported lazily. torch and transformers are never imported, and nothing is unpickled.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from classifier.learned import rescale, windows
from core.logging import get_logger

log = get_logger(__name__)

SIDECAR = "onnx_scorer.json"
TOKENIZER = "tokenizer.json"
MIN_ONNXRUNTIME = "1.20"  # the floor of the `onnx-models` extra
THRESHOLD_MIN = 1e-6  # `rescale` clamps to this range, so a threshold outside it would not mean what it says
THRESHOLD_MAX = 1 - 1e-6
BATCH_ROWS = 16  # bounds memory for a pathological chunk; an ordinary chunk fits in one batch
_INPUTS = frozenset({"input_ids", "attention_mask", "token_type_ids"})
_NAME = re.compile(r"[A-Za-z0-9._-]{1,64}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_EXTERNAL_DATA = ("*.onnx_data", "*.onnx.data", "*.data")
_REQUIRED = ("name", "threshold", "positive_index", "max_len", "window")
_OPTIONAL = ("model_sha256", "tokenizer_sha256", "calibration")


@dataclass(frozen=True)
class OnnxConfig:
    name: str
    threshold: float
    positive_index: int = 1
    max_len: int = 512
    window: int = 300
    model_sha256: str | None = None
    tokenizer_sha256: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _NAME.fullmatch(self.name):
            raise ValueError("ONNX scorer name must be 1-64 letters, digits, '.', '_' or '-'")
        t = self.threshold
        if isinstance(t, bool) or not isinstance(t, (int, float)) or not THRESHOLD_MIN <= t <= THRESHOLD_MAX:
            raise ValueError(f"ONNX scorer threshold must be a number in [{THRESHOLD_MIN}, {THRESHOLD_MAX}]")
        for field, low, high in (("positive_index", 0, 1000), ("max_len", 16, 8192), ("window", 16, 4000)):
            value = getattr(self, field)
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"ONNX scorer {field} must be an integer in [{low}, {high}]")
        for field in ("model_sha256", "tokenizer_sha256"):
            value = getattr(self, field)
            if isinstance(value, str):  # PowerShell's Get-FileHash prints upper case
                value = value.lower()
                object.__setattr__(self, field, value)
            if value is not None and (not isinstance(value, str) or not _HEX64.fullmatch(value)):
                raise ValueError(f"ONNX scorer {field} must be 64 hex characters")


def load_config(path: Path) -> OnnxConfig:
    if not path.is_file():
        raise FileNotFoundError(f"ONNX scorer sidecar not found: {path}")
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"{SIDECAR} must hold a JSON object")
    # an unknown key is refused: a mistyped "model_sha256" would otherwise switch verification off without a word
    unknown = sorted(set(raw) - {*_REQUIRED, *_OPTIONAL})
    missing = [k for k in _REQUIRED if k not in raw]
    if unknown or missing:
        raise ValueError(f"{SIDECAR}: unknown keys {unknown}, missing keys {missing}")
    return OnnxConfig(**{k: v for k, v in raw.items() if k != "calibration"})


def model_file(directory: Path) -> Path:
    """The single `*.onnx` in `directory`."""
    if not directory.is_dir():
        raise FileNotFoundError(f"ONNX model directory not found: {directory}")
    found = sorted(directory.glob("*.onnx"))
    if not found:
        raise FileNotFoundError(f"no *.onnx file in {directory}")
    if len(found) > 1:
        raise ValueError(f"expected exactly one *.onnx file in {directory}, found {len(found)}")
    if any(next(directory.glob(pattern), None) for pattern in _EXTERNAL_DATA):
        raise ValueError(f"external weight files are not supported (they are not covered by model_sha256): {directory}")
    return found[0]


def file_sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _stamp(path: Path) -> tuple[int, int, int]:
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns, stat.st_ino


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(m.group()) for p in text.split(".")[:2] if (m := re.match(r"\d+", p)))


def _load_session(path: Path) -> Any:
    ort = importlib.import_module("onnxruntime")
    if _version(ort.__version__) < _version(MIN_ONNXRUNTIME):
        raise RuntimeError(f"the ONNX scorer needs onnxruntime >= {MIN_ONNXRUNTIME}")
    return ort.InferenceSession(str(path), providers=["CPUExecutionProvider"])


class OnnxSeqClsScorer:
    """`config`, `session` and `tokenizer` are injectable (calibration, tests). Files are always hashed.

    Construction raises on anything wrong (a configured detector must not silently degrade). `score` never raises for
    a model or tokenizer failure: it returns 1.0 (treated as injection). Ingestion stores that 1.0 under the normal
    fingerprint, so a chunk hit by a transient failure stays flagged until its document is ingested again.
    """

    def __init__(
        self,
        model_dir: str | Path,
        *,
        config: OnnxConfig | None = None,
        session: Any = None,
        tokenizer: Any = None,
    ) -> None:
        directory = Path(model_dir)
        model = model_file(directory)
        cfg = config or load_config(directory / SIDECAR)
        tokenizer_path = directory / TOKENIZER
        if not tokenizer_path.is_file():
            raise FileNotFoundError(f"tokenizer not found: {tokenizer_path}")
        tokenizer_bytes = tokenizer_path.read_bytes()
        self.tokenizer_sha256 = hashlib.sha256(tokenizer_bytes).hexdigest()
        if cfg.tokenizer_sha256 not in (None, self.tokenizer_sha256):
            raise ValueError(f"{TOKENIZER} does not match tokenizer_sha256 in {SIDECAR}")
        before = _stamp(model)
        self.model_sha256 = file_sha256(model)
        if cfg.model_sha256 not in (None, self.model_sha256):
            raise ValueError(f"{model.name} does not match model_sha256 in {SIDECAR}")

        if tokenizer is None:
            tokenizers = importlib.import_module("tokenizers")
            tokenizer = tokenizers.Tokenizer.from_str(tokenizer_bytes.decode("utf-8"))
        self._configure(tokenizer, cfg.max_len)
        if session is None:
            session = _load_session(model)
        if _stamp(model) != before:
            raise ValueError(f"{model.name} changed while it was being loaded")

        self.config = cfg
        self._tokenizer = tokenizer
        self._session = session
        self._inputs = [i.name for i in session.get_inputs()]
        if "input_ids" not in self._inputs or set(self._inputs) - _INPUTS:
            raise ValueError(f"ONNX model declares unsupported inputs: {sorted(self._inputs)}")
        # The digest covers everything besides threshold and window (both spelled out) that changes a score.
        digest = hashlib.sha256(
            json.dumps([self.model_sha256, self.tokenizer_sha256, cfg.positive_index, cfg.max_len]).encode()
        ).hexdigest()
        self.fingerprint = f"onnx:{cfg.name}:{digest[:12]}:t{float(cfg.threshold)!r}:w{cfg.window}"
        # One real inference: a wrong label index or output shape must stop startup, not flag every chunk. Two
        # paragraphs of different length make two padded rows, so a model exported for batch size 1 fails here too.
        self.probability("startup probe\n\na second and somewhat longer startup probe paragraph")

    @staticmethod
    def _configure(tokenizer: Any, max_len: int) -> None:
        """Replace whatever truncation and padding tokenizer.json saved."""
        saved = tokenizer.padding or {}
        pad_id, pad_token = saved.get("pad_id"), saved.get("pad_token")
        if pad_id is None:
            found = [(i, t) for t in ("[PAD]", "<pad>") if (i := tokenizer.token_to_id(t)) is not None]
            pad_id, pad_token = found[0] if found else (0, "[PAD]")
        tokenizer.enable_truncation(max_length=max_len, stride=max_len // 4)
        tokenizer.enable_padding(pad_id=pad_id, pad_token=pad_token)

    def _rows(self, text: str) -> list[Any]:
        """One encoding per model row: every text window, plus the overflow rows of any window over `max_len`."""
        pieces = windows(text, size=self.config.window, hard=2 * self.config.window)
        rows: list[Any] = []
        for encoding in self._tokenizer.encode_batch(pieces):
            rows.append(encoding)
            rows.extend(encoding.overflowing)
        return rows

    def _run(self, rows: list[Any]) -> list[float]:
        width = max(len(r.ids) for r in rows)

        def matrix(field: str) -> np.ndarray:
            # rows are padded per encode_batch call; pad again with zeros (masked out) in case widths differ
            out = np.zeros((len(rows), width), dtype=np.int64)
            for i, row in enumerate(rows):
                values = getattr(row, field)
                out[i, : len(values)] = values
            return out

        arrays = {"input_ids": matrix("ids"), "attention_mask": matrix("attention_mask")}
        if "token_type_ids" in self._inputs:
            arrays["token_type_ids"] = np.zeros((len(rows), width), dtype=np.int64)
        feed: Mapping[str, np.ndarray] = {n: arrays[n] for n in self._inputs}
        logits = np.asarray(self._session.run(None, feed)[0], dtype=np.float64)
        index = self.config.positive_index
        if logits.ndim != 2 or logits.shape[0] != len(rows) or logits.shape[1] < max(2, index + 1):
            raise ValueError("ONNX model returned an unexpected output shape")
        if not np.isfinite(logits).all():
            raise ValueError("ONNX model returned a non-finite value")
        exp = np.exp(logits - logits.max(axis=1, keepdims=True))
        return [float(p) for p in exp[:, index] / exp.sum(axis=1)]

    def probability(self, text: str) -> float:
        """Raw positive-label probability, maximum over all rows. Raises on any failure (calibration needs that)."""
        rows = self._rows(text)
        return max(p for i in range(0, len(rows), BATCH_ROWS) for p in self._run(rows[i : i + BATCH_ROWS]))

    def score(self, text: str) -> float:
        try:
            return rescale(self.probability(text), self.config.threshold)
        except BaseException as exc:  # a Rust panic in tokenizers is not an Exception subclass
            if isinstance(exc, (KeyboardInterrupt, SystemExit, GeneratorExit)):
                raise
            # class name only: an error message may quote the text being scored
            log.warning("onnx_scorer_failed", error=type(exc).__name__)
            return 1.0
