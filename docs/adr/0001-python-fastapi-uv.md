# 0001. Python 3.11+, FastAPI, uv, ruff, mypy, pytest

- Status: Accepted
- Date: 2026-12-20

## Context
The reference project (Drive_Orchestrator) is TypeScript/Next.js. This project is ML-heavy: local embedding models,
a classifier to fine-tune in week 5, an evaluation harness with statistics. The ML ecosystem (Hugging Face,
ONNX Runtime, scikit-learn, numpy) is Python-first. The target audience is ML/AI engineering roles.

## Decision
- Python ≥ 3.11 supported, **3.12 pinned** in `.python-version` (numpy ≥ 2.5 requires 3.12), managed with **uv** (`pyproject.toml` + committed `uv.lock`).
- **FastAPI** + pydantic v2 for the API; async throughout (psycopg 3 async, OpenFGA async SDK).
- **ruff** (lint + format), **mypy** (`--strict` for `core/`, standard elsewhere), **pytest** (+ pytest-asyncio).
- One repository, one Python project; top-level packages `api`, `worker`, `core`, `eval`, `classifier`.

## Alternatives considered
- *Port the TypeScript stack:* reuses code, but the ML half would be second-class (ONNX in Node, no training story).
- *Poetry / pip-tools:* work, but uv is much faster and manages the Python version too, which helps CI and fresh machines.
- *Flask / Django:* no native async plus typed request models; Django's ORM is unnecessary here.

## Consequences
- Patterns from Drive_Orchestrator are ported, not copied (REUSE.md).
- Strict typing on `core/` catches interface drift between the many swappable implementations.
- Async code makes CPU-bound embedding a hazard on the event loop: embedding runs in a thread pool.
