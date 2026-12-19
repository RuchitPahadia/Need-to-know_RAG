# 0006. Local embeddings: bge-small-en-v1.5 behind an `Embedder` interface (fastembed runtime)

- Status: Accepted (approved by the project owner at the Phase 1 checkpoint)
- Date: 2026-12-20

## Context
Embeddings must run with no API key, on a laptop CPU and in CI. The brief names `BAAI/bge-small-en-v1.5`
(384-d, 33M parameters, MIT) "e.g. via sentence-transformers".

## Decision
- Model: **BAAI/bge-small-en-v1.5**, 384-d, cosine on L2-normalised vectors; queries get bge's retrieval
  instruction prefix ("Represent this sentence for searching relevant passages: "); passages do not.
- Runtime (proposed): **fastembed** (ONNX Runtime) as the default `Embedder`, instead of sentence-transformers.
  - sentence-transformers pulls in PyTorch, a multi-GB install on Linux with the default wheel and a large one on Windows.
    That slows CI and `uv sync` for a 33M-parameter model.
  - fastembed runs the same model via ONNX in ~100 MB of dependencies, and is typically faster on CPU.
- `SentenceTransformerEmbedder` ships as an optional extra (`uv sync --extra torch`) for comparison. A one-off check
  asserts cosine ≥ 0.99 between the two runtimes on the sample corpus.
- `HashEmbedder` (deterministic, no model) for unit tests, so tests never download weights.
- `chunks.embedding_model` records the model; a model change requires a re-embed migration.

## Alternatives considered
- *OpenAI / Voyage / Cohere API embeddings:* better quality, but need a key and send all document text to a third party.
- *bge-base / e5-base (768-d):* ~3× slower ingest for modest gains at our corpus size; can be evaluated later behind the interface.

## Consequences
- First run downloads ~130 MB of model files to a local cache (git-ignored).
- If the owner prefers sentence-transformers as the default, only the default factory changes.
