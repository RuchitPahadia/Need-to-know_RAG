# 0012. LLM answer step stays stub by default; Claude is opt-in and unverified this sprint

- Status: Superseded by [0013](0013-local-first-free-llm-stack.md)
- Date: 2026-12-20

## Context
ADR-0007 established the `LLM` interface with a deterministic `StubLLM` default and a `ClaudeLLM` that runs only
when configured. During this sprint the owner was asked whether to make one live smoke-test call to the Claude API
(`ANTHROPIC_API_KEY` reportedly set). The decision line that came back carried **both** a YES and a NO option and was
therefore ambiguous. The owner was away, so no clarification was possible within the sprint. A smoke test makes a
paid, outward network call, which is not reversible once sent. This ADR records what was actually done and why.

## Decision
- The default answer-step LLM **stays `StubLLM`**. `ClaudeLLM` is used only when `LLM_PROVIDER=claude` **and**
  `ANTHROPIC_API_KEY` is set; otherwise `build_llm` returns the stub (with a warning when `LLM_PROVIDER=claude` but no key is set) (`core/llm.py`,
  `core/config.py:claude_enabled`). No code or config was changed by this ADR.
- **No paid Claude API call or smoke test was made this sprint.** Faced with an ambiguous instruction and the owner
  unavailable, the safe default — not making an irreversible outward, paid call — was taken.
- Enabling Claude later: set `ANTHROPIC_API_KEY`, set `LLM_PROVIDER=claude`, and (optionally) `ANTHROPIC_MODEL`;
  the default model is `claude-opus-5-5` (`claude-haiku-5-5` is the low-cost option, ADR-0007).
- A live smoke test of `ClaudeLLM` remains **pending explicit owner confirmation** before it is run.

## Alternatives considered
- *Run the smoke test on the YES reading:* would confirm the live path end-to-end, but commits a paid, irreversible
  call on an ambiguous instruction with no way to confirm intent. Rejected for this sprint.
- *Change the default to Claude:* contradicts ADR-0007 (G4: the system must run, test and evaluate with no API keys)
  and was never requested. Rejected.

## Consequences
- Eval and CI remain offline and deterministic by default (the eval calls Claude only if the environment enables it); "answer accuracy" with the stub still measures retrieval
  support, not generation (ADR-0007, EVALUATION M8). No sprint spend on the Claude API.
- The live `ClaudeLLM` path stays unverified by a real call. Watch: the first smoke test is an open follow-up that
  needs the owner's explicit go-ahead; the ambiguous YES/NO line should be re-confirmed, not re-guessed.
