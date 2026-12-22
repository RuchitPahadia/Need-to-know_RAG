"""Pick the ONNX scorer's decision threshold on the validation split and write `onnx_scorer.json` (plan D14).

    uv run python -m classifier.calibrate_onnx --model-dir <dir> --name <name> --positive-index 1 --val-file val.jsonl

`--val-file` is JSON lines, {"text": str, "label": 0|1}, and must hold the VALIDATION split only: never pass test
data. For the repository's own split (needs scikit-learn, and the deepset download unless it is cached), run this
Python from the repository root::

    import json
    from classifier.train import build_split

    with open("val.jsonl", "w", encoding="utf-8") as out:
        out.writelines(json.dumps({"text": e.text, "label": e.label}) + "\n" for e in build_split().val)

The threshold is the lowest one whose false-positive rate on these examples is at most --target-fpr, judged through
the same windowed maximum and rescaling that ingestion uses. Nothing is written if no usable threshold exists.
"""

from __future__ import annotations

import argparse
import json
import math
import os
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from classifier.learned import FLAG, rescale
from classifier.onnx_scorer import SIDECAR, THRESHOLD_MAX, THRESHOLD_MIN, OnnxConfig, OnnxSeqClsScorer

TARGET_FPR = 0.05


@dataclass(frozen=True)
class Choice:
    threshold: float
    fpr: float  # realised on the validation examples
    tpr: float
    n_pos: int
    n_neg: int


def choose_threshold(labels: Sequence[int], probabilities: Sequence[float], target_fpr: float = TARGET_FPR) -> Choice:
    if len(labels) != len(probabilities) or any(y not in (0, 1) for y in labels):
        raise ValueError("labels must be 0 or 1, one per probability")
    if not all(math.isfinite(p) for p in probabilities):
        raise ValueError("probabilities must be finite")
    if not 0.0 <= target_fpr <= 1.0:
        raise ValueError("target FPR must be between 0 and 1")
    negatives = [p for y, p in zip(labels, probabilities, strict=True) if y == 0]
    positives = [p for y, p in zip(labels, probabilities, strict=True) if y == 1]
    if not negatives or not positives:
        raise ValueError("calibration needs both positive and negative validation examples")
    # observed values, plus "just above the highest", all inside the range `rescale` can represent
    observed = [*probabilities, math.nextafter(max(probabilities), math.inf)]
    for t in sorted({min(max(p, THRESHOLD_MIN), THRESHOLD_MAX) for p in observed}):
        fpr = sum(rescale(p, t) >= FLAG for p in negatives) / len(negatives)
        if fpr > target_fpr:
            continue
        tpr = sum(rescale(p, t) >= FLAG for p in positives) / len(positives)
        if tpr == 0:
            break  # higher thresholds cannot flag more
        return Choice(t, fpr, tpr, len(positives), len(negatives))
    raise ValueError(f"no threshold in range keeps validation FPR <= {target_fpr} while flagging any positive")


def calibrate(scorer: OnnxSeqClsScorer, val: Sequence[tuple[str, int]], target_fpr: float = TARGET_FPR) -> Choice:
    """`val` is (text, label) pairs. Uses the raw probability, so a failing model aborts instead of scoring 1.0."""
    return choose_threshold([y for _, y in val], [scorer.probability(t) for t, _ in val], target_fpr)


def read_val(path: Path) -> list[tuple[str, int]]:
    out = []
    # split on "\n" only: str.splitlines() would also break on U+2028 inside a JSON string
    for number, line in enumerate(path.read_text(encoding="utf-8").split("\n"), start=1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            text, label = row["text"], row["label"]
        except (ValueError, KeyError, TypeError):
            raise ValueError(f"{path.name} line {number}: expected an object with 'text' and 'label'") from None
        if not isinstance(text, str) or type(label) is not int or label not in (0, 1):
            raise ValueError(f"{path.name} line {number}: 'text' must be a string and 'label' 0 or 1")
        out.append((text, label))
    return out


def write_sidecar(path: Path, config: OnnxConfig, choice: Choice, target_fpr: float) -> None:
    calibration = {"split": "val", "target_fpr": target_fpr, **asdict(choice)}
    del calibration["threshold"]
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({**asdict(config), "calibration": calibration}, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Calibrate the ONNX injection scorer on the validation split.")
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument("--val-file", type=Path, required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--positive-index", type=int, required=True, help="output label that means injection")
    parser.add_argument("--max-len", type=int, default=512)
    parser.add_argument("--window", type=int, default=300)
    parser.add_argument("--target-fpr", type=float, default=TARGET_FPR)
    parser.add_argument("--expect-sha256", help="refuse a model file with a different sha256 (from its publisher)")
    args = parser.parse_args(argv)

    # the threshold here is a placeholder: only raw probabilities are read from this scorer
    config = OnnxConfig(
        args.name,
        0.5,
        positive_index=args.positive_index,
        max_len=args.max_len,
        window=args.window,
        model_sha256=args.expect_sha256,
    )
    val = read_val(args.val_file)
    scorer = OnnxSeqClsScorer(args.model_dir, config=config)
    choice = calibrate(scorer, val, args.target_fpr)
    final = OnnxConfig(
        args.name,
        choice.threshold,
        positive_index=args.positive_index,
        max_len=args.max_len,
        window=args.window,
        model_sha256=scorer.model_sha256,
        tokenizer_sha256=scorer.tokenizer_sha256,
    )
    write_sidecar(args.model_dir / SIDECAR, final, choice, args.target_fpr)
    print(
        f"threshold {choice.threshold!r}: validation FPR {choice.fpr:.3f} ({choice.n_neg} neg), "
        f"TPR {choice.tpr:.3f} ({choice.n_pos} pos)"
    )


if __name__ == "__main__":
    main()
