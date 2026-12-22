"""Benchmark the configured local LLM server: tokens/s, time to first token and latency percentiles.

    uv run python scripts/bench_llm.py [--runs 5] [--sources 4] [--chunk-chars 1200] [--warmup 1]

A thin wrapper over `cli/llm_tools.py`; it reads LLM_* from the environment / .env.local like the app does and
prints numbers only (never a prompt or a reply). Exit 1 if no run succeeded.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pydantic import ValidationError  # noqa: E402

from cli.llm_tools import bench_llm, format_bench, settings_error_lines  # noqa: E402
from core.config import get_settings  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--runs", type=int, default=5, help="measured requests (default 5)")
    parser.add_argument("--sources", type=int, default=4, help="synthetic chunks per prompt (default 4)")
    parser.add_argument("--chunk-chars", type=int, default=1200, help="characters per chunk (default 1200)")
    parser.add_argument("--warmup", type=int, default=1, help="discarded warm-up requests (default 1)")
    args = parser.parse_args(argv)
    if args.runs < 1 or args.sources < 1 or args.chunk_chars < 50 or args.warmup < 0:
        parser.error("--runs and --sources must be >= 1, --chunk-chars >= 50, --warmup >= 0")
    try:
        settings = get_settings()
    except ValidationError as exc:  # field names and the validators' generic messages only
        print("\n".join(settings_error_lines(exc)), file=sys.stderr)
        return 1
    try:
        summary = asyncio.run(
            bench_llm(settings, runs=args.runs, sources=args.sources, chunk_chars=args.chunk_chars, warmup=args.warmup)
        )
    except ValueError:
        print(
            "the LLM endpoint settings are rejected (check LLM_BASE_URL, LLM_MODEL, LLM_ALLOW_REMOTE)", file=sys.stderr
        )
        return 1
    print("\n".join(format_bench(summary)))
    return 0 if summary.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
