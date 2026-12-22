# 0007. `LLM` interface; deterministic stub by default, Claude when configured

- Status: Accepted (amended by [0013](0013-local-first-free-llm-stack.md))
- Date: 2026-12-20

## Context
The whole system must run, test and evaluate with no API keys (PRD G4). Generation is also where prompt
injection and citation hallucination live, so it must be swappable and testable with adversarial fakes.

## Decision
- `LLM.answer(question, sources) -> DraftAnswer(text, cited_handles)`.
- **StubLLM (default):** returns the top retrieved chunks verbatim with handles `S1…Sk`. Deterministic, no network.
- **ClaudeLLM:** used only when `LLM_PROVIDER=claude` **and** `ANTHROPIC_API_KEY` is set; otherwise startup falls back
  to the stub with a warning. Default model `claude-opus-5-5`, configurable via `ANTHROPIC_MODEL`
  (`claude-haiku-5-5` is the low-cost option, ~40× cheaper per query; to be decided in week 4 with eval data, PRD Q2).
  Authorized chunks are sent as `document` content blocks with citations enabled; the system prompt marks them as data.
- `HostileFakeLLM` (tests only): tries to cite handles it was not given and to emit links and images. Used to prove
  that server-side citation validation and sanitisation hold.
- Paid API calls never run in CI or `make eval` unless the owner explicitly opts in.

## Alternatives considered
- *Local LLM (llama.cpp / Ollama):* no key, but multi-GB downloads and slow CPU inference make CI and demos painful;
  could be added behind the same interface.
- *LangChain / LlamaIndex:* abstractions over exactly the parts (citations, context assembly) we need to control
  and test precisely; adds dependency surface for little gain.

## Consequences
- The eval's "answer accuracy" with the stub measures retrieval support, not generation (EVALUATION M8).
- Claude sees authorized chunks for one user at a time: a data-processing consideration documented in THREAT_MODEL.
