# 0013. Local-first, free LLM stack: no paid key required anywhere

- Status: Accepted
- Date: 2026-12-22
- Supersedes: [0012](0012-llm-answer-step-stub-default-claude-opt-in.md)
- Amends: [0007](0007-llm-interface-stub-default.md)
- Related: [0014](0014-remote-llm-egress-and-gemini-eval-judge.md) (egress policy and the Gemini eval judge),
  [the implementation plan](../plans/free-local-stack.md), [the research report](../research/free-local-llm-stack.md)

## Context
The project's goal is to run, test and evaluate with **no Claude, Anthropic or other paid API key anywhere** ($0 running
cost, local-first). ADR-0007 gave the answer step an `LLM` interface with a deterministic `StubLLM` default and an opt-in
`ClaudeLLM`; ADR-0012 recorded that no paid call had been made. The default really is key-free already, but the only
generator that produces real prose is a paid, remote one that has never been called live and has no tests, and the planned
M8 judge was also Claude. That leaves two gaps: no free answer model, and no free way to judge answers.

Constraints: Windows 11, i5-12450H, 7.7 GB RAM, RTX 3050 Laptop with 4 GB VRAM, no Docker, no Ollama installed yet, `uv`,
Python 3.11 compatible, torch not installed. The leak invariant (PRD section 1) must hold for every provider: the model only ever
sees chunks the caller is already allowed to read, and its output is untrusted (THREAT_MODEL T3, T4, TB3, TB4).

Evidence is a deep-research report (copied to `docs/research/free-local-llm-stack.md`, with a do-not-cite list) plus source
reads recorded in the plan. The report's own coverage is partial: nearly all accuracy, speed and memory figures are
vendor-reported and unmeasured here. Anything not yet checked on this machine is marked **to be verified in P1-N** (or the
named lane) below, and no document may present it as measured until that lane has run.

## Decision
These are the decisions D1-D16, D18 and D19 of the plan; D17 is stated separately at the end.

- **D1. One new serving provider, `openai_compat`**, using `httpx` (already a core dependency) against any local
   OpenAI-compatible server (Ollama, llama.cpp `llama-server`). `llm_provider` is `Literal["stub","openai_compat","claude"]`.
   Gemini is **not** a value, so it can structurally never be a serving provider (ADR-0014).
- **D2. Default model tag `qwen3:4b-instruct-2507-q4_K_M`** (about 2.5 GB, Apache-2.0). Never the bare `qwen3:4b`, which is
   now the thinking-only 2507 build. The registry tag is mutable: P1-N records the pulled digest and the Ollama version and
   every eval report header carries them. The choice rests on a shortlist signal only (the report's finding 1: a vendor
   summarisation leaderboard, not cited-QA evidence); whether this model beats a no-documents guess on this corpus is open and
   is measured in the LLM pass.
- **D3. Output contract:** `response_format` with a strict `json_schema` (properties `a_refused`, `b_answer`, `c_citations`;
   Ollama emits schema properties alphabetically, not in declaration order (measured in P1-N), so the prefixes make the model
   write the refusal verdict first; `c_citations.items.enum` = the handles issued for this request; zero sources gives `maxItems: 0` and no enum), schema text also
   embedded in the prompt, temperature 0, fixed seed. The schema guarantees **shape, not faithfulness**; the server-side handle
   check stays the real guard. P1-N verified strict `json_schema` on Ollama `/v1`; the replies are mapped back to
   `refused`, `answer`, `citations` internally. `llm_json_mode` and native `/api/chat` `format` remain the fallbacks.
- **D4. Thinking control:** send `reasoning_effort:"none"` (setting `llm_send_reasoning_effort`, default on); the parser
   tolerates `<think>` blocks, a lone leading `</think>` and code fences. **To be verified in P1-N.**
- **D5. Context budget:** supported default context 4096 tokens. The effective `max_sources` and `require_citations` are derived
   in `core/services.assemble()` from the llm object (not from the provider string): `StubLLM` is never trimmed. Trimming
   happens after quarantine and before handles are issued, so the audit's returned document ids stay exact. The KV-cache and
   VRAM arithmetic (about 3.7 of 4.0 GiB at 4k) was derived; measurements are in
   [the runtime bench](../research/local-runtime-bench.md). A prompt longer than the context is not silently truncated: Ollama
   answers HTTP 400 (measured in P1-N), which surfaces as `LLMUnavailable`. A prompt that fits but leaves too little room
   to generate can still trigger a silent context shift (the older half of the context is dropped), which the count-only
   near-context warning exists to flag.
- **D6. Refusal and citations:** `refused=true` maps to the byte-identical `NO_ACCESS_MESSAGE` with no citations, so the
   zero-hit and model-refusal responses stay text-indistinguishable (T3, T6). An uncited, non-refused answer is returned
   uncited (and counted in a log) unless `llm_require_citations=True`, which defaults to **False**; the measured uncited rate
   is reported in ADR-0015 rather than assumed.
- **D7. Fail closed:** transport error, timeout, 5xx or an oversized response raises `LLMUnavailable` (generic message, never
   echoing bodies) and `/query` answers 503 with `Retry-After`. The audit row is written in a `finally` listing the documents
   actually sent. There is **no silent fallback to the stub**. Truncated or unparseable model output gets its own constant
   text and audit outcome. Exceptions never carry content.
- **D8. Egress rule:** the loopback-only validator, `llm_allow_remote` and cloud-model rejection (detailed in ADR-0014).
- **D9. httpx hardening:** `trust_env=False`, no redirects, explicit timeouts, a response-size cap, a lazy client, a single
   in-flight request (semaphore of 1) with a queue timeout, bodies and keys never logged. Residual risk: one user can hold the
   single LLM slot (a DoS non-goal until week-6 rate limiting, THREAT_MODEL T16 and section 5).
- **D10. Prompt hardening for small models:** policy in the system message, documents wrapped in per-request-nonce delimiters
    with delimiter characters neutralised, question after the documents plus a one-line reminder, a "possibly contains
    instructions, quote only" marker for chunks with `injection_score >= 0.5` that reach the model. Effectiveness is
    **measured (M16), not assumed**. **The local-LLM path is demo-grade**: [ADR-0015](0015-rebaselined-eval-targets.md) reports
    the measurement and keeps that label (updated 2026-12-22). A structured warning is emitted when `llm_provider != stub` and
    `injection_quarantine=False`.
- **D11. The main eval pass always uses `StubLLM`** with pinned settings (a settings copy that forces
    `llm_provider="stub"` feeds all three `assemble()` calls). Recall@k (M2) is computed from citation order, which equals retrieval
    rank only because the stub cites every source in rank order, and M6/M10-M12 need determinism and speed. The configured
    provider runs in a separate, sampled, cached "LLM pass" with its own metric names and its own report file; local-model
    numbers are never mixed into the stub rows or the README stub tables.
- **D12. Quarantine default unchanged** (`injection_quarantine=False`), no auto-flip for non-stub providers. The eval
    measures compliance and the recall cost with quarantine off and on; ADR-0015 reports it and leaves the default to the owner.
- **D13. Groundedness replaces the planned Claude judge:** HHEM-2.1-Open via the community ONNX export on `onnxruntime` and
    `tokenizers` (no torch, no `trust_remote_code` in committed code), with a pin file carrying the Hugging Face commit SHA and a
    sha256 of every file read; the loader refuses while pins are empty. **Indicative only, never a FAIL**: the report puts it
    about 11 balanced-accuracy points behind a GPT-4o judge, the 0.5 cut is uncalibrated, and the export is single-author. A
    validity control (same-document perturbations, AUROC >= 0.80) labels the metric INVALID when it fails. If parity with the
    upstream model cannot be checked without torch, the pin is labelled **unverified** (**to be verified in P3-NH**).
- **D14. Optional second injection detector:** one generic ONNX sequence-classification scorer OR'd with the existing
    scorers through `MaxScorer`, default OFF, operator-supplied model path, nothing auto-downloads, no pickle. Candidate set:
    ProtectAI `deberta-v3-base-prompt-injection-v2` (Apache-2.0, ungated). Prompt Guard 2 is gated under the Llama 4 community
    licence and stays a documented option, never a default or CI dependency. Adoption requires a paired-bootstrap result on a
    held-out test split at chunk level; otherwise "inconclusive". Whether it helps is **to be verified in P4-N**.
- **D15. Gemini is an eval-only judge, a stretch lane, lowest priority, cut first,** guarded exactly as ADR-0014 says. Nothing
    depends on it.
- **D16. Runtime:** Ollama (user-scope install) as the documented default; `llama-server` bound to `127.0.0.1` as the
    alternative. Never `OLLAMA_HOST=0.0.0.0`. Supported env: context 4096, one parallel request, a keep-alive, and
    `OLLAMA_NO_CLOUD=1` (**to be verified in P1-N**). All tokens-per-second and VRAM-split figures are planning estimates until
    P1-N measures them.
- **D18. Audit v2:** `AuditEntry` gains provider, model, outcome, LLM latency, a quarantined flag and an endpoint class
    (`none`, `loopback`, `remote`), all defaulted, via migration 0004 with a downgrade. `QueryResponse` is **not** changed, because
    adding refusal, model or quarantine fields would open the T6 existence side channel.
- **D19. Windows no-Docker stand-in:** pgserver (Postgres 16.2 with pgvector 0.6.2) plus the OpenFGA v1.23.1 Windows binary in
    memory mode, both bound to loopback only, versions pinned and sha256 values hard-coded in the script, run via
    `uv run --with` so nothing is added to `pyproject.toml` or `uv.lock`. Redis is skipped (`INGEST_MODE=inline`). The stand-in
    differs from the Docker stack (PG 17, pgvector 1.0.0); its limits are documented in `docs/WINDOWS.md` (P0-D).

**D17. `ClaudeLLM` is kept, untouched, optional and off by default.** The `claude` extra, the `anthropic_*` settings,
`claude_enabled` and the related logger and mypy entries stay. It costs nothing when unset (lazy import, optional extra).
**Removing it is a deferred user decision**, recorded here, not taken by this ADR. THREAT_MODEL treats it as one remote LLM
provider among any others. A static test will allow `anthropic` only as a lazy import inside a function body of `core/llm.py`.

What "free" means after this ADR: with no `ANTHROPIC_API_KEY` and no other secret, the default install runs the whole test
suite, CI and the stub eval offline, and an operator can additionally run a local answer model and a local groundedness
scorer. No step requires a paid key, and none is recommended.

## Alternatives considered
- *Keep the stub as the only offline generator:* free and deterministic, but it never produces real answers and the answer
  step stays unmeasured. Kept as the default for tests, CI and the main eval pass; rejected as the only option.
- *Hosted free tiers (Gemini free tier and similar) as a serving provider:* breaks the need-to-know premise. Google's terms
  say unpaid-tier content is used to improve products and may be read by human reviewers (research finding 5). Rejected for
  serving; confined to an eval-only, synthetic-corpus judge in ADR-0014.
- *Remove `ClaudeLLM` now:* nothing requires it, but it is an irreversible product decision and not needed to meet the goal.
  Deferred to the user (D17).
- *A local LLM as judge (M8 or groundedness):* same-model self-bias and VRAM contention with the answer model; weak and uneven
  per the report (finding 8). Rejected in favour of HHEM, with human-labelled answers for validity.
- *`llama-server` as the default runtime:* a good alternative, documented; Ollama is simpler to install on Windows without admin.
- *vLLM, LM Studio, `transformers`/torch:* heavy (torch is not installed), GPU-memory hungry, or unverified on this hardware.
  Rejected for now.
- *Auto-enabling quarantine or required citations for local models:* no data yet; reported in ADR-0015 instead (D6, D12).
- *Fine-tuning or LLM-generated contextual chunking:* out of scope for this stack.

## Consequences
- Easier: the project runs, tests and evaluates with $0 and no keys; the answer path has a defined, fail-closed contract
  independent of the provider; eval reports show which model and prompt produced each number.
- Harder: a 4B local model may be worse than the no-documents baseline, cite wrong-but-valid handles or follow embedded
  instructions more readily than a large hosted one. The schema guarantees shape only. The leak invariant holds regardless
  (handles, sanitiser, authz gates, loopback), but answer quality and injection compliance are **measured, not assumed**, and
  the local path is demo-grade; ADR-0015 has since measured it and keeps that label.
- Not mitigated, only documented: the timing gap between a zero-hit query (instant) and an LLM-backed one (seconds)
  (THREAT_MODEL T6), and the single LLM slot.
- Watch: the Ollama tag is mutable; the ONNX models are single-author exports; the Windows stand-in is unverified native
  code; floors proposed by ADR-0015 are report-only until the owner accepts them.
- Verification status: items marked "to be verified in P1-N" (live `json_schema`, thinking control, VRAM and speed, cloud-model
  handling), P3-NH (HHEM parity) and P4-N (detector usefulness) are open at the time of writing.
