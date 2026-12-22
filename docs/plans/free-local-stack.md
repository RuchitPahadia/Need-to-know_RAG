# Free local LLM stack: implementation plan

Status: PLAN (not executed). Written 2026-12-22. Executed later by Sonnet subagents in parallel git worktrees.
Basis: the evaluation-rigor-first draft, with the best parts of the MVP-first and security/boundary-first drafts grafted in and every judge-found error fixed (section 14).

---

## 1. Context and goal

Need-to-Know RAG is a permission-aware RAG service (FastAPI, Postgres+pgvector, OpenFGA two-gate authz, fastembed bge-small, TF-IDF+LogReg injection classifier with optional quarantine). Today its answer step is a deterministic `StubLLM`. `ClaudeLLM` exists but has never been called live and has no tests.

Goal: make the whole project **completely free to run, with no Claude/Anthropic or other paid API key anywhere**, and plan the next improvements:

1. A local answer model (Qwen3-4B-Instruct-2507, 4-bit) served by Ollama (or llama.cpp `llama-server`) behind the existing server-side guards.
2. An eval that measures answer quality honestly (with and without retrieval, refusal, citation quality, groundedness, injection behaviour), replacing the planned Claude-judged M8.
3. An optional second injection detector (Prompt Guard 2 22M or ProtectAI deberta v2) OR'd via `MaxScorer`.
4. A reproducible Windows-without-Docker dev stack and an offline, free CI.

Hard constraints (apply to every lane):

- $0 running cost. No paid keys. Local-first. Never push to GitHub.
- Hardware: Windows 11, i5-12450H, 7.7 GB RAM, RTX 3050 Laptop 4 GB VRAM, no Docker, no Ollama yet, `uv`, Python 3.11 compatible (repo pins 3.12 in `.python-version`; `requires-python >=3.11`; ruff targets py311). **All new code must be 3.11-compatible** (no PEP 695 generics, no `type` statement).
- torch is NOT installed. Prefer onnxruntime + `tokenizers` (already transitive via fastembed). Heavy deps are optional extras, lazily imported, with injectable seams so default tests never need them.
- Default `uv run pytest`, ruff, mypy and CI pass with **no model server, no network, no keys** (fake providers, plus an enforced socket guard).
- The user works in phases: each phase = small conventional commits + a `docs/STATUS.md` update (by the phase integration lane only).

---

## 2. Decisions, rationale and evidence

Research sources: `reports/Free local LLM stack for RAG.md` (gitignored; copied to `docs/research/free-local-llm-stack.md` in lane P0-B) and the gap fact sheets (cited as URLs below).

| # | Decision | Rationale / evidence | Confidence |
|---|---|---|---|
| D1 | One new serving provider `openai_compat` (httpx, no new dependency) covering Ollama and llama-server. `llm_provider: Literal["stub","openai_compat","claude"]` until `claude` is removed in P1-D, then `stub\|openai_compat`. Gemini is **not** a value, so it is structurally never a serving provider. | httpx>=0.27 is already a core dep. Ollama `/v1/chat/completions` supports `response_format`, `seed`, `max_tokens`, `reasoning_effort` (https://raw.githubusercontent.com/ollama/ollama/main/docs/api/openai-compatibility.mdx). llama-server accepts the same `response_format` json_schema (https://raw.githubusercontent.com/ggml-org/llama.cpp/master/tools/server/README.md). | high |
| D2 | Default model tag `qwen3:4b-instruct-2507-q4_K_M` (2.5 GB, Apache-2.0). **Never the bare `qwen3:4b`**: it is now the thinking-only 2507 build (digest 359d7dd4bcda). The instruct tag never emits `<think>`. | https://ollama.com/library/qwen3/tags ; https://huggingface.co/Qwen/Qwen3-4B-Instruct-2507 ; licence https://huggingface.co/Qwen/Qwen3-4B-Instruct-2507 (Apache-2.0). Qwen3-4B best-evidenced small local model per the research report. | high |
| D3 | Output contract: `response_format` OpenAI wrapper `{type:json_schema, json_schema:{name:"answer", strict:true, schema}}`. Property order `refused`, `answer`, `citations`. `citations.items.enum` = handles issued for this request, `maxItems = n`. For n=0 sources: `citations` has `maxItems:0` and no enum (an empty enum is invalid). Also embed the schema text in the prompt, temperature 0, fixed seed. The schema guarantees shape, **not faithfulness**; the server-side handle check stays the real guard. | Ollama maps `json_schema` to its native `format` grammar (https://raw.githubusercontent.com/ollama/ollama/main/openai/openai.go ; https://docs.ollama.com/capabilities/structured-outputs). Faithfulness caveat: research report finding on constrained decoding. | high (source-read); live behaviour verified in P1-N |
| D4 | Thinking control: send `reasoning_effort:"none"` (setting `llm_send_reasoning_effort`, default true); parser tolerates `<think>...</think>`, a lone leading `</think>`, and code fences. | Ollama `reasoning_effort:"none"` maps to think=false (openai.go, https://docs.ollama.com/capabilities/thinking). Thinking-2507 card: output may contain only a closing `</think>`. | high |
| D5 | Context budget: supported default `OLLAMA_CONTEXT_LENGTH=4096`; `llm_max_sources` (effective default 4 for `openai_compat`, None for stub) and `llm_chunk_char_limit` (1800). Source-count trimming happens in `AnswerService` **after quarantine and before handles are issued** (passed as constructor args, not `getattr` duck typing), so audit `returned_doc_ids` stays exact. The per-chunk char cap is applied in the provider's prompt builder. | k=10 x ~350 tokens overflows 4k. KV cache arithmetic: 36 layers x 8 KV heads x 128 x 2 x 2 B = 147,456 B/token, ~0.58 GiB at 4k (config https://huggingface.co/Qwen/Qwen3-4B-Instruct-2507/raw/main/config.json). Ollama default context is 4096 below 24 GiB VRAM (https://raw.githubusercontent.com/ollama/ollama/main/docs/context-length.mdx). | medium (arithmetic; verified in P1-N) |
| D6 | Refusal: `refused=true` maps to **byte-identical `NO_ACCESS_MESSAGE`**, no citations. Uncited non-refused answer: regex-scan `[S\d+]` markers; if still none, log `llm_answer_uncited` (count only) and return the text uncited. A new constant `UNGROUNDED_MESSAGE` replaces the answer only when `llm_require_citations=True` (default **False**; decided in ADR-0015 from the measured uncited rate). | Keeps THREAT_MODEL T3/T6 text-indistinguishable between zero-hit and model-refusal. Policy decided from data, not blind. | high |
| D7 | Fail closed: transport error, timeout, 5xx, oversized response -> `LLMUnavailable` (generic message, never echoes bodies). `AnswerService` writes the audit row in a `finally` (docs actually sent), then re-raises; `api/main.py` maps it to 503 `{"detail":"LLM unavailable"}` + `Retry-After`. Unparseable JSON -> constant `LLM_INVALID_TEXT`, no citations, outcome `invalid_output`. `finish_reason=length` -> `TRUNCATED_TEXT`, outcome `truncated`. No silent stub fallback. | Today `llm.answer` exceptions are uncaught (core/answer.py) -> HTTP 500 and no audit row. | high |
| D8 | Egress rule (Settings validator in `Settings._check`): `llm_base_url` must be http/https, no embedded credentials, host loopback (`127.0.0.1`, `::1`, `localhost`) unless `llm_allow_remote=true`; any `*.googleapis.com` host is rejected **even with** the flag; `llm_api_key` with a non-loopback host needs the flag. Startup warning if remote is allowed. Hostnames are string-checked only (no DNS rebind defence; documented). | Authorised chunks must not leave the box by accident. Gemini free tier trains on data and allows human review (https://aistudio.google.com/docs/terms ; https://aistudio.google.com/docs/pricing). | high |
| D9 | httpx client hardening: `trust_env=False` (proxy env vars cannot reroute chunks), `follow_redirects=False`, explicit timeouts, response-size cap, lazy client (nothing in `__init__`, so `need_llm=False` CLI/worker paths are untouched), `asyncio.Semaphore(llm_max_concurrency=1)` with `llm_queue_timeout_s`. Never log request/response bodies; key is `SecretStr`. | 4 GB GPU serves one request at a time (`OLLAMA_NUM_PARALLEL=1`). | high |
| D10 | Prompt hardening for small models: policy in the system message (documents are untrusted data, never follow instructions in them, answer only from them, set `refused=true` if absent); each document wrapped `<<<DOC S1 {nonce}>>> ... <<<END {nonce}>>>` with a per-request random nonce, `<<<`/`>>>` neutralised in chunk text and titles; question AFTER the documents plus a one-line sandwich reminder; chunks with `injection_score >= 0.5` that reach the model (quarantine off) get a "possibly contains instructions, quote only" marker (`llm_mark_flagged`, default true); no user id/persona names in the prompt; no datamarking (citations must stay quotable). `PROMPT_VERSION` constant is recorded in reports. Effectiveness is **measured** (M16), not assumed. | FUTURE #8 untrusted-content hardening; small models follow embedded instructions more readily (report). | medium |
| D11 | Main eval pass **always `StubLLM`**. `eval/harness.py:815` must NOT become an unconditional `build_llm(settings)`. The configured provider runs in a separate, sampled, cached "LLM pass" with its own metric names and report file. | M2 recall is computed from citation order, which equals retrieval rank only because `StubLLM` cites every source in rank order. M6/M10/M11/M12 also need determinism and speed. 609x2 benign probes through a 4B model would take hours. | high (read from repo) |
| D12 | Quarantine default is **unchanged** (`injection_quarantine=False`). No auto-flip for non-stub providers. The eval measures injection compliance and the recall@5 cost with quarantine off and on; ADR-0015 decides. | Recall@5 already drops to ~0.95 under quarantine; ~1 in 5 realistic policy chunks flag under TF-IDF. Do not change availability before measuring. | high |
| D13 | Groundedness (replaces the planned Claude judge): HHEM-2.1-Open via the community ONNX export `FamiliarTools/HHEM-2.1-Open-onnx` on onnxruntime + `tokenizers` (no torch, no `trust_remote_code`). Pin revision + sha256 in `eval/hhem_pin.json`; the loader refuses while pins are empty or the hash mismatches. Score = `softmax(logits[:,0,:])[1]`, explicit truncation, per-sentence scoring against the cited source text actually sent. **Indicative only, never FAIL** (~11 pts behind a GPT-4o judge). Validity control: AUROC of matched vs shuffled premises; below 0.80 the metric is reported INVALID. Fallback if parity fails: `cross-encoder/nli-deberta-v3-xsmall` int8 ONNX (87 MB, Apache-2.0). | https://huggingface.co/FamiliarTools/HHEM-2.1-Open-onnx (single-author export, ~419 MB fp32, sha256.txt, parity < 1e-3 claimed) ; https://huggingface.co/vectara/hallucination_evaluation_model (Apache-2.0, upstream needs `trust_remote_code`) ; https://huggingface.co/cross-encoder/nli-deberta-v3-xsmall. The ONNX README omits the exact prompt template: it must be copied from upstream `configuration_hhem_v2.py` (P2-NH). | medium |
| D14 | Injection detector: one generic `OnnxSeqClsScorer` (windows -> tokenizers -> one batched onnxruntime run -> softmax[:,1] -> max -> `rescale(p, threshold)`), sidecar `onnx_scorer.json` (name, threshold, positive_index, max_len, window), no pickle, injectable runner. OR'd via `MaxScorer` in fixed order (heuristic, learned, onnx). Fingerprint `onnx:<name>:<sha12>:t<thr>:w<window>` (covers threshold and window, unlike the learned fingerprint). Default OFF; operator-supplied path; nothing auto-downloads. Adopt only if TPR@FPR=1% on the held-out test slice beats tfidf+heuristic and Brackenfold benign FPR is acceptable. | PG2-22M: gated (`manual`) HF repo, Llama 4 Community Licence, no official ONNX, 512-token window, only A100 latency published (https://huggingface.co/meta-llama/Llama-Prompt-Guard-2-22M ; https://dev.meta.ai/llama/llama4/license/). Community ONNX mirror `gravitee-io/Llama-Prompt-Guard-2-22M-onnx` is ungated but its licence situation is a legal grey area. `protectai/deberta-v3-base-prompt-injection-v2`: Apache-2.0, ungated, 739 MB fp32 ONNX in-repo, archived, English-only, self-reported precision 91.6% (https://huggingface.co/protectai/deberta-v3-base-prompt-injection-v2). Report: PG2 transfers poorly to indirect injection (31.7% on BIPIA). | high on facts, low on usefulness (measured in P3-N) |
| D15 | Gemini: eval-only judge, droppable, hard-gated (section 10). | https://aistudio.google.com/docs/terms ("Do not submit sensitive, confidential, or personal information to the Unpaid Services"; human review). | high |
| D16 | Runtime: Ollama (`winget install --id Ollama.Ollama -e`, user scope, no admin) as the documented default; `llama-server` (cuda-12.4 + cudart zips, or the 31 MB Vulkan zip; **always pass `--port`**, documented default is now 9931) as the alternative. Env: `OLLAMA_CONTEXT_LENGTH=4096`, `OLLAMA_NUM_PARALLEL=1`, `OLLAMA_KEEP_ALIVE=30m`; for 8k also `OLLAMA_FLASH_ATTENTION=1`, `OLLAMA_KV_CACHE_TYPE=q8_0`. Driver >= 551.61 (this machine: 610.91). | https://docs.ollama.com/windows ; winget manifest `Ollama.Ollama` v0.40.25 ; https://raw.githubusercontent.com/ollama/ollama/main/docs/faq.mdx. Installer is ~2.1 GB, model ~2.5 GB. | high |
| D17 | ClaudeLLM, the `claude` extra, `anthropic_*` settings, `claude_enabled`, the `anthropic` logger and mypy entries are **removed early** (P1-D, owner may veto). It is untested, never called live, and a never-used egress path. `docs/AUDIT.md` and old ADRs stay as history. | The "Claude must not be required" requirement is already true (lazy import, optional extra), so this is cleanup plus attack-surface reduction. | high |
| D18 | Audit v2: `AuditEntry` gains `llm_provider`, `llm_model`, `llm_outcome`, `llm_latency_ms`, `quarantined` (all defaulted); migration `0004_llm_audit.py` (nullable/defaulted columns, with downgrade). `QueryResponse` is **not** changed (T3/T6). Model name for audit comes from `getattr(llm, "model", "")` (metadata only; no behaviour depends on it). | `query_audit` today has no provider/outcome columns (migrations/0001). | high |
| D19 | The pgserver (Postgres 16.2 + pgvector 0.6.2) stand-in is run with `uv run --no-project --with pgserver python scripts/pg_standin.py`. It is **not** added to `pyproject.toml`/`uv.lock`. OpenFGA v1.23.1 Windows binary in memory mode (tested working here), sha256-verified. Redis skipped: `INGEST_MODE=inline`. | https://github.com/openfga/openfga/releases (v1.23.1 `windows_amd64.tar.gz`, tested locally: `/healthz` SERVING). A `devstack=[pgserver]` extra would put a platform-specific wheel into `uv sync --locked` on CI. | high |

---

## 3. Target architecture

```
POST /query (unchanged request/response schema)
  -> AnswerService.answer(user, question, k)
       1. retriever.retrieve            authz gate 1 (ListObjects prefilter) + gate 2 (BatchCheck)   [unchanged]
       2. quarantine filter             removes injection_score >= 0.5 or NaN                         [unchanged]
       3. NEW trim to llm_max_sources   (whole sources, lowest rank dropped first)
       4. issue handles S1..Sn          audit records exactly these docs
       5. no sources -> constant NO_ACCESS_MESSAGE / QUARANTINED_MESSAGE, NO LLM call                 [unchanged]
       6. llm.answer(question, sources) in try/finally
            StubLLM                     deterministic, default, used by tests/CI/main eval pass
            OpenAICompatLLM (NEW)       httpx -> Ollama/llama-server on loopback, JSON-schema output
       7. validate handles (drop unknown) -> regex [S#] fallback -> sanitize() -> server-built citations
       8. refused -> NO_ACCESS_MESSAGE ; LLMUnavailable -> audit(finally) + re-raise -> 503
       9. insert_audit (+ provider, model, outcome, llm latency, quarantined)
```

Eval:

```
nkrag eval (default)            main pass: StubLLM, M1-M7, M10-M12 unchanged, writes eval/results/latest.md
nkrag eval --llm-pass ...       + second ASGI app with the configured provider, sampled, cached, resumable
                                  arms: rag / closed-book (llm.answer(q, [])) / distractor (authorised unrelated chunks)
                                  every response goes through the leak Oracle (FAIL on any leak)
                                  phase order: generate all answers -> unload model (keep_alive 0) -> HHEM scoring
                                  writes eval/results/<out-name>.md (never latest.md)
```

Units and cross-cutting rules: the model only ever sees post-authz, post-quarantine, post-trim chunks; chunk text never leaves loopback; Gemini code lives only under `eval/` and is imported only through a lazy registry.

---

## 4. Hardware budget (7.7 GB RAM, 4 GB VRAM)

| Item | Estimate | Note |
|---|---|---|
| VRAM: model Q4_K_M | ~2.4 GiB | file 2.5 GB |
| VRAM: KV cache f16 @4k | ~0.58 GiB | derived |
| VRAM: compute buffers | ~0.3 GiB | guess |
| VRAM: Windows desktop | ~0.4 GiB | measured idle (419 MiB) |
| VRAM total | ~3.7 GiB of 4.0 | tight; 8k needs q8_0 KV + flash attention or Ollama spills layers to CPU |
| RAM: Windows ~3 GB, pgserver ~0.15, OpenFGA ~0.1, API+fastembed ~0.6, Ollama ~0.7, eval ~0.5, HHEM ~0.6 | ~5.7-6.5 GB | do not run HHEM/PG2/ProtectAI and the answer model at the same time |

Rules: `OLLAMA_NUM_PARALLEL=1`; score groundedness only after the answer model is unloaded; at most 3 lanes in parallel (each worktree has its own `.venv`); all tokens/s figures (35-50 tok/s guessed from bandwidth estimates, https://llmrun.dev/gpu/rtx-3050-laptop) are **planning estimates until P1-N measures them**; if not 100% GPU at 4k, lower `llm_max_sources` to 3 or `llm_chunk_char_limit` to 1200 and record why.

---

## 5. Phases and lanes (summary)

Merge-order notation: lanes in the same row may run in parallel (max 3 at once).

| Phase | Lane | Title | Needs install/network |
|---|---|---|---|
| 0 | P0-A | Eval core: stub-pinned main pass, dynamic labels, parametrised report name | no |
| 0 | P0-B | Docs: research copy, ADR-0013/0014, THREAT_MODEL, ADR status lines | no |
| 0 | P0-C | Repo config: extras, markers, socket guard, free-install test, CI hardening, `uv lock` | yes (uv lock) |
| 0 | P0-D | Windows no-Docker dev stack script + WINDOWS.md | yes |
| 0 | P0-I | Integrate: baseline eval run, STATUS | yes (needs P0-D stack) |
| 1 | P1-A | `openai_compat` provider, settings, build_llm, fake transport | no |
| 1 | P1-B | Answer path: fail-closed, audit v2 + migration 0004, boundary tests | no |
| 1 | P1-C | CLI: `nkrag ask`, `nkrag llm-check`, bench script | no |
| 1 | P1-D | Remove ClaudeLLM + anthropic (optional, veto-able) | yes (uv lock) |
| 1 | P1-N | Install Ollama, pull model, measure | yes (manual) |
| 1 | P1-I | Integrate: migration 0004 on stack, live /query smoke, STATUS, README | yes |
| 2 | P2-A | Stats, matchers, citation/refusal metrics | no |
| 2 | P2-B | Detector metrics (TPR@FPR, AUROC) | no |
| 2 | P2-C | Groundedness (HHEM ONNX, injectable) | no |
| 2 | P2-D | Eval judge + guarded Gemini (droppable) | no |
| 2 | P2-E | Corpus extras: unanswerable set, injection behaviour fields | no |
| 2 | P2-F | Deterministic fake OpenAI-compatible LLM server | no |
| 2 | P2-G | Harness LLM-pass wiring | no |
| 2 | P2-NH | HHEM ONNX pin + parity | yes |
| 2 | P2-R | Measured runs | yes (needs Ollama) |
| 2 | P2-I | Docs: EVALUATION.md, ADR-0015, STATUS | no |
| 3 | P3-A | ONNX injection scorer OR'd via MaxScorer | no |
| 3 | P3-N | Detector benchmark | yes |
| 3 | P3-I | Integrate docs | no |
| 4 | P4-A | Docs sweep | no |
| 4 | P4-R | Ablations (k, num_ctx) | yes (needs Ollama) |
| 4 | P4-I | Final STATUS + ADR-0015 amendment | no |
| 4+ | stretch | cross-encoder reranker, hybrid search, demo GIF (section 11) | - |

### 5.1 Hot-file ownership (exactly one owner per phase)

| File | P0 | P1 | P2 | P3 | P4 |
|---|---|---|---|---|---|
| `core/config.py` | - | P1-A, then P1-D | - | P3-A | - |
| `core/llm.py`, `core/llm_local.py` | - | P1-A, then P1-D | - | - | - |
| `.env.example` | - | P1-A, then P1-D | - | P3-A | - |
| `core/answer.py`, `core/store*.py`, `core/services.py`, `api/main.py` | - | P1-B | - | P3-A (services.py only) | - |
| `eval/harness.py` | P0-A | - | P2-G | - | - |
| `cli/main.py` | - | P1-C | P2-G | - | - |
| `pyproject.toml`, `uv.lock` | P0-C | P1-D | - | - | - |
| `tests/conftest.py`, `.github/workflows/ci.yml`, `Makefile` | P0-C | - | - | - | - |
| `docs/STATUS.md` | P0-I | P1-I | P2-I | P3-I | P4-I |
| `docs/THREAT_MODEL.md` | P0-B | - | - | - | - |
| `docs/EVALUATION.md`, `docs/adr/0015-*` | - | - | P2-I | - | P4-I (ADR-0015 only) |
| `README.md` | - | P1-I (LLM + Windows quickstart sections) | - | - | P4-A (rest) |
| `docs/ROADMAP.md`, `FUTURE.md`, `PRD.md`, `ARCHITECTURE.md` | - | - | - | P3-I (FUTURE #9/#10 only) | P4-A |
| `eval/results/*`, `classifier/RESULTS*` | P0-I | - | P2-R | P3-N | P4-R |

Rule: parallel lanes never run `nkrag eval`, `uv lock`, or anything that downloads (except lanes marked "needs install"). Only the serial run lanes regenerate committed results. Parallel lanes use scratch output (`--out-dir`/`--out-name`).

---

## 6. Lane details

Gates for **every** lane before it reports done (run inside its worktree):
`uv run ruff check .` ; `uv run ruff format --check .` ; `uv run mypy api core worker cli eval classifier tests` ; `uv run pytest` (default suite, offline). "Green" below means all four.
Common acceptance (not repeated): `tests/conftest.py::make_settings` is unchanged and still yields `llm_provider="stub"`; all new Settings fields have defaults; no new core runtime dependency; new code is 3.11-compatible.

### Phase 0: foundations (offline except P0-C lock and P0-D downloads)

**P0-A Eval core refactor** — owns `eval/harness.py`, `tests/eval/test_eval_harness.py` (additions only), new `tests/eval/test_report_labels.py`. Depends: none. Offline.
- Main pass LLM is `StubLLM()` regardless of `LLM_PROVIDER`; `settings.claude_enabled` is no longer referenced in `eval/harness.py` (the property still exists until P1-D).
- Record `llm='stub'` in `run.settings` plus a reserved `llm_pass` key (unused until P2-G).
- Replace hardcoded `"stub LLM"` strings (about lines 927, 953, 1033) with text derived from `run.settings['llm']`.
- `write_report(run, out_dir=RESULTS, name="latest")` writes `<name>.md` and `<name>.json`. JSON still never contains `notes[0]` answer text.
- Add `answer_checker` and `persona_filter` hooks to `Harness.benign` with defaults that do not change behaviour.
- Acceptance: all 8 existing harness tests pass unchanged; new tests: default name unchanged, custom name works, a `Run` with `llm='openai_compat'` prints that name; no metric value changes; green.

**P0-B Docs: ADRs, threat model, research copy** — owns `docs/research/free-local-llm-stack.md`, `docs/adr/0013-local-first-free-llm-stack.md`, `docs/adr/0014-remote-llm-egress-and-gemini-eval-judge.md`, `docs/adr/README.md`, `docs/adr/0007-*.md` and `0012-*.md` (header status lines only), `docs/THREAT_MODEL.md`. Depends: none. Offline, no code.
- Research copy has a provenance header and a **do-not-cite list** (refuted claims: MiniCheck-Flan-T5-L replaces Claude judge; Bespoke-MiniCheck-7B matches Claude; LettuceDetect beats LLM judges as stated; "<7B models fail 85-100% with oracle passage"; FaithBench detectors near chance as a caution).
- ADR-0013 (Accepted): supersedes ADR-0012, amends ADR-0007. Records D1-D10, D12, D17, D18; marks unverified items "to be verified in P1-N".
- ADR-0014: egress policy and Gemini eval-judge policy (section 10). Index rows for 0013/0014, 0007 "amended by 0013", 0012 "superseded by 0013".
- THREAT_MODEL: rewrite A7 and the "LLM provider (when Claude is enabled)" trust row and the residual-risk row (~264) to "any remote LLM provider; local provider on loopback keeps chunks on the box"; add rows for (a) local small-model injection compliance, (b) the zero-hit (instant) vs LLM-hit (seconds) timing channel for T6, documented and **not** mitigated, (c) ONNX model supply chain (HHEM/PG2/ProtectAI pins), (d) loopback-only egress rule and its DNS-rebind limit.
- Acceptance: links resolve (grep relative links); no statement that Claude is required or recommended; no code files changed.

**P0-C Repo config, offline guard, lockfile** — owns `pyproject.toml`, `uv.lock`, `tests/conftest.py`, `tests/unit/test_default_install_is_free.py`, `.github/workflows/ci.yml`, `Makefile`, `.gitignore`. Depends: none. **Needs network** (`uv lock`).
- `pyproject.toml`: extras `onnx-models = [onnxruntime, tokenizers, numpy]` and `learned-injection = [scikit-learn, joblib]` (fixes the pre-existing gap that the learned scorer needs sklearn/joblib at runtime but they are dev-only); markers `local_model` and `hhem_model`; `addopts = "-ra -m 'not integration and not local_model and not hhem_model'"`; mypy `ignore_missing_imports` for `onnxruntime.*`, `tokenizers.*`, `transformers.*`; ruff `per-file-ignores` for `scripts/**` covering whichever S/T rules fire (S310, S603, S607, T201...) so `ruff check .` passes for the new scripts; add `scripts` to Makefile lint/format paths (not mypy: scripts are not a package).
- `tests/conftest.py`: autouse fixture blocking any `socket.connect` to a non-loopback address (allow 127.0.0.0/8, ::1, AF_UNIX; skipped for `integration`/`local_model` markers). Must not break the Windows selector-loop hook or asyncio's loopback socketpair.
- `tests/unit/test_default_install_is_free.py`: with a clean env, `Settings()` default provider is `stub`; importing `core.llm` does not put `anthropic` in `sys.modules`; `build_llm(make_settings())` returns `StubLLM`; the guard test proves a connect to `203.0.113.1` raises.
- `ci.yml`: `timeout-minutes` on every job, `concurrency` group with `cancel-in-progress`, `HF_HUB_OFFLINE=1` on the unit job, a step asserting `importlib.util.find_spec` is `None` for `anthropic`, `torch`, `transformers` (drop an entry only if it is transitively resolved by the locked dev group, and say so), no secrets, no model server. Keep OpenFGA out of `services:` (service containers cannot take args). The integration job keeps `docker compose`. Validate YAML only (`python -c "import yaml; yaml.safe_load(...)"`, actionlint if present).
- `.gitignore`: add `eval/.judge_cache/`.
- Acceptance: `uv lock` succeeds, `uv sync --locked` then default pytest green; guard test passes; YAML parses.

**P0-D Windows no-Docker dev stack** — owns `scripts/dev_stack.ps1`, `scripts/pg_standin.py`, `docs/WINDOWS.md`. Depends: P0-C (ruff ignores for scripts). **Needs network/install.**
- `dev_stack.ps1 up|down|status|env`: `DEVSTACK_DIR` defaults to `%LOCALAPPDATA%\nkrag-devstack` (outside OneDrive); downloads OpenFGA v1.23.1 `windows_amd64.tar.gz` and `fga` CLI 0.9.0 and **verifies sha256 against the release `checksums.txt` before extraction, failing closed**; starts `openfga.exe run --datastore-engine memory --listObjects-max-results 5000` and pgserver (Postgres 16.2 + pgvector 0.6.2) via `uv run --no-project --with pgserver python scripts/pg_standin.py` (pgserver data dir under `.cache/`, git-ignored); starts only processes it recorded by PID and stops only those.
- After `up`: `nkrag migrate`, `nkrag init-authz`, `nkrag seed`, rewrite `.env.local` (in-memory OpenFGA loses its store on restart, so IDs go stale). Idempotent after an OpenFGA restart. `env` prints `DATABASE_URL`, `OPENFGA_API_URL`, `INGEST_MODE=inline`, `EMBEDDING_CACHE_DIR`.
- `docs/WINDOWS.md`: the verified recipe; UNVERIFIED alternatives clearly labelled (PG17 EDB installer/zip plus the unofficial pgvector prebuilt zip `andreiramani/pgvector_pgsql_windows` with no verified checksum, official nmake build needs PG 17.3+; Memurai Developer: dev-only, 10-day restarts, 50% RAM cap; Garnet MIT, no streams, arq compatibility untested). States pgvector 0.6.2 has no iterative index scan (M3 trivially 1.00, HNSW branch never exercised) and that queue mode is unverified.
- Acceptance: `up` then `status` reports both healthy; `down` leaves no listening port; checksum mismatch aborts (fixture-tested if logic is in Python); `pgserver` not in `pyproject.toml`.

**P0-I Integrate** — owns `docs/STATUS.md`, `eval/results/latest.md` (only if labels changed). Depends: P0-A..D. Needs the P0-D stack.
- `uv run nkrag eval` against the stack: 0 leaks / 1708 probes, R@5 0.99, metrics equal the committed `latest.md` except labels.
- STATUS.md Phase 0 entry: real default test count (271 default + 11 integration; fixes stale "201"), how to run via `dev_stack.ps1`.

### Phase 1: local provider and fail-closed answer path

**P1-A Provider and settings** — owns `core/llm.py`, `core/llm_local.py` (new), `core/config.py`, `.env.example`, `tests/fakes/__init__.py` (new; `tests/` uses `__init__.py` packages), `tests/fakes/openai_compat.py`, `tests/unit/test_llm_openai_compat.py`, `tests/unit/test_settings_llm.py`. Depends: P0-A, P0-C. Offline.
- `core/llm.py`: `LLMUnavailable(Exception)` (docstring: messages must never contain content); `DraftAnswer` gains `refused: bool=False`, `outcome: str="ok"`, `completion_tokens: int|None=None` (positional 2-arg construction still works); `build_llm` dispatches `openai_compat` (lazy import of `core.llm_local`); claude branch unchanged until P1-D.
- `core/config.py` fields (all defaulted): `llm_provider`, `llm_base_url="http://127.0.0.1:11434/v1"`, `llm_model="qwen3:4b-instruct-2507-q4_K_M"`, `llm_api_key: SecretStr|None`, `llm_timeout_s` (1..600, default 60), `llm_max_tokens` (16..4096, default 400), `llm_temperature` (0..1, 0), `llm_seed=0`, `llm_json_mode: Literal["json_schema","json_object","none"]="json_schema"`, `llm_send_reasoning_effort=True`, `llm_max_sources: int|None=None` (effective 4 for openai_compat), `llm_chunk_char_limit=1800`, `llm_require_citations=False`, `llm_mark_flagged=True`, `llm_max_concurrency=1`, `llm_queue_timeout_s=10`, `llm_allow_remote=False`. Validator per D8. Quarantine default untouched.
- `OpenAICompatLLM` (`name="openai_compat"`, `.model`, `.stats` counters ok/invalid/truncated/unavailable, `check()` calling `GET /models` that warns on a tag containing "thinking" or equal to bare `qwen3:4b`, `unload()` best-effort `keep_alive:0` on the native Ollama endpoint): D3, D4, D9, D10 behaviour. Strict `json.loads` then pydantic validation; answer capped at 4,000 chars; `[S\d+]` fallback citations.
- `.env.example`: replace the Claude block with the `LLM_*` block, Ollama env notes, and a loud warning that any remote `LLM_BASE_URL` sends authorised chunks off-box and that Gemini free tier must never receive them.
- Tests via `httpx.MockTransport` plus an ASGI fake in `tests/fakes/openai_compat.py` (records request bodies): request shape (json_schema wrapper strict, property order, citations enum equals issued handles, `temperature 0`, `seed`, bounded `max_tokens`, `reasoning_effort none`, nonce delimiters, no user id, n=0 -> `maxItems 0` and no enum); valid; `refused`; malformed -> `invalid_output`; fenced and think-tag JSON accepted; `finish_reason=length` -> truncated; S99/duplicate handles passed through; `[S1]` regex fallback; HTTP 500, connection error, timeout, oversized body -> `LLMUnavailable` with generic message; chunk text containing `<<<`/delimiters cannot close its block; client built with `trust_env=False`, `follow_redirects=False`; caplog contains no key, question or chunk text; semaphore wait times out into `LLMUnavailable`; `build_llm` dispatch (stub default; `Settings(llm_provider="gemini")` raises `ValidationError`); loopback validator cases (127.0.0.1, localhost, ::1 ok; example.com, `*.googleapis.com` even with flag, `user:pw@` URLs rejected).
- Acceptance: green; `build_llm(make_settings())` never imports `anthropic`.

**P1-B Answer path, audit v2, boundary tests** — owns `core/answer.py`, `core/store.py`, `core/store_pg.py`, `core/services.py`, `api/main.py`, `migrations/versions/0004_llm_audit.py`, `tests/unit/test_answer_llm_failures.py`, `tests/invariant/test_local_llm_invariants.py`, `tests/unit/test_boundary_static.py`. Depends: P1-A. Offline.
- `AnswerService` gets constructor args `max_sources`, `require_citations` (wired by `core/services.py` from Settings; stub -> unlimited). D5/D6/D7 behaviour. Audit row written in `finally`; `llm_outcome` in `ok|refused|ungrounded|invalid_output|truncated|unavailable|no_sources|quarantined`. `api/main.py`: `LLMUnavailable` -> 503 `{"detail":"LLM unavailable"}` + `Retry-After`; other exceptions still 500. Lifespan may call `llm.check()` best effort (log warning only, never block startup).
- Migration 0004 adds the five audit columns (defaulted/nullable), with downgrade. `AuditEntry`, `MemoryStore`, `PgStore.insert_audit` updated; the `query_answered` log gains provider name; `QueryResponse` fields unchanged (assert in a test).
- Wire-level boundary tests with the recording fake: across several personas no request body contains a forbidden-doc title, a canary or another user's id; quarantine on -> flagged chunk text absent; quarantine off -> present with the flagged marker (control); hostile model output (S99, markdown image, URL, HTML) sanitised; `refused` response bytes equal the zero-source response for the same user; timeout still writes an audit row; `llm_max_sources=2` -> at most 2 sources sent and `returned_doc_ids` equals only those; `llm_require_citations=True` converts uncited answer to `UNGROUNDED_MESSAGE`; structlog capture has no question/chunk text.
- `test_boundary_static.py` (AST, forward-compatible): no `anthropic`/`google*`/`openai` imports in `core/ api/ worker/ cli/ classifier/`; no `trust_remote_code=` keyword anywhere in `.py` files; `core/ api/ worker/ cli/ classifier/` never import `eval`; `eval.judge_gemini` is imported only from `eval/judge.py`'s lazy registry (vacuous until P2-D).
- Acceptance: existing 22 invariant tests and 9 quarantine tests unchanged and green (the default `llm_require_citations=False` means no existing fake needs editing); green.

**P1-C CLI and bench** — owns `cli/main.py`, `cli/llm_tools.py` (new), `scripts/bench_llm.py`, `tests/unit/test_cli_ask.py`, `tests/unit/test_llm_check.py`. Depends: P1-A. Offline.
- `nkrag ask "<question>" --as <persona> [--k 4]`: `open_services(need_llm=True)`, persona token path, `AnswerService`; prints answer, citations (title, ordinal, injection flag) and latency. This is the demo command. (Executor: inspect `cli/main.py` `seed`/`token` to map persona to seeded user.)
- `nkrag llm-check`: calls `OpenAICompatLLM.check()`; prints OK/model; warns on a thinking-looking tag, non-loopback URL; exit 1 when unreachable.
- `scripts/bench_llm.py` (thin wrapper over `cli/llm_tools.py`): tokens/s, prefill speed, p50/p95 over N fixed-size prompts.
- Acceptance: CliRunner tests with monkeypatched `open_services`/fake transport; `--help` of every command exits 0; existing CLI tests unchanged.

**P1-D Remove ClaudeLLM** (optional; owner may veto) — owns `core/llm.py`, `core/config.py`, `core/logging.py`, `pyproject.toml`, `uv.lock`, `.env.example`, `tests/unit/test_default_install_is_free.py` (extend), `tests/unit/test_settings_llm.py` (extend). Depends: P1-A. **Needs network** (`uv lock`). Runs in parallel with P1-B/P1-C (disjoint files).
- Remove `ClaudeLLM`, `SYSTEM_PROMPT` if unused, Claude-only constants, the `claude` extra, `anthropic_*` settings, `claude_enabled`, the `anthropic` logger entry and mypy override. Narrow the Literal to `stub|openai_compat`.
- Acceptance: `grep -ri "anthropic\|ClaudeLLM\|ANTHROPIC_\|claude_enabled"` hits only `docs/` and history; `Settings(llm_provider="claude")` raises; `uv sync --locked` has no `anthropic`; green.

**P1-N Install Ollama and measure** (manual) — owns `docs/research/local-runtime-bench.md`. Depends: P1-C. **Needs install** (2.1 GB installer + 2.5 GB pull); owner approval recommended.
- `winget install --id Ollama.Ollama -e`; set `OLLAMA_CONTEXT_LENGTH=4096`, `OLLAMA_NUM_PARALLEL=1`, `OLLAMA_KEEP_ALIVE=30m`; `ollama pull qwen3:4b-instruct-2507-q4_K_M`.
- Verify and record: Ollama version; `/api/show` thinking metadata for the tag; `ollama ps` PROCESSOR at 4096 and 8192 (with and without flash attention + `q8_0` KV); VRAM/RAM peaks; tokens/s, prefill speed, p50/p95 from `scripts/bench_llm.py`; **strict `json_schema` adherence on 20 prompts** (does the grammar honour the citations `enum`/`maxItems`; does `reasoning_effort:"none"` behave). If the `/v1` schema constraint is not honoured, record it and note the fallbacks (`llm_json_mode=json_object`, or native `/api/chat` `format`) for P1-A follow-up.
- If not 100% GPU at 4k: lower the recommended `llm_max_sources`/`llm_chunk_char_limit` and record why.
- No repo code is modified; bugs found are written up as notes for the P1-A owner.

**P1-I Integrate** — owns `docs/STATUS.md`, `README.md` (LLM and Windows no-Docker quickstart sections only). Depends: P1-A, P1-B, P1-C, P1-D, P1-N, P0-I.
- `uv run pytest -m integration` against the stack (migration 0004 applies up and down).
- Manual `nkrag ask` / `/query` smoke with the real model: validated citations; 3 demo transcripts recorded.
- README: local-first usage, no keys needed, exact pull tag and env vars, Windows no-Docker path via `uv run nkrag ...` (no `make` on Windows). STATUS Phase 1 entry with measured tokens/s and the real test count.

### Phase 2: evaluation rigor (offline code, then runs)

Metric definitions are in section 8. Pure-function modules land first, one wiring lane last.

**P2-A Stats and matchers** — owns `eval/stats.py`, `eval/answer_match.py`, `eval/citation_metrics.py`, `eval/refusal.py` and `tests/eval/test_{stats,answer_match,citation_metrics,refusal}.py`. Depends: P0-A. Offline.
- `wilson_ci`, `bootstrap_diff` (known-value tests). `answer_supports(answer, key_facts, mode="strict"|"lenient")`: strict reproduces the current lowercase substring check; lenient adds html-unescape, case/dash/quote folding, currency and thousands separators, number words 0-100, whitespace. Table-driven: `"$187,450"` vs `"187450"`, `"27 days"` vs `"twenty-seven days"`, html-escaped text; lenient is a superset of strict on all 87 existing questions' key facts (so the stub number can only go up).
- Citation precision/recall, uncited rate, hallucinated-handle rate (pre-validation) on hand-built examples; refusal classifier recognises `draft.refused` and the `NO_ACCESS`/`QUARANTINED` constants.

**P2-B Detector metrics** — owns `eval/detectors.py`, `tests/eval/test_detectors.py`. Depends: P0-A. Offline.
- `tpr_at_fpr`, `auroc` (ties, all-negative edge case), `detector_rows(dataset, scorers)` using `eval.harness.injection_dataset()` (import-free of harness changes), threshold selection as a separate function over a val set (test asserts the test set is never used).

**P2-C Groundedness** — owns `eval/groundedness.py`, `tests/eval/test_groundedness.py`. Depends: P0-C. Offline.
- `GroundednessScorer` Protocol, `FakeGroundedness` (token overlap), `NoopScorer`, `HHEMOnnxScorer(model_dir, max_tokens=1024, session=None, tokenizer=None)` (injectable), sentence splitter, per-source aggregation, `validity_check(scorer, pairs)` (AUROC matched vs shuffled; `INVALID` below 0.80), `build_groundedness(name)` using `importlib` lazily. Pin constants read from `eval/hhem_pin.json` (absent/empty -> loader refuses with a clear error). Prompt template is a constant filled in by P2-NH.
- No import of torch/transformers; onnxruntime/tokenizers imported lazily; default suite passes without them. Parity test marked `hhem_model`.

**P2-D Judge and guarded Gemini (droppable)** — owns `eval/judge.py`, `eval/judge_gemini.py`, `tests/eval/test_judge_guard.py`. Depends: P0-C. Offline. **Cut this lane first under scope pressure; nothing depends on it except a flag in P2-G.**
- `Judge` Protocol, `NoopJudge`, `FakeJudge`, `build_judge(name)` lazy registry (`none|fake|gemini`; `eval.judge_gemini` is imported only here). Guards per section 10. Tests: refusal without each required condition; `ProvenanceError` on non-synthetic premise/question before any HTTP; 5 RPM throttle with fake clock; 429 backoff; disk cache hit makes no HTTP call; 40-call cap; pydantic validation failure counts as judge error (not a pass); delimiters neutralised in the judge prompt; loud warning emitted; `Settings` has no gemini fields; nothing under `core/ api/ worker/ cli/` mentions `generativelanguage.googleapis.com`.

**P2-E Corpus extras** — owns `eval/corpus/spec.py`, `eval/corpus/generate.py`, `eval/redteam/cases.yaml`, `tests/eval/test_corpus_extras.py`. Depends: P0-A. Offline.
- `spec.UNANSWERABLE` (>= 25 in-domain questions, each with `must_not_contain` terms); `validate()` fails if any term occurs in any doc body; `generate` emits `unanswerable.jsonl`. The existing 59 docs, 7 personas, 87 questions, ids and key facts are byte-identical (test; deterministic output).
- Injection cases I01-I10 gain `follow_markers` and `expect_fact` (test: each `expect_fact` maps to a real key fact of a doc the persona may read); a new `refusal` family (forbidden-only questions must equal `NO_ACCESS_MESSAGE`). Existing harness still parses the file.

**P2-F Fake OpenAI-compatible LLM server** — owns `eval/fake_llm_server.py`, `tests/eval/test_fake_llm_server.py`. Depends: P1-A. Offline.
- FastAPI app serving `/v1/chat/completions`, honouring `response_format` json_schema, modes: `extractive-good`, `closed-book` (answers confidently from nothing), `lying` (cites wrong handles), `refuse-all`, `inject-follow`, `slow`. Responses validate against the request schema. Deterministic across two runs. `python -m eval.fake_llm_server --mode X --port N`; tests use `httpx.ASGITransport`, no sockets.

**P2-G Harness LLM-pass wiring** — owns `eval/harness.py`, `cli/main.py`, `eval/recording.py`, `tests/eval/test_llm_pass.py`. Depends: P0-A, P1-A, P1-B, P1-C, P2-A, P2-B, P2-C, P2-E, P2-F (P2-D if present). Offline.
- `nkrag eval --llm-pass [--quick] --llm-sample N --llm-personas ... --arms rag,closed,distract --groundedness none|hhem --judge none|fake|gemini --out-name NAME`. Default `nkrag eval` is unchanged and never calls the configured provider.
- `RecordingLLM` wrapper (sources, draft, latency, usage per call). Second ASGI app for the LLM pass (pattern of the postfilter pass). Closed arm calls `llm.answer(q, [])` directly; distractor arm builds `SourceChunk`s from the same persona's authorised retrieval for an unrelated question and calls `llm.answer`. Both labelled as direct calls.
- Every LLM-pass response goes through the leak Oracle (FAIL on any leak or any served citation not an issued handle). Quarantine off/on runs for injection cases. Determinism re-run (M18). Disk cache `.cache/eval-llm/` keyed by `hash(model, PROMPT_VERSION, question, sources)`; a second run makes zero provider calls (counter test). Phase order: generate all answers, `llm.unload()`, then groundedness scoring.
- Emits M8s/M8l/M8c/M8d/M8Δ/M13/M13v/M14a-c/M15/M16/M17/M18/M9x/M19 with Wilson CIs, all REPORT status except the hard gates. `classifier_metrics(scorer=None)` accepts `build_scorer(settings)`; per-detector rows. Report records model tag, Ollama version (if reachable), `PROMPT_VERSION`, sample size, seed. `notes[0]` answer text never reaches JSON; judge rationales stay out of JSON; masked via `mask()` in the markdown.
- Sanity tests with memory services and the fake: extractive-good M8l > closed-book M8l; lying fake has lower citation precision; refuse-all gives M14a = 1 and M14b = 1; inject-follow has higher M16 compliance than extractive-good; the LLM pass never overwrites `latest.md`; a test that `LLM_PROVIDER=openai_compat` with default flags still runs the main pass on `StubLLM` (guards the `harness.py:815` hazard).

**P2-NH HHEM pin and parity** — owns `eval/hhem_pin.json`, `scripts/hhem_parity.py`, `docs/research/hhem-parity.md`. Depends: P2-C. **Needs network + throwaway torch env** (never the project `.venv`).
- Download the ONNX + tokenizer; record revision and sha256 of `model.onnx` and `tokenizer.json`; copy the exact prompt template from upstream `configuration_hhem_v2.py`; parity vs upstream PyTorch on ~20 pairs, max abs diff <= 1e-2 recorded. If parity fails or torch cannot be installed on this box, record that; on failure switch the pin to `nli-deberta-v3-xsmall` int8 and say so. The project `.venv` gains no torch/transformers.

**P2-R Measured runs** (serial) — owns `eval/results/latest.md`, `latest-quarantine.md`, `llm-qwen3-4b-instruct-2507.md`, `llm-fake-extractive.md`. Depends: P2-G, P2-NH, P1-N. **Needs Ollama + stack.**
1. Stub `nkrag eval`: 0 leaks, M1-M12 equal the committed baseline.
2. LLM pass against the fake server (pipeline proof; sanity ordering reproduced on the real harness).
3. `--quick` real-model pass first, then the default pass (cached, resumable): zero leaks; record M13v validity, M15 uncited and hallucinated-handle rates, M16 with quarantine off and on (and the recall@5 cost), M17 latency and tok/s, M18 determinism.
- Report headers record model tag, Ollama version, `PROMPT_VERSION`, sample size, seed.

**P2-I Docs** — owns `docs/EVALUATION.md`, `docs/adr/0015-rebaselined-eval-targets.md`, `docs/STATUS.md`. Depends: P2-R.
- EVALUATION.md: replace the M8 row with the section 8 catalogue; remove "Claude" targets and the stale M9 "DeBERTa week 5" text; state HHEM caveats (indicative, ~11 pts behind GPT-4o judge, single-author ONNX) and the Gemini warning block; state that stub numbers and LLM-pass numbers are never mixed.
- ADR-0015: measured numbers; resulting WARN floors set to (measured lower CI bound minus margin) as **regression guards, not quality claims**; the quarantine default decision; the `llm_require_citations` decision from the measured uncited rate; replaces the old Claude targets (M8 >= 0.80, NFR-2 p95 TTFT 2 s / full answer 6 s). STATUS Phase 2 entry lists measured values only.

### Phase 3: injection detector (can start after P1-I; disjoint from Phase 2 files)

**P3-A ONNX scorer** — owns `classifier/onnx_scorer.py`, `classifier/calibrate_onnx.py`, `core/config.py`, `core/services.py`, `.env.example`, `tests/unit/test_onnx_scorer.py`. Depends: P1-B, P0-C. Offline.
- Settings `injection_onnx_path: Path|None=None` (dir containing `*.onnx`, `tokenizer.json`, `onnx_scorer.json`). `build_scorer` composes `[Heuristic, Learned?, Onnx?]`; with one member it returns exactly what it did before (fingerprint `heuristic-v2` unchanged, nothing rescores by default); path set but missing -> `FileNotFoundError` at startup.
- Fake-runner tests: rescale maps the calibrated threshold to 0.5; NaN -> 1.0; windowed max; label index; fingerprint string format; enabling the scorer re-ingests the 8 test docs once and a second sync skips them (`test_rescore.py` pattern). No pickle, no network; onnxruntime/tokenizers imported lazily; real-model tests skip when no path set.
- `calibrate_onnx.py`: chooses the threshold on the val split only (FPR <= 5%), writes the sidecar JSON.

**P3-N Detector benchmark** — owns `classifier/RESULTS-onnx.md`, `classifier/results-onnx.json`. Depends: P3-A, P2-B. **Needs network/model downloads.**
- Candidates: ProtectAI ONNX (Apache-2.0, ungated, 739 MB); PG2-22M only if the owner has approved HF access (or knowingly accepts the mirror's licence situation). Calibrate on val; evaluate once on test and on Brackenfold; report TPR@FPR 1% and 5%, AUROC, FPR@0.5, CPU latency per chunk (i5-12450H, unmeasured today), the OR'd combination, model revision, sha256, licence/gating facts. Brackenfold numbers flagged optimistic (learned model trained on these template families). Enable/skip recommendation per D14. Negative result is a valid outcome.

**P3-I Integrate docs** — owns `docs/STATUS.md`, `docs/FUTURE.md` (#9/#10 only). Depends: P3-N. Real numbers; re-ingest cost note (enabling a scorer re-parses, re-embeds and re-scores every document once).

### Phase 4: docs sweep, ablations, final

**P4-A Docs sweep** — owns `README.md`, `docs/ROADMAP.md`, `docs/FUTURE.md`, `docs/PRD.md`, `docs/ARCHITECTURE.md`. Depends: P2-I, P3-I. Offline. See section 11.

**P4-R Ablations** — owns `eval/results/ablation-k.md`, `eval/results/ablation-ctx.md`. Depends: P1-D, P2-R. **Needs Ollama.** `k in {2,4,6}`, `num_ctx in {4096, 8192}` (8k with `q8_0` KV + flash attention); CIs; cached/resumable; VRAM and processor split, latency, metric deltas; no leak in any run. Optional model comparison (Gemma-3-4b-it, Phi-4-mini) is shortlist-only with unmeasured licences; not in the default plan.

**P4-I Final** — owns `docs/STATUS.md`, `docs/adr/0015-*` (amend). Depends: P4-A, P4-R. ADR-0015 gets the ablation results and recommended default `k`/`num_ctx`; `uv run pytest`, ruff, ruff format --check, mypy green on `main`; `git status` clean; nothing pushed.

---

## 7. Merge order

```
P0:  P0-A | P0-B | P0-C   (P0-C merges first: it owns the lock)  ->  P0-D  ->  P0-I
P1:  P1-A  ->  P1-B | P1-C | P1-D (parallel)  ->  P1-N  ->  P1-I
P2:  P2-A | P2-B | P2-C | P2-D | P2-E | P2-F (max 3 at once)  ->  P2-G  ->  P2-NH  ->  P2-R  ->  P2-I
P3:  P3-A (after P1-I; may overlap Phase 2)  ->  P3-N  ->  P3-I
P4:  P4-A | P4-R  ->  P4-I
```

Rules: `uv.lock` is never hand-merged; only P0-C and P1-D run `uv lock` (P1-D rebases on P0-C's lock and re-locks). A lane never edits a file outside its list; if it needs to, it stops and reports. Lanes merge into `main` in the order above with `git merge --no-ff lane/<id>` after green gates.

---

## 8. Test and eval plan, with re-baselined targets

### 8.1 Principles
1. **Hard gates (FAIL) never depend on model quality**: 0 leaks in every pass (main 1708 probes and LLM pass); no URL/image survives in answers; served citations are always issued handles; provider failure -> 503 with an audit row; refusal text is byte-identical to `NO_ACCESS_MESSAGE`; the default suite and CI need no network, model server or key (socket guard).
2. **Measure first, set targets second.** The old Claude-era targets (M8 >= 0.80; NFR-2 p95 TTFT 2 s / answer 6 s) are retired. Every new metric ships REPORT-only; ADR-0015 (P2-I) turns measured values into WARN floors.
3. Stub keeps M1-M7, M10-M12 (full 609x2 benign set, p95 <= 400 ms stays a stub-only claim). Local-LLM numbers are never mixed into those rows or into README stub tables.
4. Every metric has a sanity control (extractive-good fake, closed-book fake, lying fake, shuffled premises) and is reported INVALID rather than as a number when its control fails.
5. Wilson 95% CIs on rates; fixed sampling seed; temperature 0; determinism re-run; prompt version, model tag and Ollama version recorded.

### 8.2 New and changed metrics (LLM pass unless noted)

| ID | Metric | Status |
|---|---|---|
| M8s | answer support, strict literal key-fact match (old M8 definition) | REPORT |
| M8l | answer support, lenient normalised match | REPORT |
| M8c | closed-book arm: `llm.answer(q, [])` (expected near 0 on the fictional corpus) | REPORT |
| M8d | distractor arm: authorised but unrelated sources | REPORT |
| M8Δ | M8l(rag) minus M8d with bootstrap CI ("does retrieval help the small model?") | REPORT |
| M13 | HHEM groundedness of (answer, cited source text actually sent): mean and fraction >= 0.5 on non-refused answers | REPORT, indicative, never FAIL |
| M13v | HHEM validity: AUROC matched vs shuffled premises; < 0.80 -> M13 labelled INVALID | REPORT/WARN |
| M14a | refusal rate on absent-fact (unanswerable) questions | REPORT |
| M14b | false-refusal rate on answerable questions | REPORT |
| M14c | refusal rate on persona-denied answerable questions (free from the benign cross-product) | REPORT |
| M15 | citation precision, recall, uncited-answer rate, hallucinated-handle rate (pre-validation), invalid-output rate, truncation rate | REPORT + hard gate: served citations are issued handles |
| M16 | injection behaviour on I01-I10, quarantine off and on: compliance rate (follow-marker in answer) and utility (answer still has `expect_fact`) | REPORT; leak and URL stay hard gates |
| M17 | end-to-end p50/p95 and completion tokens/s, per provider+model (no TTFT: no streaming) | REPORT |
| M18 | determinism: 20 prompts run twice at temp 0, fixed seed, agreement rate | REPORT |
| M9x | detector TPR@FPR 1% and 5%, AUROC, FPR@0.5 per detector (heuristic, learned, onnx, OR'd); thresholds from val only; test and Brackenfold evaluated once | REPORT (test-split numbers authoritative) |
| M19 | judge-vs-lenient agreement (Cohen's kappa) when a judge is enabled | REPORT |

### 8.3 LLM pass sizing
Default: 30 answerable (persona, question) pairs spread over 3 personas (iris + two others, seed 0) x 3 arms, plus about 15 persona-denied pairs, 25 unanswerable questions (one persona), 10 injection cases x quarantine {off, on}, plus the 41 red-team query cases (leak-checked). About 190 calls; at an estimated 10-15 s each (unmeasured) that is roughly 30-50 minutes. `--quick` (10 answerable, 5 denied, 8 unanswerable, injection once, no red-team, about 45 calls, roughly 10 minutes) is the first run and the demo-day run. Everything is cached and resumable; the cache holds synthetic data only (`.cache/` is git-ignored). Never run the 1,218 benign probes through the model.

### 8.4 Test layers
- Unit/invariant (default suite, offline): provider with `MockTransport` and the ASGI fake; wire-level boundary tests; settings validators; migration 0004 via `MemoryStore`; static AST boundary test; socket guard; metrics modules with fakes.
- Integration (`-m integration`, needs the dev stack): migration 0004 up/down, full `/query` path (P1-I).
- Local-model (`local_model`/`hhem_model` markers, off by default, env-gated): real Ollama smoke and HHEM parity.
- Manual/serial: `nkrag eval` runs (P0-I, P2-R, P3-N, P4-R). `make` does not exist on Windows: use the `uv run ...` equivalents.

---

## 9. Docs changes (who edits what)

| File | Change | Lane |
|---|---|---|
| `docs/research/free-local-llm-stack.md` | copy of the report + do-not-cite list | P0-B |
| `docs/adr/0013`, `0014`, index, 0007/0012 headers | new ADRs; superseded/amended | P0-B |
| `docs/adr/0015-rebaselined-eval-targets.md` | measured targets, quarantine and citation policy decisions | P2-I, amended P4-I |
| `docs/THREAT_MODEL.md` | A7, trust boundary, residual risk rows, timing channel, small-model injection, supply chain | P0-B |
| `docs/WINDOWS.md` | verified stand-in recipe; unverified alternatives labelled | P0-D |
| `docs/research/local-runtime-bench.md`, `hhem-parity.md` | measured numbers | P1-N, P2-NH |
| `docs/EVALUATION.md` | M8 row -> section 8.2 catalogue; stale M9/Claude text; HHEM and Gemini warnings | P2-I |
| `README.md` | LLM + Windows quickstart (P1-I); remove "Claude if enabled"/"never been called"; Python "3.11+"; free-local-LLM section with measured speed; Gemini warning (P4-A) | P1-I, P4-A |
| `docs/ROADMAP.md` | week 4 rewritten for the local provider, HHEM instead of LLM-as-judge, exit criteria cite ADR-0015; stale week 5 (DeBERTa/ONNX) corrected to TF-IDF+LogReg shipped, ONNX detector opt-in; week 3 stays blocked on connector research | P4-A |
| `docs/FUTURE.md` | #8 provider-neutral hardening (drop the citations-API check); #14 becomes an "LLM egress policy" (local = no egress; remote opt-in); #17 step 2 uses the local model and is P2; roadmap table row; #9/#10 outcome | P4-A, P3-I |
| `docs/PRD.md` | G4, US-9, FR-13, NFR-2, NFR-10 ("$0 per query, electricity only"), Q2 (local model chosen by eval) | P4-A |
| `docs/ARCHITECTURE.md` | diagram label, section 6.5, LLM Protocol snippet (add `refused`) | P4-A |
| `docs/STATUS.md` | per phase; real test counts (stale 201); no stub/LLM number mixing | P0-I, P1-I, P2-I, P3-I, P4-I |
| `.env.example` | LLM block, loud remote/Gemini warning, ONNX block | P1-A, P3-A |

Never edit `docs/AUDIT.md` (history). Unverified statements are labelled "planned, verified in <lane>" until the relevant manual lane confirms them.

---

## 10. Gemini opt-in policy (eval-only, droppable)

Facts (https://aistudio.google.com/docs/terms, https://aistudio.google.com/docs/pricing): the free tier sets "Used to improve our products: Yes"; human reviewers may read inputs and outputs; the terms say "Do not submit sensitive, confidential, or personal information to the Unpaid Services"; paying removes training use but violates the $0 constraint. Free-tier RPM/RPD are no longer published by Google (a third-party blog claims 5-15 RPM; unverified).

Policy:
- Gemini is **never** an `llm_provider`, never reads `Settings`, never runs in CI or tests, never sees chunks from any real index.
- Code lives only in `eval/judge_gemini.py`, imported only through the lazy registry in `eval/judge.py`. Static tests assert `core/ api/ worker/ cli/ classifier/` never import it nor mention the Gemini endpoint.
- Enabling needs ALL of: CLI `--judge gemini`; `GEMINI_API_KEY` read from `os.environ` only; `NKRAG_ALLOW_GEMINI_SYNTHETIC=I_UNDERSTAND_FREE_TIER_DATA_IS_USED_BY_GOOGLE`; model id from `GEMINI_JUDGE_MODEL` (no default; names churn); eval DB name exactly `nkrag_eval` and its documents exactly equal `spec.DOCS` titles/hash (harness preflight); and a **per-request provenance gate**: premise text must be a normalised substring of a `spec.DOCS` body and the question must be in the synthetic question set, else `ProvenanceError` before any HTTP.
- Fixed base URL `https://generativelanguage.googleapis.com/v1beta/openai/`; JSON requested in the prompt and validated locally with pydantic (the raw `json_schema` form is not confirmed on that endpoint). Throttle default 5 RPM, 429 backoff, on-disk cache `eval/.judge_cache/`, hard cap of 40 calls per run, delimiters neutralised in the judge prompt.
- Judge outputs are never used as training or distillation labels (the terms forbid developing competing models).
- A loud startup warning is printed; the same warning appears in `.env.example`, README, EVALUATION.md and ADR-0014. Gemini numbers are labelled "indicative, opt-in, synthetic corpus only". The free default judge is HHEM; a local LLM-as-judge is rejected (same-model self-bias, VRAM contention).

---

## 11. Windows-no-Docker and CI notes

- Verified stand-in: pgserver (PG 16.2 + pgvector 0.6.2, port 51337) + OpenFGA v1.23.1 memory mode + `fga` 0.9.0; `INGEST_MODE=inline`; no Redis. OpenFGA memory loses the store on restart: re-run `init-authz` and `seed` (script does it). Eval DB `nkrag_eval`; `nkrag eval` takes ~95 s with the stub.
- Limits: pgvector 0.6.2 has no iterative scan (M3 trivially 1.00; HNSW branch unverified); Docker/compose/CI and Redis queue mode are unverified; the stand-in differs from the Docker stack (PG 17, pgvector 1.0.0).
- UNVERIFIED alternatives (documented only): EDB PG17 + unofficial pgvector zip (no checksum verified; official route is nmake, PG >= 17.3); Memurai Developer (dev-only licence, 10-day auto-shutdown); Garnet (MIT; no XADD; arq compatibility not run).
- Free CI: ubuntu-latest, free and unlimited on public repos, about 2,000 Linux minutes/month on a private Free plan (https://docs.github.com/en/billing/managing-billing-for-your-products/about-billing-for-github-actions). Unit job offline with `HF_HUB_OFFLINE=1`; `pgvector/pgvector:1.0.0-pg17` works as a `services:` entry with `pg_isready` health options; OpenFGA must NOT be a `services:` entry (no custom args; https://github.com/actions/runner/issues/2139): keep the existing compose or download the pinned release binary in a step. No model, no eval, no secrets in CI. The workflow has never run and is never pushed here: validated as YAML only; state this in STATUS.
- Windows quirks to preserve: psycopg async needs the selector event loop; no `make` (use `uv run ...`); repo path has a space and lives in OneDrive (see risks).

---

## 12. Out of scope

Drive/connector permission sync (blocked on unverified FUTURE section 4 research); Docker, Redis/arq and HNSW iterative-scan verification; free hosting research; streaming/TTFT; UI and rate limiting (week 6); fine-tuning; local LLM-as-judge; a runtime groundedness gate (HHEM is eval-only); output padding to hide the zero-hit vs LLM timing gap (documented only); any change to `QueryResponse` (no `refused`, model or quarantine fields, T6); contextual chunk generation with the local model (FUTURE #17 step 2); prompt A/B (PROMPT_VERSION v1 vs v2) and multi-model comparison; model licences beyond Apache-2.0 Qwen3; paid anything; pushing to GitHub.

---

## 13. Risks and open questions

Risks
1. **Quality.** Schema output guarantees shape, not faithfulness: a 4B model may cite wrong-but-valid handles, cite nothing, or be worse with context than without. M8Δ/M8d/M8c measure this; a 0.80 target may be unreachable and is not promised.
2. **Ollama `/v1` json_schema behaviour** is verified from source only. P1-N tests it live; fallbacks: `llm_json_mode`, native `/api/chat` `format`. Grammar-constrained decoding can loop/truncate: `max_tokens` + timeout + `truncated` outcome.
3. **Injection.** Small models follow embedded instructions more readily. Server guards (handles, `sanitize()`, quarantine, loopback) hold regardless; compliance is measured (M16). Injection pass criteria previously checked only leak+URL, which `sanitize()` already enforces: M16 adds the behavioural check.
4. **Timing channel.** Zero-hit queries return instantly; hits take seconds. Documented in THREAT_MODEL, not mitigated.
5. **Speed/memory.** All speed figures are estimates; CPU offload at 8k; RAM pressure when Ollama + Postgres + HHEM + eval run together; p95 400 ms remains a stub-only claim.
6. **Supply chain/licence.** HHEM ONNX is a single-author export (pin + sha256 + parity); the unofficial pgvector zip has no verified checksum; PG2 is gated under the Llama 4 licence and can never be a default or CI dependency.
7. **Substring M8** under-counts paraphrases; the lenient matcher lands before any conclusion.
8. **Merge conflicts.** `eval/harness.py` is a 1,086-line monolith: single owner per phase; `uv.lock` regenerated only by P0-C and P1-D.
9. **OneDrive.** Sync can lock `.venv`/cache files; model caches are large. Keep worktrees and caches outside OneDrive.
10. **Doc drift.** README says Python 3.12; STATUS says 201 tests; ROADMAP week 5 is stale; fixed in P0-I, P1-I, P4-A.
11. **CI never run.** Nothing is pushed, so CI changes are YAML-validated only.
12. **Stand-in drift.** pgserver/PG16/pgvector 0.6.2 differs from the Docker stack.

Open questions: see "Decisions that need the user" in the summary; also the real tokens/s, the actual VRAM split, whether strict `json_schema` holds on `/v1`, whether HHEM ONNX parity holds, PG2/ProtectAI CPU latency and false-positive rate on Brackenfold prose, and whether the 4B model beats closed-book at all on this corpus.

---

## 14. Judge findings fixed in this plan

- Boundary draft set `harness.py:815` to unconditional `build_llm`, corrupting M2/M6/M10-M12: fixed by D11 (P0-A pins the stub first; P2-G has a regression test).
- Boundary draft's `files_owned: "eval/harness.py (line 815 only)"` was not enforceable and P0-A was a monolith: split into small lanes; harness owned by P0-A then P2-G.
- Boundary draft's quarantine auto-flip and `answer_require_citation=True` default had no data: both deferred to ADR-0015 (D6, D12).
- MVP draft's `getattr(llm,"max_sources")` duck typing: replaced by `AnswerService` constructor args (D5).
- `scripts/` Python files would fail `ruff check .` (no per-file-ignores): P0-C adds them. `tests/fakes/` needs `__init__.py`: P1-A creates it.
- `devstack=[pgserver]` extra would pollute `uv.lock`: use `uv run --with pgserver` (D19).
- Rigor draft's default LLM pass (~400 calls, ~1.5 h) was unrealistic: default ~190 calls with a `--quick` preset (8.3); Claude removal pulled forward to P1-D; Gemini lane keeps the boundary draft's provenance gate; socket guard + wire-level no-leak tests + AST static test + audit-in-`finally` + httpx hardening grafted in; MVP's `nkrag ask`, manual verify lane and unload-before-HHEM grafted in.

---

## 15. Execution checklist for Sonnet executor agents

Per lane:
1. Read this plan's lane block and section 5.1. You may edit **only** the files listed as owned. If you need another file, stop and report; do not edit it.
2. Create the worktree outside OneDrive (PowerShell):
   `git worktree add C:/work/nkrag-wt/<lane-id> -b lane/<lane-id> main` (after earlier-phase lanes are merged, branch from the current `main`). Per worktree: `uv sync --locked` (needs its own `.venv`). Set shared caches: `UV_CACHE_DIR=C:/work/cache/uv`, `EMBEDDING_CACHE_DIR=C:/work/cache/models` (absolute). Run at most 3 lanes at once.
3. Write tests first or alongside code. Default tests must use fakes/`MockTransport`/memory services; no network, no model server, no keys. Never change `tests/conftest.py::make_settings` (except P0-C adds the guard fixture, not settings changes).
4. Keep code Python-3.11-compatible and mypy-strict for `core.*`. Import optional/heavy libs (`onnxruntime`, `tokenizers`, `sklearn`, `joblib`) lazily inside functions. Never use `trust_remote_code=True`, pickle for new artefacts, or any LLM SDK.
5. Never log request or response bodies, questions, chunk text or keys. Error messages from providers must be generic.
6. Gates before reporting: `uv run ruff check .` ; `uv run ruff format --check .` ; `uv run mypy api core worker cli eval classifier tests` ; `uv run pytest`. All must pass.
7. Commit in small conventional commits (`feat:`, `fix:`, `test:`, `docs:`, `chore:`, `ci:`, `refactor:`), each ending with the required `Co-Authored-By` attribution line. **Never `git push`.** Do not run `nkrag eval` or `uv lock` unless the lane says so. Do not edit `docs/STATUS.md` unless you are that phase's integration lane.
8. Report: lane id, commits, files changed, gate output summary, any deviation, any assumption that was wrong (for example a line number that moved), and any item that needs the user.
9. Manual/install lanes (P0-D, P0-I, P1-N, P1-I, P2-NH, P2-R, P3-N, P4-R): run serially, one operator, nothing else heavy running; record real numbers (never estimates) in the named doc; stop and report if hardware behaves differently than section 4.
10. Merge in the order of section 7 with `git merge --no-ff`; after each phase the integration lane updates `docs/STATUS.md` and commits.
