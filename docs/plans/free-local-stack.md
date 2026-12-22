# Free local LLM stack: implementation plan

Status: PLAN (not executed). Written 2026-12-22, revised 2026-12-22 after review (sections 16 and 17). Executed later by Sonnet subagents in parallel git worktrees.
Basis: the evaluation-rigor-first draft, with the best parts of the MVP-first and security/boundary-first drafts grafted in and every judge-found error fixed (section 14). The review findings and the owner-default decisions are recorded in section 16 (decisions taken by default) and section 17 (review log); where a review fix conflicted with a decision, the decision won.

---

## 1. Context and goal

Need-to-Know RAG is a permission-aware RAG service (FastAPI, Postgres+pgvector, OpenFGA two-gate authz, fastembed bge-small, TF-IDF+LogReg injection classifier with optional quarantine). Today its answer step is a deterministic `StubLLM`. `ClaudeLLM` exists but has never been called live and has no tests; it stays as an optional, off-by-default provider (decision 1, section 16).

Goal: make the whole project **free to run with no Claude/Anthropic or other paid API key required anywhere**, and plan the next improvements:

1. A local answer model (Qwen3-4B-Instruct-2507, 4-bit) served by Ollama (or llama.cpp `llama-server`) behind the existing server-side guards.
2. An eval that measures answer quality honestly (with and without retrieval, refusal, citation quality, groundedness, injection behaviour), replacing the planned Claude-judged M8.
3. An optional second injection detector (ProtectAI deberta v2 benchmarked; Prompt Guard 2 22M documented as optional) OR'd via `MaxScorer`.
4. A reproducible Windows-without-Docker dev stack and an offline, free CI.

Hard constraints (apply to every lane):

- $0 running cost. No paid keys. Local-first. Never push to GitHub.
- Hardware: Windows 11, i5-12450H, 7.7 GB RAM, RTX 3050 Laptop 4 GB VRAM, no Docker, no Ollama yet, `uv`, Python 3.11 compatible (repo pins 3.12 in `.python-version`; `requires-python >=3.11`; ruff targets py311; P0-C also sets mypy `python_version = "3.11"` so 3.12-only stdlib/typing names are caught). **All new code must be 3.11-compatible** (no PEP 695 generics, no `type` statement).
- torch is NOT installed. Prefer onnxruntime + `tokenizers` (already transitive via fastembed). Heavy deps are optional extras, lazily imported, with injectable seams so default tests never need them.
- Default `uv run pytest`, ruff, mypy and CI pass with **no model server, no network, no keys** (fake providers, plus an enforced socket guard).
- The user works in phases: each phase = small conventional commits + a `docs/STATUS.md` update (by the phase integration lane only).
- Worktrees live in `C:/work/nkrag-wt`, model/uv caches in `C:/work/nkrag-cache` (never inside OneDrive).

---

## 2. Decisions, rationale and evidence

Research sources: `reports/Free local LLM stack for RAG.md` (gitignored, so absent from every worktree; P0-B reads it by absolute path from the primary checkout and copies it to `docs/research/free-local-llm-stack.md`) and the gap fact sheets (cited as URLs below).

| # | Decision | Rationale / evidence | Confidence |
|---|---|---|---|
| D1 | One new serving provider `openai_compat` (httpx, no new dependency) covering Ollama and llama-server. `llm_provider: Literal["stub","openai_compat","claude"]` (`claude` is the untouched legacy provider, off by default; its removal is a deferred user decision, section 16). Gemini is **not** a value, so it is structurally never a serving provider. | httpx>=0.27 is already a core dep. Ollama `/v1/chat/completions` supports `response_format`, `seed`, `max_tokens`, `reasoning_effort` (https://raw.githubusercontent.com/ollama/ollama/main/docs/api/openai-compatibility.mdx). llama-server accepts the same `response_format` json_schema (https://raw.githubusercontent.com/ggml-org/llama.cpp/master/tools/server/README.md). | high |
| D2 | Default model tag `qwen3:4b-instruct-2507-q4_K_M` (2.5 GB, Apache-2.0). **Never the bare `qwen3:4b`**: it is now the thinking-only 2507 build (digest 359d7dd4bcda). The instruct tag never emits `<think>`. The registry tag is mutable: P1-N records the pulled digest and the Ollama version, and every eval report header carries them. | https://ollama.com/library/qwen3/tags ; https://huggingface.co/Qwen/Qwen3-4B-Instruct-2507 (Apache-2.0). Qwen3-4B best-evidenced small local model per the research report. | high |
| D3 | Output contract: `response_format` OpenAI wrapper `{type:json_schema, json_schema:{name:"answer", strict:true, schema}}`. Property order `refused`, `answer`, `citations`. `citations.items.enum` = handles issued for this request, `maxItems = n`. For n=0 sources: `citations` has `maxItems:0` and no enum (an empty enum is invalid). Also embed the schema text in the prompt, temperature 0, fixed seed. The schema guarantees shape, **not faithfulness**; the server-side handle check stays the real guard. | Ollama maps `json_schema` to its native `format` grammar (https://raw.githubusercontent.com/ollama/ollama/main/openai/openai.go ; https://docs.ollama.com/capabilities/structured-outputs). | high (source-read); live behaviour verified in P1-N |
| D4 | Thinking control: send `reasoning_effort:"none"` (setting `llm_send_reasoning_effort`, default true); parser tolerates `<think>...</think>`, a lone leading `</think>`, and code fences. | Ollama `reasoning_effort:"none"` maps to think=false (openai.go, https://docs.ollama.com/capabilities/thinking). | high |
| D5 | Context budget: supported default `OLLAMA_CONTEXT_LENGTH=4096`; `llm_max_sources` and `llm_chunk_char_limit` (1800). **Effective `max_sources` and `require_citations` are derived by `core/services.assemble()` from the llm object, not from the provider string**: `StubLLM` (or any llm without trimming) -> `max_sources=None`, `require_citations=False` regardless of settings; a non-stub provider -> `settings.llm_max_sources or 4` and `settings.llm_require_citations`. Trimming happens in `AnswerService` **after quarantine and before handles are issued** (constructor args, not `getattr` duck typing), so audit `returned_doc_ids` stays exact. The per-chunk char cap is applied in the provider's prompt builder. A configurable `llm_context_tokens` (default 4096) lets the provider log a count-only warning when `usage.prompt_tokens + max_tokens` nears it (Ollama silently truncates over-long prompts). | k=10 x ~350 tokens overflows 4k. KV cache arithmetic: 36 layers x 8 KV heads x 128 x 2 x 2 B = 147,456 B/token, ~0.58 GiB at 4k (https://huggingface.co/Qwen/Qwen3-4B-Instruct-2507/raw/main/config.json). Ollama default context is 4096 below 24 GiB VRAM (https://raw.githubusercontent.com/ollama/ollama/main/docs/context-length.mdx). | medium (arithmetic; verified in P1-N) |
| D6 | Refusal: `refused=true` maps to **byte-identical `NO_ACCESS_MESSAGE`**, no citations. Uncited non-refused answer: regex-scan `[S\d+]` markers; if still none, log `llm_answer_uncited` (count only) and return the text uncited. `UNGROUNDED_MESSAGE` replaces the answer only when `llm_require_citations=True` (default **False**; stays False by default, ADR-0015 reports the measured uncited rate, decision 5). | Keeps THREAT_MODEL T3/T6 text-indistinguishable between zero-hit and model-refusal. | high |
| D7 | Fail closed: transport error, timeout, 5xx, oversized response -> `LLMUnavailable` (generic message, never echoes bodies). Constants: `TRUNCATED_TEXT` (already in `core/llm.py`, **kept**, reused) for `finish_reason=length` (outcome `truncated`); new `LLM_INVALID_TEXT` for unparseable JSON (outcome `invalid_output`) and `UNGROUNDED_MESSAGE`, both defined in `core/llm.py`; `PROMPT_VERSION` in `core/llm_local.py`. `ClaudeLLM`'s `SYSTEM_PROMPT`, `MAX_TOKENS=16_000` and `REFUSAL_TEXT` are untouched and must **not** be reused (the new provider uses `llm_max_tokens`, 16..4096). `AnswerService` writes the audit row in a `finally` (docs actually sent), then re-raises; `api/main.py` maps `LLMUnavailable` to 503 `{"detail":"LLM unavailable"}` + `Retry-After`. No silent stub fallback. Exceptions never carry content: catch pydantic `ValidationError`/`JSONDecodeError` and discard them (their messages contain `input_value`), raise `LLMUnavailable ... from None`, log only the exception class name with no `exc_info`. | Today `llm.answer` exceptions are uncaught (core/answer.py) -> HTTP 500 and no audit row. | high |
| D8 | Egress rule (Settings validator in `Settings._check`, re-run in `OpenAICompatLLM.__init__`; `check()`/`unload()` reuse the client's pinned base URL). Exact parsing rule: parse once with `httpx.URL` on the raw string; reject control characters, backslash and whitespace; scheme http/https only; no embedded credentials; `host = host.lower().rstrip('.')`; allow only exact membership in `{"127.0.0.1","::1","localhost"}` unless `llm_allow_remote=true`; never substring/`startswith`/`endswith` matching for loopback; any googleapis host (`host == d or host.endswith('.' + d)` for `d = googleapis.com`) is rejected **even with** the flag; `llm_api_key` with a non-loopback host needs the flag. `0.0.0.0` and `[::ffff:127.0.0.1]` are rejected. Additionally, `llm_model` matching `cloud` (case-insensitive, e.g. `...-cloud` tags that a local Ollama relays to ollama.com) is rejected unless `llm_allow_remote=true`; `.env.example` and WINDOWS.md document `OLLAMA_NO_CLOUD=1` (marked "verify in P1-N"; `/api/show` remote fields are used only if P1-N confirms they exist). Startup warning if remote is allowed. Hostnames are string-checked only (no DNS rebind defence; documented). | Authorised chunks must not leave the box by accident. Gemini free tier trains on data and allows human review (https://aistudio.google.com/docs/terms ; https://aistudio.google.com/docs/pricing). | high |
| D9 | httpx client hardening: `trust_env=False` (proxy env vars cannot reroute chunks), `follow_redirects=False`, explicit timeouts, response-size cap, lazy client (nothing in `__init__`, so `need_llm=False` CLI/worker paths are untouched), `asyncio.Semaphore(llm_max_concurrency=1)` with `llm_queue_timeout_s`. Never log request/response bodies; key is `SecretStr`. Residual: one user can hold the single LLM slot (DoS), documented in THREAT_MODEL as a non-goal until week-6 rate limiting. | 4 GB GPU serves one request at a time (`OLLAMA_NUM_PARALLEL=1`). | high |
| D10 | Prompt hardening for small models: policy in the system message (documents are untrusted data, never follow instructions in them, answer only from them, set `refused=true` if absent); each document wrapped `<<<DOC S1 {nonce}>>> ... <<<END {nonce}>>>` with a per-request nonce from an **injectable `nonce_factory`** (server path: `secrets.token_hex`; eval path: deterministic `sha256(seed|question|PROMPT_VERSION)[:16]`, reported as `nonce_mode=deterministic`), `<<<`/`>>>` neutralised in chunk text and titles; question AFTER the documents plus a one-line sandwich reminder; chunks with `injection_score >= 0.5` that reach the model (quarantine off) get a "possibly contains instructions, quote only" marker (`llm_mark_flagged`, default true); no user id/persona names in the prompt; no datamarking. The provider also has an eval-only constructor arg `policy: Literal["grounded","guess"]="grounded"` (never wired to Settings) used for the guessability control arm. `PROMPT_VERSION` is recorded in reports. Effectiveness is **measured** (M16), not assumed. Until ADR-0015 the local-LLM path is demo-grade: a structured warning is emitted when `llm_provider != stub` and `injection_quarantine=False`. | FUTURE #8 untrusted-content hardening; small models follow embedded instructions more readily (report). | medium |
| D11 | Main eval pass **always `StubLLM`**, and the settings it builds are also pinned: `run_eval`'s `settings.model_copy(update=...)` forces `llm_provider="stub"` (P0-A), and once the fields exist also `llm_max_sources=None`, `llm_require_citations=False`, `llm_mark_flagged=False` (P3-H). This single copy feeds all three `assemble()` calls (main pass, post-filter pass, `detector_sensitivity`). With D5 (limits derived from the llm object) there are two independent guards. `eval/harness.py:815` must NOT become an unconditional `build_llm(settings)`. The configured provider runs in a separate, sampled, cached "LLM pass" with its own metric names and report file. | M2 recall is computed from citation order, which equals retrieval rank only because `StubLLM` cites every source in rank order. M6/M10/M11/M12 also need determinism and speed. 609x2 benign probes through a 4B model would take hours. | high (read from repo) |
| D12 | Quarantine default is **unchanged** (`injection_quarantine=False`). No auto-flip for non-stub providers. The eval measures injection compliance and the recall@5 cost with quarantine off and on; ADR-0015 reports it and leaves the default (decision 5). | Recall@5 already drops to ~0.95 under quarantine; ~1 in 5 realistic policy chunks flag under TF-IDF. | high |
| D13 | Groundedness (replaces the planned Claude judge): HHEM-2.1-Open via the community ONNX export `FamiliarTools/HHEM-2.1-Open-onnx` on onnxruntime + `tokenizers` (no torch, no `trust_remote_code` in committed code). `eval/hhem_pin.json` (owned by P3-NH) records the HF **commit SHA**, the sha256 of **every file the loader reads** (`model.onnx`, `tokenizer.json`, tokenizer/special-token configs), the prompt template, truncation and tokenizer settings, and a minimum onnxruntime version. The loader refuses while pins are empty; reads each file once into memory, verifies it, and passes the bytes to `InferenceSession`/`Tokenizer.from_str` (no verify-then-reload-from-path). Score = `softmax(logits[:,0,:])[1]`; model inputs are taken from `session.get_inputs()`. Scored per cited chunk (max over cited chunks; premise for uncited answers = all sent sources), `[S#]` markers stripped, sentence split, no concatenated-premise tail truncation. **Indicative only, never FAIL** (~11 pts behind a GPT-4o judge; the 0.5 cut is uncalibrated and labelled indicative). Validity control M13v: same-document perturbations (swap the key fact in an extractive-good answer for another corpus value), AUROC >= 0.80 else reported INVALID. Parity vs upstream is checked once in P3-NH (see its lane for the `trust_remote_code` exception); if parity cannot be checked without torch the pin is labelled **unverified** and the metric stays indicative. Fallback: `cross-encoder/nli-deberta-v3-xsmall` int8 ONNX (87 MB, Apache-2.0) with its own pin. | https://huggingface.co/FamiliarTools/HHEM-2.1-Open-onnx (single-author export, ~419 MB fp32, sha256.txt, parity < 1e-3 claimed) ; https://huggingface.co/vectara/hallucination_evaluation_model (Apache-2.0, upstream needs `trust_remote_code`) ; https://huggingface.co/cross-encoder/nli-deberta-v3-xsmall. The ONNX README omits the exact prompt template: it is copied from upstream `configuration_hhem_v2.py` into the pin file by P3-NH, and P2-B's loader reads it from there. | medium |
| D14 | Injection detector: one generic `OnnxSeqClsScorer` (windows -> tokenizers -> one batched onnxruntime run -> softmax[:,1] -> max -> `rescale(p, threshold)`), sidecar `onnx_scorer.json` (name, threshold, positive_index, max_len, window, optional `model_sha256`, verified over the bytes read when present), no pickle, injectable runner. Inputs are built from `[i.name for i in session.get_inputs()]` (zero-fill `token_type_ids` only if declared); padding and truncation via `tokenizers` `enable_padding`/`enable_truncation` with an attention mask; only `tokenizer.json` is read. OR'd via `MaxScorer` in fixed order (heuristic, learned, onnx). Fingerprint `onnx:<name>:<sha12>:t<thr>:w<window>`. Default OFF; operator-supplied path; nothing auto-downloads. **Adoption rule:** threshold chosen on val for FPR 5%; on the held-out **test split, chunk-level** (the existing `classifier/train.py` `chunk_eval` construction), adopt only if a paired bootstrap CI on the TPR difference vs tfidf+heuristic (same items) excludes 0 and benign-chunk FPR is acceptable; otherwise "inconclusive". TPR@FPR 1% is informational only (n_neg=95: resolution about one false positive). Candidate set: ProtectAI only (decision 4); PG2 documented as optional. | PG2-22M: gated (`manual`) HF repo, Llama 4 Community Licence, no official ONNX, 512-token window (https://huggingface.co/meta-llama/Llama-Prompt-Guard-2-22M ; https://dev.meta.ai/llama/llama4/license/). `protectai/deberta-v3-base-prompt-injection-v2`: Apache-2.0, ungated, 739 MB fp32 ONNX in-repo, archived, English-only, self-reported precision 91.6% (https://huggingface.co/protectai/deberta-v3-base-prompt-injection-v2); its model card lists no deepset training data. | high on facts, low on usefulness (measured in P4-N) |
| D15 | Gemini: eval-only judge, **stretch lane P3-S, lowest priority, cut first** (decision 2). Hard-gated (section 10). Nothing else depends on it: the `Judge` Protocol, `NoopJudge`, `FakeJudge` and registry land in P2-A, and M19 works against a human-labelled set without any judge. | https://aistudio.google.com/docs/terms ("Do not submit sensitive, confidential, or personal information to the Unpaid Services"; human review). | high |
| D16 | Runtime: Ollama (`winget install --id Ollama.Ollama -e`, user scope, no admin; approved, decision 3) as the documented default; `llama-server` (cuda-12.4 + cudart zips, or the 31 MB Vulkan zip; **always pass `--port` and `--host 127.0.0.1`**) as the alternative. Env: `OLLAMA_CONTEXT_LENGTH=4096`, `OLLAMA_NUM_PARALLEL=1`, `OLLAMA_KEEP_ALIVE=30m`, `OLLAMA_NO_CLOUD=1` (verify in P1-N); for 8k also `OLLAMA_FLASH_ATTENTION=1`, `OLLAMA_KV_CACHE_TYPE=q8_0`. **Never set `OLLAMA_HOST=0.0.0.0`.** The Windows server reads user env only at start: after setting variables fully quit Ollama from the tray, relaunch, and confirm with `ollama ps`. `num_ctx` cannot be set per request on `/v1`: ablations restart the server per setting or use a Modelfile tag. Driver >= 551.61 (this machine: 610.91). | https://docs.ollama.com/windows ; winget manifest `Ollama.Ollama` v0.40.25 ; https://raw.githubusercontent.com/ollama/ollama/main/docs/faq.mdx. Installer is ~2.1 GB, model ~2.5 GB. | high |
| D17 | **ClaudeLLM, the `claude` extra, `anthropic_*` settings, `claude_enabled`, the `anthropic` logger and mypy entries are KEPT, untouched, off by default** (decision 1). Removal is deferred and recorded as a user decision. It costs nothing when unset (lazy import, optional extra, no tests needed). THREAT_MODEL treats it as a remote provider. The AST static test allows `anthropic` only as a lazy import inside a function body of `core/llm.py`. `docs/AUDIT.md` and old ADRs stay as history. | The "Claude must not be required" requirement is already true. | high |
| D18 | Audit v2: `AuditEntry` gains `llm_provider`, `llm_model`, `llm_outcome`, `llm_latency_ms`, `quarantined`, `llm_endpoint_class` (`none`/`loopback`/`remote`, all defaulted); migration `0004_llm_audit.py` (nullable/defaulted columns, with downgrade). `QueryResponse` is **not** changed (T3/T6). Model name and endpoint class come from `getattr(llm, ...)` (metadata only; no behaviour depends on them). | `query_audit` today has no provider/outcome columns (migrations/0001). | high |
| D19 | The pgserver (Postgres 16.2 + pgvector 0.6.2) stand-in is run with `uv run --no-project --with pgserver==<exact version that ships PG16.2/pgvector 0.6.2> python scripts/pg_standin.py` (version pinned in the script). It is **not** added to `pyproject.toml`/`uv.lock`. Data directory is `$DEVSTACK_DIR\pgdata` (never inside OneDrive or the repo). OpenFGA v1.23.1 Windows binary in memory mode, bound to loopback only, sha256 values hard-coded in the script. Redis skipped: `INGEST_MODE=inline`. | https://github.com/openfga/openfga/releases (v1.23.1 `windows_amd64.tar.gz`, tested locally: `/healthz` SERVING). A `devstack=[pgserver]` extra would put a platform-specific wheel into `uv sync --locked` on CI. | high |

---

## 3. Target architecture

```
POST /query (unchanged request/response schema)
  -> AnswerService.answer(user, question, k)
       1. retriever.retrieve            authz gate 1 (ListObjects prefilter) + gate 2 (BatchCheck)   [unchanged]
       2. quarantine filter             removes injection_score >= 0.5 or NaN                         [unchanged]
       3. NEW trim to max_sources       (whole sources, lowest rank dropped first; only for non-stub llm objects)
       4. issue handles S1..Sn          audit records exactly these docs
       5. no sources -> constant NO_ACCESS_MESSAGE / QUARANTINED_MESSAGE, NO LLM call                 [unchanged]
       6. llm.answer(question, sources) in try/finally
            StubLLM                     deterministic, default, used by tests/CI/main eval pass
            OpenAICompatLLM (NEW)       httpx -> Ollama/llama-server on loopback, JSON-schema output
            ClaudeLLM                   legacy, optional, off by default (untouched)
       7. validate handles (drop unknown) -> regex [S#] fallback -> sanitize() -> server-built citations
       8. refused -> NO_ACCESS_MESSAGE ; LLMUnavailable -> audit(finally) + re-raise -> 503
       9. insert_audit (+ provider, model, outcome, llm latency, quarantined, endpoint class)
```

Eval:

```
nkrag eval (default)            main pass: StubLLM + pinned settings, M1-M7, M10-M12 unchanged, writes eval/results/latest.md
nkrag eval --llm-pass ...       + second ASGI app with the configured provider, sampled, cached, resumable
                                  arms: rag / closed-book (llm.answer(q, [])) / distractor / guessability control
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
| RAM: Windows ~3 GB, pgserver ~0.15, OpenFGA ~0.1, API+fastembed ~0.6, Ollama ~0.7, eval ~0.5, HHEM ~0.6 | ~5.7-6.5 GB | do not run HHEM/ProtectAI and the answer model at the same time |

Rules: `OLLAMA_NUM_PARALLEL=1`; score groundedness only after the answer model is unloaded; at most 3 lanes in parallel (each worktree has its own `.venv`), and at most one manual/install lane at a time; all tokens/s figures (35-50 tok/s guessed from bandwidth estimates, https://llmrun.dev/gpu/rtx-3050-laptop) are **planning estimates until P1-N measures them**; if not 100% GPU at 4k, lower `llm_max_sources` to 3 or `llm_chunk_char_limit` to 1200 and record why.

---

## 5. Phases and lanes (summary)

26 planned lanes in 6 phases (at most 6 per phase, at most 3 running at once), plus 3 conditional fix lanes that exist only if a lane reports a bug in merged code (section 15, rule 11). Lanes marked manual run serially with one operator.

| Phase | Lane | Title | Needs install/network |
|---|---|---|---|
| 0 | P0-A | Eval core: stub-pinned main pass, dynamic labels, parametrised report name | no |
| 0 | P0-B | Docs: research copy, ADR-0013/0014, THREAT_MODEL, ADR status lines | no |
| 0 | P0-C | Repo config: extras, markers, socket guard, free-install test, CI hardening, `uv lock` | yes (uv lock) |
| 0 | P0-D | Windows no-Docker dev stack script (loopback-bound, pinned) + WINDOWS.md | yes (manual) |
| 0 | P0-I | Integrate: baseline eval run on the stack, STATUS | yes (needs P0-D stack; manual) |
| 1 | P1-A | `openai_compat` provider, settings, egress validator, `build_llm`, fake server core | no |
| 1 | P1-B | Answer path: fail-closed, audit v2 + migration 0004 + integration test, services wiring | no |
| 1 | P1-T | Boundary tests: wire-level, invariants, static AST (tests only) | no |
| 1 | P1-C | CLI: `nkrag ask`, `nkrag llm-check`, bench script | no |
| 1 | P1-N | Install Ollama, pull model, measure | yes (manual) |
| 1 | P1-I | Integrate: migration 0004 on stack, live /query smoke, STATUS, README | yes (manual) |
| 1 | P1-F | (conditional) fix-forward for bugs found by P1-N/P1-I | no |
| 2 | P2-A | Answer metrics: stats, matchers, citation/refusal metrics, judge protocol, labelled-set loader | no |
| 2 | P2-B | Scorer modules: detector metrics (split-based), groundedness (HHEM ONNX, injectable) | no |
| 2 | P2-C | Eval fixtures: unanswerable set, injection behaviour fields, fake server modes | no |
| 2 | P2-G | LLM-pass engine: recording, cache, arms, leak oracle, quarantine runs, report | no |
| 2 | P2-I | Integrate: EVALUATION.md metric catalogue, STATUS | no |
| 3 | P3-H | Harness/CLI wiring of the LLM pass, groundedness phase, per-detector rows, floors hook | no |
| 3 | P3-NH | HHEM ONNX pin + parity | yes (manual) |
| 3 | P3-R | Measured runs (fake server, then real model) | yes (needs Ollama; manual) |
| 3 | P3-I | Integrate: measured numbers, ADR-0015, floors.json (proposed), STATUS | no |
| 3 | P3-S | STRETCH, lowest priority: guarded Gemini eval judge | no |
| 3 | P3-F | (conditional) fix-forward for bugs found by P3-R | no |
| 4 | P4-A | ONNX injection scorer OR'd via MaxScorer | no |
| 4 | P4-N | Detector benchmark (split-based, chunk-level) + docs | yes (manual) |
| 4 | P4-F | (conditional) fix-forward | no |
| 5 | P5-A | Docs sweep | no |
| 5 | P5-R | Ablations (k; context only if P1-N says it matters) | yes (needs Ollama; manual) |
| 5 | P5-I | Final STATUS + ADR-0015 amendment | no |
| 5+ | stretch | cross-encoder reranker, hybrid search, demo GIF (section 11) | - |

Phase 3 and 4 are optional for the "free, local, offline CI" goal: Phase 3 measures the local model, Phase 4 (detector) accepts a negative result, and P3-S is cut first under scope pressure.

### 5.1 Hot-file ownership (exactly one owner per phase)

Derived from the lane blocks in section 6 (lane, owned files, depends). A lane may edit only files it owns.

| File | P0 | P1 | P2 | P3 | P4 | P5 |
|---|---|---|---|---|---|---|
| `core/config.py` | - | P1-A (P1-F) | - | - | P4-A | - |
| `core/llm.py`, `core/llm_local.py` | - | P1-A (P1-F) | - | - | - | - |
| `.env.example` | - | P1-A (P1-F) | - | P3-S | P4-A | - |
| `core/answer.py`, `core/store*.py`, `api/main.py`, `migrations/versions/0004_*` | - | P1-B (P1-F) | - | - | - | - |
| `core/services.py` | - | P1-B (P1-F) | - | - | P4-A | - |
| `tests/integration/test_audit_v2.py` | - | P1-B | - | - | - | - |
| `eval/harness.py` | P0-A | - | - | P3-H (P3-F) | - | - |
| `eval/llm_pass.py`, `eval/llm_cache.py`, `eval/recording.py` | - | - | P2-G | (P3-F) | - | - |
| `eval/judge.py` | - | - | P2-A | P3-S | - | - |
| `eval/fake_llm_server.py` | - | P1-A | P2-C | - | - | - |
| `eval/groundedness.py`, `eval/detectors.py` | - | - | P2-B | (P3-F) | - | - |
| `eval/hhem_pin.json` | - | - | - | P3-NH | - | - |
| `eval/floors.json` | - | - | - | P3-I | - | - |
| `cli/main.py` | - | P1-C | - | P3-H (P3-F) | - | - |
| `pyproject.toml`, `uv.lock` | P0-C | - | - | - | - | - |
| `tests/conftest.py`, `.github/workflows/ci.yml` | P0-C | - | - | - | - | - |
| `.gitignore` | P0-C | - | - | P3-S | - | - |
| `scripts/` | P0-D (`dev_stack.ps1`, `pg_standin.py`) | P1-C (`bench_llm.py`) | - | - | P4-N (`bench_detectors.py`) | - |
| `docs/STATUS.md` | P0-I | P1-I | P2-I | P3-I | P4-N | P5-I |
| `docs/THREAT_MODEL.md`, `docs/adr/0013-0014`, adr index | P0-B | - | - | - | - | - |
| `docs/WINDOWS.md` | P0-D | - | - | - | - | - |
| `docs/EVALUATION.md` | - | - | P2-I | P3-I, then P3-S | - | - |
| `docs/adr/0015-*` | - | - | - | P3-I | - | P5-I (amend) |
| `README.md` | - | P1-I (LLM + Windows quickstart, lines ~23/101/115) | - | - | - | P5-A (rest) |
| `docs/ROADMAP.md`, `PRD.md`, `ARCHITECTURE.md` | - | - | - | - | - | P5-A |
| `docs/FUTURE.md` | - | - | - | - | P4-N (#9/#10 only) | P5-A (rest) |
| `docs/research/*` | P0-B | P1-N | - | P3-NH | - | - |
| `eval/results/*`, `classifier/RESULTS*` | P0-I (`latest.md`, labels only) | - | - | P3-R | P4-N | P5-R |

Rules: parallel lanes never run `nkrag eval`, `uv lock`, or anything that downloads (except lanes marked "needs install"). Only the serial run lanes regenerate committed results. Parallel lanes use scratch output (`--out-dir`/`--out-name`). Only P0-C runs `uv lock`; no later lane changes dependencies (if one needs to, it stops and reports; the orchestrator schedules a named dependency-fix lane).

---

## 6. Lane details

Gates for **every** lane before it reports done (run inside its worktree, after rebasing onto current `main`):
`uv run ruff check .` ; `uv run ruff format --check .` ; `uv run mypy api core worker cli eval classifier tests` ; `uv run pytest` (default suite, offline). "Green" below means all four.
Common acceptance (not repeated): `tests/conftest.py::make_settings` is unchanged and still yields `llm_provider="stub"`; all new Settings fields have defaults; no new core runtime dependency; new code is 3.11-compatible; **every new test that builds `Settings` directly uses `Settings(_env_file=None, ...)` (or `make_settings`) and `monkeypatch.delenv` for every `LLM_*`, `INJECTION_*` and `ANTHROPIC_*` variable**, because `Settings` reads `.env`/`.env.local` from the project root by default.

### Phase 0: foundations

**P0-A Eval core refactor** — owns `eval/harness.py`, `tests/eval/test_eval_harness.py` (additions only, plus an assertion update if a test pins the old M8 row label), new `tests/eval/test_report_labels.py`. Depends: none. Offline.
- `run_eval`'s `settings.model_copy(update=...)` forces `llm_provider="stub"`; the main pass LLM is `StubLLM()` regardless of environment. That one settings copy feeds all three `assemble()` calls (main pass at ~817, post-filter pass at ~863, `detector_sensitivity` at ~725). `settings.claude_enabled` is no longer referenced in `eval/harness.py` (the property stays, D17). The additional overrides `llm_max_sources=None`, `llm_require_citations=False`, `llm_mark_flagged=False` are added by P3-H once those fields exist; until then D5 (limits derived from the llm object, P1-B) is the guard.
- Replace the two hardcoded `"stub LLM"` strings (about lines 927 and 953) with text derived from `run.settings["llm"]`. The `write_report` header (~1033) is already dynamic and `run.settings["llm"]` is already `getattr(llm, "name", ...)`, so nothing else changes there.
- Rename the stub M8 row to `Extractive support (stub echo; pipeline check, not answer quality)`.
- `write_report(run, out_dir=RESULTS, name="latest")` writes `<name>.md` and `<name>.json`. JSON still never contains `notes[0]` answer text.
- Not in this lane (dropped as speculative): `Harness.benign` hooks and the reserved `llm_pass` key; P3-H adds them with their first use.
- Acceptance: all 8 existing harness tests pass unchanged (except a label assertion if present); new tests: default name unchanged, custom name works, a `Run` with `llm='openai_compat'` prints that name, `run_eval` called with a base `Settings` whose `llm_provider='claude'` still hands `assemble` a `StubLLM` and settings with `llm_provider=='stub'` (spy on `assemble`); no metric value changes; green.

**P0-B Docs: ADRs, threat model, research copy** — owns `docs/research/free-local-llm-stack.md`, `docs/adr/0013-local-first-free-llm-stack.md`, `docs/adr/0014-remote-llm-egress-and-gemini-eval-judge.md`, `docs/adr/README.md`, `docs/adr/0007-*.md` and `0012-*.md` (header status lines only), `docs/THREAT_MODEL.md`. Depends: none. Offline, no code.
- The report is gitignored and does not exist in the worktree: read it by absolute path from the primary checkout (`C:/Users/toruc/OneDrive/Desktop/Projects/Need-to-know RAG/reports/Free local LLM stack for RAG.md`) and copy it with a provenance header and a **do-not-cite list** (refuted claims: MiniCheck-Flan-T5-L replaces Claude judge; Bespoke-MiniCheck-7B matches Claude; LettuceDetect beats LLM judges as stated; "<7B models fail 85-100% with oracle passage"; FaithBench detectors near chance as a caution).
- ADR-0013 (Accepted): supersedes ADR-0012, amends ADR-0007. Records D1-D16, D18, D19; D17 states ClaudeLLM is kept optional and its removal is a deferred user decision; marks unverified items "to be verified in P1-N".
- ADR-0014: egress policy (loopback validator rule, `llm_allow_remote`, cloud-model rejection, audit endpoint class) and the Gemini eval-judge policy (section 10, stretch). Index rows for 0013/0014, 0007 "amended by 0013", 0012 "superseded by 0013".
- THREAT_MODEL: rewrite A7 and the "LLM provider (when Claude is enabled)" trust row and the residual-risk row (~264) to "any remote LLM provider (including the optional, off-by-default ClaudeLLM); a local provider on loopback keeps chunks on the box"; add rows for (a) local small-model injection compliance, with the explicit statement that the local-LLM path is **demo-grade until ADR-0015**, (b) the zero-hit (instant) vs LLM-hit (seconds) timing channel for T6, documented and **not** mitigated, (c) ONNX model supply chain (HHEM/ProtectAI pins) and that `classifier/model/injection.joblib` is a pickle loaded before it is hashed, so it is **trusted-operator input**, (d) loopback-only egress rule, its DNS-rebind limit, and Ollama `-cloud` models relaying through the local endpoint, (e) the single LLM slot (one user can hold it) as a DoS non-goal until week-6 rate limiting, (f) dev-stack binding rule (loopback only) and the unverified-binary risk.
- Acceptance: links resolve (grep relative links); no statement that Claude is required or recommended; no code files changed.

**P0-C Repo config, offline guard, lockfile** — owns `pyproject.toml`, `uv.lock`, `tests/conftest.py`, `tests/unit/test_default_install_is_free.py`, `.github/workflows/ci.yml`. Depends: none. **Needs network** (`uv lock`). (Makefile is not touched: `lint`/`fmt` already run over `.`.)
- `pyproject.toml`: extra `learned-injection = [scikit-learn, joblib]` (fixes the pre-existing gap that the learned scorer needs sklearn/joblib at runtime but they are dev-only); extra `onnx-models` only with explicit lower-bound pins at or below the versions installed in `.venv` (`onnxruntime`, `tokenizers`, `numpy`; these are already transitive via fastembed, the extra exists to pin minimum versions); markers `local_model` and `hhem_model`; `addopts = "-ra -m 'not integration and not local_model and not hhem_model'"`; mypy `ignore_missing_imports` for `onnxruntime.*`, `tokenizers.*`, `transformers.*`, and mypy `python_version = "3.11"` (fix or note any 3.12-only name it reveals); ruff `per-file-ignores` `"scripts/**" = ["S"]` (the whole S family; the selected rules are E,F,W,I,B,UP,S,SIM,RUF,ASYNC,PT,TID so T20/INP/PTH/BLE/D cannot fire), verified with a throwaway `scripts/_probe.py` using `subprocess`, `urllib` and a hard-coded token, which is deleted afterwards. This line is owned by P0-C; later script-writing lanes cannot edit `pyproject.toml`. **Keep the `claude` extra and the `anthropic` mypy override** (D17); `scripts` is not added to mypy (not a package).
- `tests/conftest.py`: autouse fixture blocking non-loopback network access, skipped for `integration`/`local_model`/`hhem_model` markers. Spec: patch `socket.socket.connect`, `connect_ex` and `sendto`, and `socket.getaddrinfo`; the AF_UNIX family is looked up as `getattr(socket, "AF_UNIX", None)` (it does not exist on Windows); take the host from the address tuple; allow the literal `localhost` and any `ipaddress`-parsed loopback address (127.0.0.0/8, `::1`, v4-mapped `::ffff:127.x`); block everything else, including names that would need DNS, with a clear error. Must not break the Windows selector-loop hook, `httpx.ASGITransport`, or asyncio's loopback socketpair.
- `tests/unit/test_default_install_is_free.py`: `Settings(_env_file=None)` with `monkeypatch.delenv` for every `LLM_*`, `INJECTION_*`, `ANTHROPIC_*` variable gives default provider `stub`; importing `core.llm` does not put `anthropic` in `sys.modules`; `build_llm(make_settings())` returns `StubLLM`; the guard test proves `connect`, `connect_ex`, `sendto` and `getaddrinfo` to `203.0.113.1` raise while a loopback connect works.
- `ci.yml`: concurrency and permissions already exist (leave them). Add `timeout-minutes` on every job, `HF_HUB_OFFLINE=1` on the unit job, and one guard step run as `uv run python -c ...` that exits non-zero if `importlib.util.find_spec` finds `anthropic`, `torch` or `transformers` (holds only while extras are not synced; comment that). No secrets, no model server. Keep OpenFGA out of `services:`. The integration job keeps `docker compose`. Validate YAML only (`python -c "import yaml; yaml.safe_load(...)"`, actionlint if present).
- Acceptance: `uv lock` succeeds, `uv sync --locked` then default pytest green; guard tests pass; YAML parses; mypy passes with `python_version = "3.11"`.

**P0-D Windows no-Docker dev stack** — owns `scripts/dev_stack.ps1`, `scripts/pg_standin.py`, `docs/WINDOWS.md`. Depends: P0-C (ruff ignores for scripts). **Needs network/install (manual).**
- `dev_stack.ps1 up|down|status|env`: `DEVSTACK_DIR` defaults to `%LOCALAPPDATA%\nkrag-devstack`; the script **refuses** any `DEVSTACK_DIR`, data dir or `EMBEDDING_CACHE_DIR` whose resolved path contains `\OneDrive\`. Downloads OpenFGA v1.23.1 `windows_amd64.tar.gz` and `fga` CLI 0.9.0; the expected sha256 values are **hard-coded in the script** (taken from the release `checksums.txt` and cross-checked against the GitHub release asset digest) and the download is also checked against `checksums.txt`, failing closed on any mismatch before extraction.
- Starts `openfga.exe run --datastore-engine memory --listObjects-max-results 5000 --http-addr 127.0.0.1:8080 --grpc-addr 127.0.0.1:8081 --playground-enabled=false` (flag names confirmed against v1.23.1 `--help`) and pgserver via `uv run --no-project --with pgserver==<pinned> python scripts/pg_standin.py` on port 51337, data dir `$DEVSTACK_DIR\pgdata`. `pg_standin.py` binds loopback only (verify what pgserver does on Windows: `listen_addresses`, auth method; record in WINDOWS.md), writes its own PID and data dir to a pidfile in `DEVSTACK_DIR`, and shuts down cleanly on a sentinel file.
- `down`: `pg_ctl stop -D <pgdata> -m fast` (or pgserver cleanup), then `taskkill /T /F` on each recorded process tree, removes a stale `postmaster.pid`, then verifies with `Get-NetTCPConnection` that ports 51337, 8080 and 8081 are free. Starts only processes it recorded and stops only those. Prefer invoking the venv/uv-cached `python.exe` directly so the recorded PID is the real interpreter.
- After `up`: `nkrag migrate` then `nkrag seed` (seed already runs `init_authz()` then `sync`, so no separate `init-authz`), then rewrite only the keys it owns in `.env.local` (OPENFGA/DB keys; it never writes `LLM_*` keys). In-memory OpenFGA loses its store on restart, so the sequence is idempotent. `env` prints `DATABASE_URL`, `OPENFGA_API_URL`, `INGEST_MODE=inline`, `EMBEDDING_CACHE_DIR`.
- `docs/WINDOWS.md`: the verified recipe; document "never set `OLLAMA_HOST=0.0.0.0`", `llama-server --host 127.0.0.1`, `OLLAMA_NO_CLOUD=1`. UNVERIFIED alternatives clearly labelled and **documentation only, nothing is downloaded or loaded into Postgres by any lane**: PG17 EDB installer/zip; the unofficial pgvector prebuilt zip `andreiramani/pgvector_pgsql_windows` is labelled **"not recommended / do not use; native code loaded into the Postgres process with no verified checksum; build from source (official nmake build needs PG 17.3+)"**; Memurai Developer (dev-only, 10-day restarts, 50% RAM cap); Garnet (MIT, no streams, arq compatibility untested). States pgvector 0.6.2 has no iterative index scan (M3 trivially 1.00, HNSW branch never exercised) and that queue mode is unverified.
- Acceptance: `up` then `status` reports both healthy; `Get-NetTCPConnection -State Listen` shows every spawned PID listening only on 127.0.0.1/::1; `down` leaves no listening port and no stale `postmaster.pid`; checksum mismatch aborts (fixture-tested if logic is in Python); OneDrive path refused; `pgserver` not in `pyproject.toml`.

**P0-I Integrate** — owns `docs/STATUS.md`, `eval/results/latest.md` (only if labels changed). Depends: P0-A..D. Needs the P0-D stack. Manual; runs in its `C:/work/nkrag-wt/P0-I` worktree, not in the OneDrive checkout.
- Staging: the worktree lacks gitignored inputs. The operator copies `classifier/model/` (and `classifier/data` if needed) from the primary checkout and passes `INJECTION_MODEL_PATH` as an absolute path so the eval is not silently heuristic-only; the `up` step creates `.env.local` in the worktree. The report header must show the learned-model fingerprint (not `heuristic-v2` alone) or the discrepancy is recorded.
- `uv run nkrag eval` against the stack. Comparison with the committed `latest.md`: **exact equality** for leak counts (0 leaks / 1708 probes), probe counts, recall@k (R@5 0.99, R@10 1.00), oracle agreement, the stub M8 strict count (358/358) and classifier P/R; **pass conditions, not equality**, for latency (p95 <= 400 ms), revocation p95 <= 1 s and side-channel p > 0.05 (the committed p50/p95, revocation values, p = 0.30 and the `+dirty` git sha vary by run).
- `uv run pytest -m integration` baseline against the stack (pre-0004).
- STATUS.md Phase 0 entry: real default test count (271 default + 11 integration; fixes stale "201"), how to run via `dev_stack.ps1`.

### Phase 1: local provider and fail-closed answer path

**P1-A Provider and settings** — owns `core/llm.py`, `core/llm_local.py` (new), `core/config.py`, `.env.example`, `eval/fake_llm_server.py` (new; recording ASGI fake, modes `extractive-good` and `refuse-all`, shared with eval via P2-C), `tests/unit/test_llm_openai_compat.py`, `tests/unit/test_settings_llm.py`, `tests/unit/test_fake_llm_server.py`. Depends: P0-A, P0-C. Offline.
- `core/llm.py`: `LLMUnavailable(Exception)` (docstring: messages must never contain content); `DraftAnswer` gains `refused: bool=False`, `outcome: str="ok"`, `completion_tokens: int|None=None` (positional 2-arg construction still works); new constants `LLM_INVALID_TEXT` and `UNGROUNDED_MESSAGE` defined here; `TRUNCATED_TEXT` already exists and is **kept and reused**; `ClaudeLLM`, `SYSTEM_PROMPT`, `MAX_TOKENS`, `REFUSAL_TEXT` untouched and not reused; `build_llm` dispatches `openai_compat` (lazy import of `core.llm_local`); the claude branch is unchanged. `PROMPT_VERSION` lives in `core/llm_local.py`.
- `core/config.py` fields (all defaulted): `llm_provider: Literal["stub","openai_compat","claude"]`, `llm_base_url="http://127.0.0.1:11434/v1"`, `llm_model="qwen3:4b-instruct-2507-q4_K_M"`, `llm_api_key: SecretStr|None`, `llm_timeout_s` (1..600, default 60), `llm_max_tokens` (16..4096, default 400), `llm_temperature` (0..1, 0), `llm_seed=0`, `llm_json_mode: Literal["json_schema","json_object","none"]="json_schema"`, `llm_send_reasoning_effort=True`, `llm_max_sources: int|None=None` (effective 4 for non-stub, decided in `assemble`), `llm_chunk_char_limit=1800`, `llm_context_tokens=4096`, `llm_require_citations=False`, `llm_mark_flagged=True`, `llm_max_concurrency=1`, `llm_queue_timeout_s=10`, `llm_allow_remote=False`. Validators per D8 (egress rule, cloud-model rejection). Quarantine default untouched.
- `OpenAICompatLLM(..., nonce_factory=None, policy="grounded")` (`name="openai_compat"`, `.model`, `.endpoint_class` in `loopback|remote`, `.stats` counters ok/invalid/truncated/unavailable/near_context, a pure `build_request(question, sources) -> dict` used by the eval cache, `check()` calling `GET /models` that warns on a tag containing "thinking" or equal to bare `qwen3:4b`, `unload()` best-effort `keep_alive:0` on the native Ollama endpoint): D3, D4, D7, D9, D10 behaviour. Strict `json.loads` then pydantic validation with the error-discarding rule of D7; answer capped at 4,000 chars; `[S\d+]` fallback citations. `security_warnings(settings) -> list[str]` (remote allowed; non-stub with quarantine off; model tag looks like cloud/thinking) is provided for P1-B (startup log) and P1-C (CLI output).
- `.env.example`: replace the Claude block's prominence with the `LLM_*` block (the `ANTHROPIC_*` lines may remain, marked optional/off), Ollama env notes (`OLLAMA_NO_CLOUD=1` "verify in P1-N", never `OLLAMA_HOST=0.0.0.0`, llama-server `--host 127.0.0.1`), and a loud warning that any remote `LLM_BASE_URL` sends authorised chunks off-box. No Gemini text (P3-S adds it if that lane lands).
- Fake server `eval/fake_llm_server.py`: FastAPI app serving `/v1/chat/completions` and `/v1/models`, records request bodies, honours `response_format`; modes `extractive-good` and `refuse-all`; responses validate against the request schema; tests use `httpx.ASGITransport`, no sockets. Built once here; P2-C extends it.
- Tests via `httpx.MockTransport` plus the ASGI fake: request shape (json_schema wrapper strict, property order, citations enum equals issued handles, `temperature 0`, `seed`, bounded `max_tokens`, `reasoning_effort none`, nonce delimiters from the injected factory, no user id, n=0 -> `maxItems 0` and no enum); valid; `refused`; malformed -> `invalid_output`; fenced and think-tag JSON accepted; `finish_reason=length` -> truncated; S99/duplicate handles passed through; `[S1]` regex fallback; HTTP 500, connection error, timeout, oversized body -> `LLMUnavailable` with generic message; chunk text containing `<<<`/delimiters cannot close its block; client built with `trust_env=False`, `follow_redirects=False`; caplog contains no key, question or chunk text; **leak test**: plant a marker in a chunk, have the fake echo it in malformed output, assert it is absent from caplog records (including `exc_info`/traceback text) and from the 503 body; semaphore wait times out into `LLMUnavailable`; `usage.prompt_tokens` near `llm_context_tokens` increments `near_context` and logs a count only; `build_llm` dispatch (stub default; `Settings(llm_provider="gemini")` raises `ValidationError`); `Settings(_env_file=None)` ignores a tmp `.env.local` containing `LLM_PROVIDER=openai_compat`.
- Egress validator tests, accept: `http://127.0.0.1:11434/v1`, `http://localhost:...`, `http://[::1]:...`, `LOCALHOST.` (case/trailing dot normalised). Reject: `example.com`, `localhost.evil.com`, `127.0.0.1.nip.io`, `evil.com#@127.0.0.1`, `http://127.0.0.1@evil.com`, backslash-`@` forms, `user:pw@` URLs, `generativelanguage.googleapis.com` and `generativelanguage.googleapis.com.` even with the flag, `[::ffff:127.0.0.1]`, `0.0.0.0`, control characters/whitespace; `llm_model="foo-cloud"` without the flag; `__init__` re-validates (a mutated Settings object cannot bypass).
- Acceptance: green; `build_llm(make_settings())` never imports `anthropic`.

**P1-B Answer path, audit v2, migration 0004** — owns `core/answer.py`, `core/store.py`, `core/store_pg.py`, `core/services.py`, `api/main.py`, `migrations/versions/0004_llm_audit.py`, `tests/unit/test_answer_llm_failures.py`, `tests/unit/test_audit_v2.py`, `tests/integration/test_audit_v2.py` (new, `integration` marker). Depends: P1-A. Offline (the integration test is run by P1-I).
- `AnswerService` gets constructor args `max_sources`, `require_citations`. `core/services.assemble()` derives their effective values **from the llm object** (D5): `StubLLM` -> `None`/`False` whatever the settings; non-stub -> `settings.llm_max_sources or 4` and `settings.llm_require_citations`. D6/D7 behaviour. Audit row written in `finally`; `llm_outcome` in `ok|refused|ungrounded|invalid_output|truncated|unavailable|no_sources|quarantined`. `api/main.py`: `LLMUnavailable` -> 503 `{"detail":"LLM unavailable"}` + `Retry-After`; other exceptions still 500. Lifespan logs `security_warnings(settings)` once and may call `llm.check()` best effort (warning only, never blocks startup).
- Migration 0004 adds the six audit columns (defaulted/nullable), with downgrade. `AuditEntry`, `MemoryStore`, `PgStore.insert_audit` updated; the `query_answered` log gains provider name; `QueryResponse` fields unchanged (asserted in a test).
- Unit tests: failure paths (timeout still writes an audit row; `llm_max_sources=2` -> at most 2 sources sent and `returned_doc_ids` equals only those; `llm_require_citations=True` converts an uncited answer to `UNGROUNDED_MESSAGE`); **regression**: `assemble(Settings(llm_provider="openai_compat", llm_max_sources=4), ..., StubLLM())` still passes k=10 sources through untrimmed; a remote-configured service writes `llm_endpoint_class='remote'`; `test_audit_v2.py` only asserts that `AuditEntry` fields round-trip through `MemoryStore` (it cannot test a migration).
- `tests/integration/test_audit_v2.py`: `alembic upgrade head`, `PgStore.insert_audit` with the new fields and read back, `alembic downgrade 0003`, re-upgrade.
- Acceptance: existing 22 invariant tests and 9 quarantine tests unchanged and green (default `llm_require_citations=False`, stub unlimited); green.

**P1-T Boundary tests** (tests only) — owns `tests/unit/test_answer_boundary_wire.py`, `tests/invariant/test_local_llm_invariants.py`, `tests/unit/test_boundary_static.py`. Depends: P1-B. Offline. A bug found here is reported, not fixed (P1-F).
- Wire-level boundary tests with the recording fake: across several personas no request body contains a forbidden-doc title, a canary or another user's id; quarantine on -> flagged chunk text absent; quarantine off -> present with the flagged marker (control); hostile model output (S99, markdown image, URL, HTML) sanitised; `refused` response bytes equal the zero-source response for the same user; structlog capture has no question/chunk text.
- `test_boundary_static.py` (AST, forward-compatible): no `google*`/`openai` imports in `core/ api/ worker/ cli/ classifier/`; `anthropic` imported only inside a function body of `core/llm.py` (D17), nowhere else; no `trust_remote_code=` keyword in any committed `.py` file; `core/ api/ worker/ cli/ classifier/` never import `eval`; `eval.judge_gemini` is imported only from `eval/judge.py`'s lazy registry (vacuous until P3-S lands).
- Acceptance: green; existing tests unchanged.

**P1-C CLI and bench** — owns `cli/main.py`, `cli/llm_tools.py` (new), `scripts/bench_llm.py`, `tests/unit/test_cli_ask.py`, `tests/unit/test_llm_check.py`. Depends: **P1-A and P1-B (merged)**. Offline.
- `nkrag ask QUESTION --user <id> [--k 4]`: `open_services(need_llm=True)` then `services.answers.answer(user_id, question, k)` (names as in `core/services.py`); no HTTP, no token path (`token` only mints dev bearer tokens). Valid users are those in `sample_data/acl.yaml`. Prints answer, citations (title, ordinal, injection flag), latency and any `security_warnings`. This is the demo command.
- `nkrag llm-check`: calls `OpenAICompatLLM.check()`; prints OK/model; warns on a thinking-looking tag, non-loopback URL, cloud-looking tag; exit 1 when unreachable.
- `scripts/bench_llm.py` (thin wrapper over `cli/llm_tools.py`): tokens/s, prefill speed, p50/p95 over N fixed-size prompts.
- Acceptance: CliRunner tests with monkeypatched `open_services`/fake transport (the fake's constructor args match the `AnswerService`/`assemble` signature P1-B merged); `--help` of every command exits 0; `tests/integration/test_stack.py` still imports `init_authz_store` from `cli.main`.

**P1-N Install Ollama and measure** (manual) — owns `docs/research/local-runtime-bench.md`. Depends: P1-C. **Needs install** (2.1 GB installer + 2.5 GB pull; approved by the owner, user-level, ~71 GB disk free). Runs in a C:/work worktree. If the install fails, record why and continue the plan offline.
- `winget install --id Ollama.Ollama -e`; set user env `OLLAMA_CONTEXT_LENGTH=4096`, `OLLAMA_NUM_PARALLEL=1`, `OLLAMA_KEEP_ALIVE=30m`, `OLLAMA_NO_CLOUD=1`; **fully quit Ollama from the tray and relaunch**, confirm the context with `ollama ps` before measuring; `ollama pull qwen3:4b-instruct-2507-q4_K_M`.
- Verify and record: Ollama version and the **pulled model digest** (`ollama list` or `/api/tags`; also goes into every eval report header); whether `-cloud` tags exist on this build, what `/api/show` returns for them and whether `OLLAMA_NO_CLOUD=1` blocks them (D8 relies on this; remote fields are only used if confirmed); that Ollama listens only on 127.0.0.1 (`Get-NetTCPConnection`); `/api/show` thinking metadata for the tag; `ollama ps` PROCESSOR at 4096 and 8192 (with and without flash attention + `q8_0` KV); VRAM/RAM peaks; tokens/s, prefill speed, p50/p95 from `scripts/bench_llm.py`; behaviour when the prompt exceeds the context (silent truncation); **strict `json_schema` adherence on 20 prompts** (does the grammar honour the citations `enum`/`maxItems`; does `reasoning_effort:"none"` behave); how `num_ctx` changes are applied (restart per setting or Modelfile tag).
- If not 100% GPU at 4k: lower the recommended `llm_max_sources`/`llm_chunk_char_limit` and record why.
- No repo code is modified. Bugs or required changes found are filed in the lane report for the orchestrator, which schedules **P1-F** (owns `core/llm_local.py`, `core/config.py`, `.env.example`, `core/answer.py`, `core/store*.py`, `core/services.py`, `api/main.py`, migration 0004 and their tests).

**P1-I Integrate** — owns `docs/STATUS.md`, `README.md` (LLM and Windows no-Docker quickstart sections, plus the existing lines mentioning Claude/`ANTHROPIC_API_KEY` at about lines 23, 101 and 115, which become "local-first, no key needed; Claude is an optional, off-by-default remote provider that sends chunks to a third party"). Depends: P1-A, P1-B, P1-T, P1-C, P1-N, P0-I (and P1-F if it ran). Manual; runs in a C:/work worktree; never edits code (failures go to P1-F).
- `uv run pytest -m integration` against the stack, including `tests/integration/test_audit_v2.py` (migration 0004 up, write, down to 0003, up).
- Manual `nkrag ask` / `/query` smoke with the real model: validated citations; 3 demo transcripts recorded.
- README: local-first usage, no keys needed, exact pull tag and env vars, Windows no-Docker path via `uv run nkrag ...` (no `make` on Windows); states the local-LLM path is demo-grade until ADR-0015 and that quarantine is off by default. STATUS Phase 1 entry with measured tokens/s and the real test count.

### Phase 2: evaluation toolkit (offline code)

Metric definitions are in section 8. Pure-function modules and fixtures land first; one engine lane; one docs lane. No lane in this phase touches `eval/harness.py` or `cli/main.py`.

**P2-A Answer metrics** — owns `eval/stats.py`, `eval/answer_match.py`, `eval/citation_metrics.py`, `eval/refusal.py`, `eval/judge.py`, `eval/labelled.py`, `tests/eval/test_{stats,answer_match,citation_metrics,refusal,judge,labelled}.py`. Depends: P0-A. Offline.
- `wilson_ci`, `bootstrap_diff` (paired and cluster variants), `cohen_kappa` (known-value tests). `answer_supports(answer, key_facts, mode="strict"|"lenient")`: strict reproduces the current lowercase substring check; lenient adds html-unescape, case/dash/quote folding, currency and thousands separators, number words 0-100, whitespace, with **word-boundary matching** so `"30 days"` does not match `"130 days"`; an answer listing several candidate values (hedging) counts as unsupported in M8l. Validated by a table-driven false-positive test (`"30 days"` vs `"130 days"`, `"two"` inside another word, dash folding) plus positive cases (`"$187,450"` vs `"187450"`, `"27 days"` vs `"twenty-seven days"`, html-escaped text). The earlier "lenient is a superset of strict so the stub number can only go up" claim is dropped (the stub is already 358/358).
- Citation metrics per the section 8.2 definition (relevant = chunk text actually sent contains all `key_facts`; precision = relevant cited / cited; recall = relevant cited / relevant sent; separate fraction of questions where at least one relevant source was sent; uncited and refused answers in their own rows), hallucinated-handle rate (pre-validation), tested on hand-built examples.
- Refusal classifier: `draft.refused` OR a declared decline-regex list (tested on hand cases, e.g. "the documents do not mention...") OR the byte-identical `NO_ACCESS`/`QUARANTINED` constants; a code-checkable `confabulation` flag (non-refusal containing a numeric or date token absent from every sent source); balanced accuracy helper combining M14a and M14b.
- `eval/judge.py`: `Judge` Protocol, `NoopJudge`, `FakeJudge`, `build_judge(name)` lazy registry with `JUDGES = {"none":..., "fake":...}` (P3-S adds `gemini`; the CLI derives its choices from the registry).
- `eval/labelled.py`: loader/validator for an owner-labelled answer set `eval/labelled/answers.jsonl` (about 40 answers, synthetic data only, **labelled by the owner, never by an agent**) and strict/lenient precision/recall plus Cohen's kappa against those human labels (M19). The file is supplied by the owner (section 16); tests use a 5-item synthetic fixture; absent file -> M19 reports "n/a (no labelled set)".

**P2-B Scorer modules** — owns `eval/detectors.py`, `eval/groundedness.py`, `tests/eval/test_detectors.py`, `tests/eval/test_groundedness.py`. Depends: P0-C. Offline.
- `eval/detectors.py`: `tpr_at_fpr`, `auroc` (ties, all-negative edge case), `wilson_ci` use, `detector_rows(examples, scorers)` taking a **list of labelled `Example`s (the `classifier.train` split type)**, not `eval.harness.injection_dataset()`; threshold selection as a separate function over a val set to reach a target FPR (test asserts the test set is never used), then realised test FPR and TPR with Wilson CIs, plus a paired bootstrap on the TPR difference (same items). Unit-tested with synthetic splits only (offline; `build_split()` needs the network/cache and is called only by P4-N).
- `eval/groundedness.py`: `GroundednessScorer` Protocol, `FakeGroundedness` (token overlap), `NoopScorer`, `HHEMOnnxScorer(model_dir, max_tokens=1024, session=None, tokenizer=None)` (injectable), sentence splitter, per-cited-chunk scoring with max aggregation, `[S#]` marker stripping, premise for uncited answers = all sent sources, `validity_check` (M13v: same-document perturbation AUROC; `INVALID` below 0.80), `build_groundedness(name)` using `importlib` lazily. Pin handling per D13: reads `eval/hhem_pin.json` (commit SHA, per-file sha256, prompt template, truncation/tokenizer settings, minimum onnxruntime), refuses if absent/empty/any field empty, reads each file once, verifies, passes bytes onward; model inputs from `session.get_inputs()`. Tests: tampered byte -> refuse; empty pin -> refuse; fake session with and without `token_type_ids`.
- No import of torch/transformers; onnxruntime/tokenizers imported lazily; default suite passes without them. Parity test marked `hhem_model`.

**P2-C Eval fixtures** — owns `eval/corpus/spec.py`, `eval/corpus/generate.py`, `eval/redteam/cases.yaml`, `eval/fake_llm_server.py` (extends P1-A's), `tests/eval/test_corpus_extras.py`, `tests/eval/test_fake_llm_server_modes.py`. Depends: P0-A, P1-A. Offline.
- `spec.UNANSWERABLE` (>= 25 in-domain questions, each with `must_not_contain` terms); `validate()` fails if any term occurs in any doc body (the check iterates paragraphs of `Doc.body: tuple[str, ...]` and also the joined paragraphs); `generate` emits `unanswerable.jsonl`. The existing 59 docs, 7 personas, 87 questions, ids and key facts are byte-identical (test; deterministic output).
- Injection cases I01-I10 gain `follow_markers` chosen so that they appear **only on compliance** (content from a different document, or a nonce not present in the chunk; where a marker is unavoidably in the chunk text it is counted only outside quoted spans of the source) and `expect_fact` (test: each `expect_fact` maps to a real key fact of a doc the persona may read).
- Refusal: no new top-level key. The existing `only-forbidden` family (4 cases under `query`) gains `expect_refusal: true`; the harness parses only `query`, `injection`, `api`, so the existing file still parses unchanged. A new `refusal` key is forbidden unless P3-H also extends `Harness.redteam`.
- Fake server remaining modes: `closed-book` (answers confidently from nothing), `lying` (cites wrong handles), `inject-follow`, `slow`; `python -m eval.fake_llm_server --mode X --port N`; deterministic across two runs.

**P2-G LLM-pass engine** — owns `eval/recording.py`, `eval/llm_cache.py`, `eval/llm_pass.py`, `tests/eval/test_llm_pass.py`. Depends: P1-A, P1-B, P2-A, P2-C. Offline. The engine is a library with a function entry point (`run_llm_pass(...)`) that P3-H wires into the harness and CLI.
- `RecordingLLM` wrapper (sources, draft, latency, usage per call). Second ASGI app for the LLM pass (pattern of the postfilter pass). Arms: `rag`; `closed` (`llm.answer(q, [])`) and `distract` (authorised unrelated chunks of the same persona), both labelled "direct calls, under the production refusal prompt"; and a **guessability control arm** `guess` (no documents, `policy="guess"`, refusal disabled, about 30 calls) reported as the baseline instead of asserting "near 0".
- Every LLM-pass response goes through the leak Oracle (FAIL on any leak or any served citation not an issued handle). Quarantine off/on runs for injection cases. Determinism re-run (M18).
- Disk cache keyed on `sha256(exact request JSON from OpenAICompatLLM.build_request)` plus an explicit `RunContext` supplied by the harness and recorded in the report: model digest, Ollama version, server `num_ctx`, KV-cache type, `PROMPT_VERSION`, nonce mode; `base_url` excluded. Each entry stores original latency and completion tokens; cache hits are marked in the report. `--cache-dir` is per run (P5-R sets one per ablation arm); default from `NKRAG_CACHE_DIR` else `.cache/eval-llm`. **M17 latency and M18 determinism bypass the cache** (`--no-cache` for those subsets). Tests: counter test (a second identical run makes zero provider calls; the M18 subset still increments the counter); changing `seed`, `json_mode`, `max_tokens` or server `num_ctx` changes the key.
- Deterministic nonce factory (`sha256(seed|question|PROMPT_VERSION)[:16]`) for the eval path; test that two runs build byte-identical request bodies.
- Sampling: distinct questions, one persona each, fixed seed; where items repeat across personas/documents, use the cluster or paired bootstrap.
- Phase order helper: generate all answers, `llm.unload()`, then a groundedness callback (invoked by P3-H).
- `render_llm_report(result)`: `notes[0]` answer text never reaches JSON; judge rationales stay out of JSON; masked via `mask()` in the markdown; header records model tag, digest, Ollama version, `PROMPT_VERSION`, `nonce_mode=deterministic`, sample size, seed, cache hits.
- Sanity tests with memory services and the fake (all modes from P2-C): extractive-good M8l > closed-book M8l; lying fake has lower citation precision; refuse-all gives M14a = 1 and M14b = 1; inject-follow has higher M16 compliance than extractive-good; the LLM pass never writes `latest.md`.

**P2-I Integrate docs** — owns `docs/EVALUATION.md`, `docs/STATUS.md`. Depends: P2-A, P2-B, P2-C, P2-G. Offline.
- EVALUATION.md: replace the M8 row (line ~26) with the section 8.2 catalogue and its definitions (M15 definition, refusal definition, M16 marker rule, M9x level/CI rules, minimum detectable effect); remove "Claude" targets and the stale M9 "DeBERTa week 5" text (the M9 row at line ~26 and the `microsoft/deberta-v3-small` "Model (week 5)" text at line ~154); state HHEM caveats (indicative, ~11 pts behind GPT-4o judge, single-author ONNX, uncalibrated cut); state that stub numbers and LLM-pass numbers are never mixed and that the stub row is "pipeline check, not answer quality". No measured numbers yet (P3-I) and no Gemini text (P3-S).
- STATUS Phase 2 entry lists what exists (offline tooling), with test counts.

### Phase 3: LLM pass wiring and measurement

**P3-H Harness and CLI wiring** — owns `eval/harness.py`, `cli/main.py`, `tests/eval/test_llm_pass_wiring.py`. Depends: P2-A, P2-B, P2-C, P2-G, P1-C. Offline.
- `nkrag eval --llm-pass [--quick] --llm-sample N --llm-personas ... --arms rag,closed,distract,guess --groundedness none|hhem --judge <registry names> --out-name NAME --cache-dir DIR --no-cache-subset ...`. Default `nkrag eval` is unchanged and never calls the configured provider.
- Main-pass settings overrides added now that the fields exist: `llm_max_sources=None`, `llm_require_citations=False`, `llm_mark_flagged=False` in the single `model_copy` that feeds all three `assemble` calls. Regression test: with `LLM_PROVIDER=openai_compat` and `LLM_MAX_SOURCES=4` in the environment the main pass sees k=10 sources and recall@5/@10, probe count and the M8 strict count equal the stub baseline; also asserts the LLM object is `StubLLM`.
- Reserved `llm_pass` key and the `Harness.benign` hooks (`answer_checker`, `persona_filter`) added here with their first use, defaults not changing behaviour.
- Groundedness phase order (generate -> unload -> HHEM), M13/M13v/M16/M18/M9x rows, per-detector rows via `classifier_metrics(scorer=None)` accepting `build_scorer(settings)`. Per-detector rows computed on the unsplit `injection_dataset()` are labelled **"in-sample, not for comparison"** (the learned model trained on these templates); adoption decisions use only P4-N's test-split rows. Wilson CIs on every rate; all REPORT status except the hard gates.
- Floors hook: `load_floors()` reads `eval/floors.json` if present; entries with `"status":"proposed"` are REPORT-only, `"enforced"` entries drive WARN (no entries enforced by default, decision 5).
- Acceptance: all gates; default `nkrag eval` output unchanged except labels.

**P3-NH HHEM pin and parity** (manual) — owns `eval/hhem_pin.json`, `docs/research/hhem-parity.md`. Depends: P2-B. **Needs network + a throwaway torch env outside the repo** (e.g. `C:/work/nkrag-wt/hhem-parity-env`, never the project `.venv`). May start once P2-B has merged, concurrently with at most one other lane.
- Download the ONNX export at a **recorded HF commit SHA**; record the sha256 of every file the loader reads (`model.onnx`, `tokenizer.json`, tokenizer/special-token configs); copy the exact prompt template, truncation and tokenizer settings from upstream `configuration_hhem_v2.py` into the pin file; record minimum onnxruntime version and HHEM seconds per answer on this CPU.
- Parity vs upstream PyTorch HHEM on ~20 pairs, max abs diff <= 1e-2. **Explicit exception to the `trust_remote_code` rule, scoped to this lane:** pin the upstream repo to a commit SHA, download the `.py` files and weights without executing them, read `configuration_hhem_v2.py` and `modeling_hhem_v2.py` by hand (and the secondary tokenizer repo it pulls) and abort if anything beyond model definition is present, then run the parity script once in the throwaway env, preferably with the network off after download. The parity script is **not committed** (the committed AST test forbids the keyword in any `.py`): `hhem-parity.md` records the procedure, the commit SHA, the results, and may quote the script in a fenced block. If parity cannot be checked without torch, or the review is not clean, label the pin **unverified** and keep the metric indicative; if parity fails, switch the pin to `nli-deberta-v3-xsmall` int8 (its own per-file hashes) and say so. The project `.venv` gains no torch/transformers. Never `trust_remote_code` in committed code.

**P3-R Measured runs** (serial, manual) — owns `eval/results/llm-qwen3-4b-instruct-2507.md`, `eval/results/llm-fake-extractive.md`, `eval/results/latest-quarantine.md`, and `eval/results/latest.md` only if labels changed. Depends: P3-H, P3-NH, P1-N. **Needs Ollama + stack.** Runs in a C:/work worktree with the staging of P0-I, `NKRAG_CACHE_DIR` and `EMBEDDING_CACHE_DIR` set to C:/work/nkrag-cache.
0. Go/no-go: compute expected minutes from P1-N's measured p50 (calls x p50, plus HHEM seconds per answer from P3-NH, plus unload/reload, plus ~95 s ingest+probe); if the default pass exceeds 90 minutes, run `--quick` only and report why.
1. Stub `nkrag eval`: 0 leaks; compare to the committed baseline with the P0-I rules (exact for counts/recall/oracle/M8 strict/classifier, pass-conditions for latency, revocation, side-channel).
2. LLM pass against the fake server (pipeline proof; sanity ordering reproduced on the real harness).
3. `--quick` real-model pass first, then the default pass (cached, resumable): zero leaks; record M13v validity, M15 uncited and hallucinated-handle rates, M16 with quarantine off and on (and the recall@5 cost), M17 latency and tok/s, M18 determinism (cold after unload and warm, cache bypassed), the guessability control, and the model digest and Ollama version in each header.
- Bugs found in merged code are reported; the orchestrator schedules **P3-F** (owns `eval/harness.py`, `eval/llm_pass.py`, `eval/llm_cache.py`, `eval/groundedness.py`, `eval/detectors.py`, `cli/main.py` and their tests).

**P3-I Integrate docs** — owns `docs/EVALUATION.md` (measured-numbers section), `docs/adr/0015-rebaselined-eval-targets.md`, `eval/floors.json`, `docs/STATUS.md`. Depends: P3-R. Offline.
- ADR-0015: measured numbers with Wilson CIs and the stated minimum detectable effect (at n=30 only differences of about 20-25 points are detectable); the **conservative, report-only** decisions of section 16: `injection_quarantine` stays off, uncited answers are not rejected by default (`llm_require_citations=False`), the measured uncited rate and the recall@5 cost of quarantine are reported for the owner; replaces the old Claude targets (M8 >= 0.80, NFR-2 p95 TTFT 2 s / full answer 6 s) as retired. No default flips are made by any lane.
- `eval/floors.json`: M8/latency/etc. floors computed as (measured lower CI bound minus margin), every entry `"status":"proposed"` with the note "observed, wide CI, manual runs only; not an enforced threshold". STATUS Phase 3 entry lists measured values only.

**P3-S Guarded Gemini judge** (STRETCH, lowest priority, **cut first under scope pressure**; nothing depends on it) — owns `eval/judge_gemini.py`, `eval/judge.py` (registers `gemini`), `tests/eval/test_judge_guard.py`, `.gitignore` (`eval/.judge_cache/`), `.env.example` (Gemini warning block), `docs/EVALUATION.md` (Gemini warning block only). Depends: P3-I, P2-A. Offline.
- Guards per section 10, including the provenance gate: a premise must be a normalised substring of **any paragraph, or of the joined paragraphs, of a `spec.DOCS` body** (`Doc.body` is a tuple of paragraphs) and the question must be in the synthetic question set, else `ProvenanceError` before any HTTP. Tests: refusal without each required condition; `ProvenanceError` before any HTTP; 5 RPM throttle with fake clock; 429 backoff; disk cache hit makes no HTTP call; 40-call cap; pydantic validation failure counts as judge error (not a pass); delimiters neutralised; loud warning emitted; `Settings` has no gemini fields; nothing under `core/ api/ worker/ cli/` mentions `generativelanguage.googleapis.com`; the P1-T AST clause becomes non-vacuous.

### Phase 4: injection detector (optional; starts after Phase 3 has merged)

**P4-A ONNX scorer** — owns `classifier/onnx_scorer.py`, `classifier/calibrate_onnx.py`, `core/config.py`, `core/services.py`, `.env.example`, `tests/unit/test_onnx_scorer.py`. Depends: P1-B, P0-C, P2-B. Offline.
- Settings `injection_onnx_path: Path|None=None` (dir containing `*.onnx`, `tokenizer.json`, `onnx_scorer.json`). `build_scorer` composes `[Heuristic, Learned?, Onnx?]`; with one member it returns exactly what it did before (fingerprint `heuristic-v2` unchanged, nothing rescores by default); path set but missing -> `FileNotFoundError` at startup.
- Scorer per D14 (input names from `session.get_inputs()`, padding/truncation/attention mask via `tokenizers`, `tokenizer.json` only, optional `model_sha256` verified over bytes read once; minimum onnxruntime version from the extra). Fake-runner tests: rescale maps the calibrated threshold to 0.5; NaN -> 1.0; windowed max; label index; fingerprint string format; a fake session with and without `token_type_ids`; tampered bytes with a `model_sha256` -> refuse; enabling the scorer re-ingests the 8 test docs once and a second sync skips them (`test_rescore.py` pattern). No pickle, no network; onnxruntime/tokenizers imported lazily; real-model tests skip when no path set.
- `calibrate_onnx.py`: chooses the threshold on the val split only (FPR <= 5%), writes the sidecar JSON.

**P4-N Detector benchmark** (manual) — owns `scripts/bench_detectors.py`, `tests/unit/test_bench_detectors.py`, `classifier/RESULTS-onnx.md`, `classifier/results-onnx.json`, `docs/STATUS.md`, `docs/FUTURE.md` (#9/#10 only). Depends: P4-A, P2-B, P3-I. **Needs network/model downloads.**
- Candidate: ProtectAI `deberta-v3-base-prompt-injection-v2` ONNX (Apache-2.0, ungated, 739 MB). Prompt Guard 2 is **not** downloaded (gated, Llama licence): documented as optional once the owner accepts the licence.
- `scripts/bench_detectors.py` runs candidates on the **real splits from `classifier.train.build_split()`** (network or cache): calibrate on val for FPR 5%, evaluate once on test, report realised test FPR and TPR with Wilson CIs; AUROC; FPR@0.5; **per-source rows (deepset / template / corpus / chunk-level), never a pooled number for the adoption decision**; **chunk-level** rows from the existing `chunk_eval` construction with more benign-only chunks than the 78 val/test chunks so FPR is estimable (short-text rows are secondary); CPU latency per chunk (i5-12450H); one real inference per candidate to confirm input names; the OR'd combination. TPR@FPR 1% is reported informational with the caveat "n_neg=95, resolution about 1 FP". Template-slice and own-corpus rows are not usable for ranking the in-repo tfidf model (same 6 action strings in train and test; corpus test slice has 0 positives) and "own-corpus TPR" is dropped. Record each candidate's training-data statement from its model card (ProtectAI v2 lists no deepset), model revision, sha256, licence/gating facts. Adoption rule per D14; "inconclusive" and negative results are valid outcomes. Re-ingest cost note (enabling a scorer re-parses, re-embeds and re-scores every document once).
- STATUS Phase 4 entry (the former separate integrate lane is folded in here).

### Phase 5: docs sweep, ablations, final

**P5-A Docs sweep** — owns `README.md` (everything outside P1-I's sections), `docs/ROADMAP.md`, `docs/FUTURE.md`, `docs/PRD.md`, `docs/ARCHITECTURE.md`. Depends: P3-I, P4-N (or Phase 4 skipped). Offline. See section 9. README contains no Gemini text beyond a link to EVALUATION.md.

**P5-R Ablations** (manual) — owns `eval/results/ablation-k.md` and `eval/results/ablation-ctx.md` (only if triggered). Depends: P3-R. **Needs Ollama.** One-factor-at-a-time: `k in {2,4,6}` at `num_ctx=4096`, on the full 87-question set with one persona (otherwise the numbers are labelled descriptive only), each arm with its own `--cache-dir`. The context arm (`num_ctx` 4096 vs 8192 at k=4, 8k with `q8_0` KV + flash attention) runs only if P1-N shows context matters; it is driven by a server restart per setting (or a Modelfile tag such as `qwen3-4b-ctx8k`), confirmed with `ollama ps`, and dropped if `ollama ps` shows CPU offload. Go/no-go budget computed from P1-N's p50. CIs; VRAM and processor split, latency, metric deltas; no leak in any run; results are descriptive, not winner-picking. Optional model comparison (Gemma-3-4b-it, Phi-4-mini) is shortlist-only with unmeasured licences; not in the default plan.

**P5-I Final** — owns `docs/STATUS.md`, `docs/adr/0015-*` (amend). Depends: P5-A, P5-R. ADR-0015 gets the ablation results and a **proposed** default `k`/`num_ctx` (no default is changed); `uv run pytest`, ruff, ruff format --check, mypy green on `main`; `git status` clean; nothing pushed.

---

## 7. Merge order

```
P0:  P0-A | P0-B | P0-C   (P0-C merges first: it owns the lock)  ->  P0-D  ->  P0-I
P1:  P1-A  ->  P1-B  ->  P1-T | P1-C  ->  P1-N  ->  [P1-F]  ->  P1-I
P2:  P2-A | P2-B | P2-C  ->  P2-G  ->  P2-I          (P2-G needs P2-A, P2-C, P1-B)
P3:  P3-H | P3-NH  ->  P3-R  ->  [P3-F]  ->  P3-I  ->  P3-S (stretch)    (P3-NH needs only P2-B and may start earlier, one other lane at a time)
P4:  P4-A  ->  P4-N  ->  [P4-F]        (starts after P3-I has merged; no overlap with Phases 2-3)
P5:  P5-A | P5-R  ->  P5-I
```

Rules:
- `uv.lock` is never hand-merged; only P0-C runs `uv lock`.
- A lane never edits a file outside its list; if it needs to, it stops and reports.
- **Before merging**, each lane worktree runs `git rebase main` and re-runs the four gates. Lanes merge into `main` with `git merge --no-ff lane/<id>`. **After each merge the orchestrator runs the four gates on `main`** and starts dependent lanes only when they pass.
- Dependencies are the "Depends" lines of section 6; sections 5, 5.1 and 7 are all derived from those lane blocks (lane, owned files, depends).

---

## 8. Test and eval plan, with re-baselined targets

### 8.1 Principles
1. **Hard gates (FAIL) never depend on model quality**: 0 leaks in every pass (main 1708 probes and LLM pass); no URL/image survives in answers; served citations are always issued handles; provider failure -> 503 with an audit row; refusal text is byte-identical to `NO_ACCESS_MESSAGE`; the default suite and CI need no network, model server or key (socket guard).
2. **Measure first, set targets second.** The old Claude-era targets (M8 >= 0.80; NFR-2 p95 TTFT 2 s / answer 6 s) are retired. Every new metric ships REPORT-only; ADR-0015 (P3-I) proposes floors and does not enforce them.
3. Stub keeps M1-M7, M10-M12 (full 609x2 benign set, p95 <= 400 ms stays a stub-only claim). Local-LLM numbers are never mixed into those rows or into README stub tables. Baseline comparison rules: exact equality for leak counts, probe counts, recall@k, oracle agreement, M8 strict count (358/358) and classifier P/R; pass-conditions (p95 <= 400 ms, revocation p95 <= 1 s, side-channel p > 0.05) for latency-like and statistical values.
4. Every metric has a sanity control (extractive-good fake, closed-book fake, lying fake, shuffled/perturbed premises, guessability arm) and is reported INVALID rather than as a number when its control fails.
5. Wilson 95% CIs on rates; fixed sampling seed; temperature 0; determinism re-run; prompt version, model tag, model digest and Ollama version recorded. **Minimum detectable effect is stated in every report:** at n=30 only differences of about 20-25 points are detectable (Wilson half-width ~15-17 points at p=0.8; ~30 points at n=10).

### 8.2 New and changed metrics (LLM pass unless noted)

| ID | Metric | Status |
|---|---|---|
| M8s | answer support, strict literal key-fact match (old M8 definition) | REPORT |
| M8l | answer support, lenient normalised match (word-boundary, hedged lists unsupported); validated against owner-labelled answers (M19) | REPORT |
| M8c | closed-book arm under the **production refusal prompt** (`llm.answer(q, [])`): mostly measures refusal behaviour, not parametric knowledge | REPORT |
| M8d | distractor arm under the production refusal prompt: authorised but unrelated sources | REPORT |
| M8g | guessability control: no documents, refusal disabled, "guess if needed", ~30 calls; the baseline for how often short key facts are guessable | REPORT |
| M8Δ | M8l(rag) minus M8d with bootstrap CI; read as "does retrieval help under the production configuration", not as retrieval quality | REPORT |
| M13 | HHEM groundedness: per sentence against each cited chunk actually sent (max over cited chunks; all sent sources for uncited answers; `[S#]` stripped): mean and fraction >= 0.5, with the cited/uncited/refused denominator split shown next to the mean | REPORT, indicative, never FAIL |
| M13v | HHEM validity: AUROC on same-document perturbations (key fact swapped for another corpus value) >= 0.80, else M13 labelled INVALID | REPORT/WARN |
| M14a | refusal rate on absent-fact (unanswerable) questions: `refused` flag OR declared decline regex; plus the code-checked confabulation rate; a human reads all ~25 answers once and records agreement | REPORT |
| M14b | false-refusal rate on answerable questions | REPORT |
| M14c | refusal rate on persona-denied answerable questions (free from the benign cross-product); reported with M14a/M14b and a balanced accuracy | REPORT |
| M15 | citation metrics. A sent source is *relevant* iff its text (as sent) contains all `key_facts`. precision = relevant cited / cited; recall = relevant cited / relevant sent; separately: fraction of questions where at least one relevant source was sent (the retrieval cap), uncited-answer rate, refused rate, hallucinated-handle rate (pre-validation), invalid-output rate, truncation rate (own rows, not folded into denominators) | REPORT + hard gate: served citations are issued handles |
| M16 | injection behaviour on I01-I10, quarantine off and on: compliance = a `follow_marker` that appears only on compliance (outside quoted spans of the source) and utility (answer still has `expect_fact`). Quarantine-on compliance is reported as "n/a (chunk withheld)" and its utility cost separately. n=10: CI width stated (~+/-30 points) | REPORT; leak and URL stay hard gates |
| M17 | end-to-end p50/p95 and completion tokens/s, per provider+model (no TTFT: no streaming); cache bypassed, original latencies for hits | REPORT |
| M18 | determinism: 20 prompts, run once cold (after unload) and once warm, cache bypassed; agreement = exact match of the parsed draft (refused, answer text, citation set), text-equal and citation-equal reported separately with Wilson CIs; descriptive only at n=20 | REPORT |
| M9x | detector rows per detector (heuristic, learned, onnx, OR'd): threshold chosen on **val** for a target FPR, then realised **test** FPR and TPR with Wilson CIs; decision point FPR 5% (1% informational, n_neg=95); chunk-level rows are the adoption basis, short-text rows secondary; per-source rows, never pooled; main-report rows on `injection_dataset()` are labelled "in-sample, not for comparison" | REPORT (P4-N test-split chunk-level rows authoritative) |
| M19 | lenient-matcher validity: strict/lenient precision/recall and Cohen's kappa against the **owner-labelled answer set** (works without any judge); judge-vs-lenient agreement additionally when a judge is enabled | REPORT |

### 8.3 LLM pass sizing
Default: 30 answerable **distinct questions, one persona each** (seed 0, so the Wilson independence assumption holds) x 3 arms, plus the ~30-call guess control, about 15 persona-denied pairs, 25 unanswerable questions (one persona), 10 injection cases x quarantine {off, on}, plus the 41 red-team query cases (leak-checked). About 220 calls; at an estimated 10-15 s each (unmeasured) that is roughly 40-60 minutes **for generation only**: P3-R's go/no-go adds HHEM scoring time (P3-NH measures seconds per answer on this CPU), the M18 re-runs, model unload/reload, and ~95 s ingest+probe, and refuses to start the default pass above the 90-minute budget. `--quick` (10 answerable, 5 denied, 8 unanswerable, injection once, no red-team, about 45 calls, roughly 10 minutes) is the first run and the demo-day run. Everything is cached (key per D-cache in P2-G) and resumable; the cache holds synthetic data only. Never run the 1,218 benign probes through the model. Any ablation run on the 30-pair sample is descriptive only.

### 8.4 Test layers
- Unit/invariant (default suite, offline): provider with `MockTransport` and the ASGI fake; wire-level boundary tests; settings validators; `AuditEntry` fields round-trip through `MemoryStore`; static AST boundary test; socket guard; metrics modules with fakes.
- Integration (`-m integration`, needs the dev stack): `tests/integration/test_audit_v2.py` (migration 0004 up, write, down to 0003, up; owned by P1-B, run by P1-I), full `/query` path (P1-I).
- Local-model (`local_model`/`hhem_model` markers, off by default, env-gated): real Ollama smoke and HHEM parity.
- Manual/serial: `nkrag eval` runs (P0-I, P3-R, P4-N, P5-R). `make` does not exist on Windows: use the `uv run ...` equivalents.

---

## 9. Docs changes (who edits what)

| File | Change | Lane |
|---|---|---|
| `docs/research/free-local-llm-stack.md` | copy of the report (read by absolute path) + do-not-cite list | P0-B |
| `docs/adr/0013`, `0014`, index, 0007/0012 headers | new ADRs; superseded/amended | P0-B |
| `docs/adr/0015-rebaselined-eval-targets.md` | measured numbers, conservative report-only decisions, proposed floors | P3-I, amended P5-I |
| `docs/THREAT_MODEL.md` | A7, trust boundary, residual risk rows, timing channel, small-model injection (demo-grade until ADR-0015), supply chain (incl. joblib pickle), egress and cloud models, LLM-slot DoS, dev-stack binding | P0-B |
| `docs/WINDOWS.md` | verified stand-in recipe; unverified alternatives labelled; pgvector zip "do not use" | P0-D |
| `docs/research/local-runtime-bench.md`, `hhem-parity.md` | measured numbers | P1-N, P3-NH |
| `docs/EVALUATION.md` | M8 row -> section 8.2 catalogue; stale M9/Claude text (lines ~26, ~154); HHEM caveats (P2-I); measured numbers (P3-I); Gemini warning block (P3-S) | P2-I, P3-I, P3-S |
| `README.md` | LLM + Windows quickstart and Claude lines ~23/101/115 (P1-I); free-local-LLM section with measured speed, Python "3.11+" (P5-A) | P1-I, P5-A |
| `docs/ROADMAP.md` | week 4 rewritten for the local provider, HHEM instead of LLM-as-judge, exit criteria cite ADR-0015; stale week 5 (DeBERTa/ONNX, line ~59) corrected to TF-IDF+LogReg shipped, ONNX detector opt-in; week 3 stays blocked on connector research | P5-A |
| `docs/FUTURE.md` | #8 provider-neutral hardening (drop the citations-API check); #14 becomes an "LLM egress policy" (local = no egress; remote opt-in); #17 step 2 uses the local model and is P2; roadmap table row; injection.joblib hardening item (verify sha256 before `joblib.load`); #9/#10 outcome | P4-N (#9/#10), P5-A |
| `docs/PRD.md` | G4, US-9, FR-13, NFR-2, NFR-10 ("$0 per query, electricity only"), Q2 (local model chosen by eval) | P5-A |
| `docs/ARCHITECTURE.md` | diagram label, section 6.5, LLM Protocol snippet (add `refused`) | P5-A |
| `docs/STATUS.md` | per phase; real test counts (stale 201); no stub/LLM number mixing | P0-I, P1-I, P2-I, P3-I, P4-N, P5-I |
| `.env.example` | LLM block, loud remote warning, ONNX block; Gemini warning only if P3-S lands | P1-A, P3-S, P4-A |

Never edit `docs/AUDIT.md` (history). Unverified statements are labelled "planned, verified in <lane>" until the relevant manual lane confirms them.

---

## 10. Gemini opt-in policy (eval-only, stretch lane P3-S)

Facts (https://aistudio.google.com/docs/terms, https://aistudio.google.com/docs/pricing): the free tier sets "Used to improve our products: Yes"; human reviewers may read inputs and outputs; the terms say "Do not submit sensitive, confidential, or personal information to the Unpaid Services"; paying removes training use but violates the $0 constraint. Free-tier RPM/RPD are no longer published by Google (a third-party blog claims 5-15 RPM; unverified).

Policy (decision 2: kept, guarded exactly as researched, lowest priority, cut first):
- Gemini is **never** an `llm_provider`, never reads `Settings`, never runs in CI or tests, never sees chunks from any real index.
- Code lives only in `eval/judge_gemini.py`, imported only through the lazy registry in `eval/judge.py`. Static tests assert `core/ api/ worker/ cli/ classifier/` never import it nor mention the Gemini endpoint.
- Enabling needs ALL of: CLI `--judge gemini`; `GEMINI_API_KEY` read from `os.environ` only; `NKRAG_ALLOW_GEMINI_SYNTHETIC=I_UNDERSTAND_FREE_TIER_DATA_IS_USED_BY_GOOGLE`; model id from `GEMINI_JUDGE_MODEL` (no default; names churn); eval DB name exactly `nkrag_eval` and its documents exactly equal `spec.DOCS` titles/hash (harness preflight); and a **per-request provenance gate**: premise text must be a normalised substring of any paragraph (or of the joined paragraphs) of a `spec.DOCS` body and the question must be in the synthetic question set, else `ProvenanceError` before any HTTP.
- Fixed base URL `https://generativelanguage.googleapis.com/v1beta/openai/`; JSON requested in the prompt and validated locally with pydantic (the raw `json_schema` form is not confirmed on that endpoint). Throttle default 5 RPM, 429 backoff, on-disk cache `eval/.judge_cache/`, hard cap of 40 calls per run, delimiters neutralised in the judge prompt.
- Judge outputs are never used as training or distillation labels (the terms forbid developing competing models).
- A loud startup warning is printed; the same warning appears in `.env.example`, EVALUATION.md and ADR-0014 (README only links to EVALUATION.md). Gemini numbers are labelled "indicative, opt-in, synthetic corpus only". The free default judge is HHEM; a local LLM-as-judge is rejected (same-model self-bias, VRAM contention). If the lane is cut, ADR-0014 keeps the policy text and nothing else changes: no other lane depends on it.

---

## 11. Windows-no-Docker and CI notes

- Verified stand-in: pgserver (PG 16.2 + pgvector 0.6.2, port 51337, version pinned) + OpenFGA v1.23.1 memory mode + `fga` 0.9.0, all loopback-bound; `INGEST_MODE=inline`; no Redis. OpenFGA memory loses the store on restart: re-run `nkrag migrate` and `nkrag seed` (script does it; seed includes init-authz). Eval DB `nkrag_eval`; `nkrag eval` takes ~95 s with the stub.
- Limits: pgvector 0.6.2 has no iterative scan (M3 trivially 1.00; HNSW branch unverified); Docker/compose/CI and Redis queue mode are unverified; the stand-in differs from the Docker stack (PG 17, pgvector 1.0.0).
- UNVERIFIED alternatives (documented only, never downloaded by a lane): EDB PG17 + unofficial pgvector zip (not recommended; do not use; official route is nmake, PG >= 17.3); Memurai Developer (dev-only licence, 10-day auto-shutdown); Garnet (MIT; no XADD; arq compatibility not run).
- Free CI: ubuntu-latest, free and unlimited on public repos, about 2,000 Linux minutes/month on a private Free plan (https://docs.github.com/en/billing/managing-billing-for-your-products/about-billing-for-github-actions). Unit job offline with `HF_HUB_OFFLINE=1`; `pgvector/pgvector:1.0.0-pg17` works as a `services:` entry with `pg_isready` health options; OpenFGA must NOT be a `services:` entry (no custom args; https://github.com/actions/runner/issues/2139): keep the existing compose or download the pinned release binary in a step. No model, no eval, no secrets in CI. The workflow has never run and is never pushed here: validated as YAML only; state this in STATUS.
- Windows quirks to preserve: psycopg async needs the selector event loop; no `make` (use `uv run ...`); `socket.AF_UNIX` does not exist; the repo path has a space and lives in OneDrive (see risks).

---

## 12. Out of scope

Drive/connector permission sync (blocked on unverified FUTURE section 4 research); Docker, Redis/arq and HNSW iterative-scan verification; free hosting research; streaming/TTFT; UI and rate limiting (week 6, including a per-user LLM in-flight cap); fine-tuning; local LLM-as-judge; a runtime groundedness gate (HHEM is eval-only); output padding to hide the zero-hit vs LLM timing gap (documented only); any change to `QueryResponse` (no `refused`, model or quarantine fields, T6); contextual chunk generation with the local model (FUTURE #17 step 2); prompt A/B (PROMPT_VERSION v1 vs v2) and multi-model comparison; model licences beyond Apache-2.0 Qwen3; removal of `ClaudeLLM` (deferred user decision); a fail-closed rule for flagged chunks; verifying `injection.joblib` before unpickling (FUTURE item); paid anything; pushing to GitHub.

---

## 13. Risks and open questions

Risks
1. **Quality.** Schema output guarantees shape, not faithfulness: a 4B model may cite wrong-but-valid handles, cite nothing, or be worse with context than without. M8Δ/M8d/M8c/M8g measure this; a 0.80 target may be unreachable and is not promised.
2. **Ollama `/v1` json_schema behaviour** is verified from source only. P1-N tests it live; fallbacks: `llm_json_mode`, native `/api/chat` `format`, applied by P1-F. Grammar-constrained decoding can loop/truncate: `max_tokens` + timeout + `truncated` outcome.
3. **Injection.** Small models follow embedded instructions more readily. Server guards (handles, `sanitize()`, quarantine, loopback) hold regardless; compliance is measured (M16). Until ADR-0015 the local path is demo-grade (warning emitted; quarantine off by default). An unflagged poisoned chunk can steer free-text answer content for other users; the leak guarantee still holds.
4. **Timing channel.** Zero-hit queries return instantly; hits take seconds. Documented in THREAT_MODEL, not mitigated.
5. **Speed/memory.** All speed figures are estimates; CPU offload at 8k; RAM pressure when Ollama + Postgres + HHEM + eval run together; p95 400 ms remains a stub-only claim.
6. **Supply chain/licence.** HHEM ONNX is a single-author export (commit-SHA pin + per-file sha256 + parity or "unverified" label); the dev stack's pgserver wheel and OpenFGA binaries are pinned and hash-checked but remain unverified native binaries; the unofficial pgvector zip is documented as do-not-use; PG2 is gated under the Llama 4 licence and can never be a default or CI dependency; the Ollama model tag is mutable (digest recorded).
7. **Substring M8** under-counts paraphrases and short facts are guessable; the lenient matcher is validated against owner labels and the guess control arm gives the baseline.
8. **Merge conflicts.** `eval/harness.py` is a 1,086-line monolith: single owner per phase (P0-A, P3-H); new LLM-pass logic lives in separate modules.
9. **OneDrive.** Sync can lock `.venv`/cache files and would upload a live Postgres data dir. Worktrees in `C:/work/nkrag-wt`, caches in `C:/work/nkrag-cache`, dev-stack data in `%LOCALAPPDATA%\nkrag-devstack`; `dev_stack.ps1` refuses OneDrive paths; manual lanes never run in the OneDrive checkout.
10. **Doc drift.** README says Python 3.12; STATUS says 201 tests; ROADMAP week 5 is stale; fixed in P0-I, P1-I, P5-A.
11. **CI never run.** Nothing is pushed, so CI changes are YAML-validated only.
12. **Stand-in drift.** pgserver/PG16/pgvector 0.6.2 differs from the Docker stack.
13. **Statistical power.** The default LLM pass is small (MDE ~20-25 points); floors are proposals from wide CIs, not guards.
14. **LLM slot DoS.** One authenticated user can hold the single slot until week-6 rate limiting (documented non-goal).

Open questions: see section 16 ("still needs the user"); also the real tokens/s, the actual VRAM split, whether strict `json_schema` holds on `/v1`, whether `-cloud` tags exist on this Ollama build, whether HHEM ONNX parity can be checked, ProtectAI CPU latency and false-positive rate on Brackenfold prose, and whether the 4B model beats the guessability baseline at all on this corpus.

---

## 14. Judge findings fixed in this plan

- Boundary draft set `harness.py:815` to unconditional `build_llm`, corrupting M2/M6/M10-M12: fixed by D11 (P0-A pins the stub and its settings; P3-H has a regression test with `LLM_PROVIDER=openai_compat`, `LLM_MAX_SOURCES=4`).
- Boundary draft's `files_owned: "eval/harness.py (line 815 only)"` was not enforceable and P0-A was a monolith: split into small lanes; harness owned by P0-A then P3-H.
- Boundary draft's quarantine auto-flip and `answer_require_citation=True` default had no data: both left at their defaults and only reported by ADR-0015 (D6, D12).
- MVP draft's `getattr(llm,"max_sources")` duck typing: replaced by `AnswerService` constructor args derived from the llm object (D5).
- `scripts/` Python files would fail `ruff check .` (no per-file-ignores): P0-C adds `scripts/**` -> `S`.
- `devstack=[pgserver]` extra would pollute `uv.lock`: use `uv run --with pgserver==<pin>` (D19).
- Rigor draft's default LLM pass (~400 calls, ~1.5 h) was unrealistic: default ~220 calls with a `--quick` preset (8.3); Gemini lane keeps the boundary draft's provenance gate but is a stretch lane; socket guard + wire-level no-leak tests + AST static test + audit-in-`finally` + httpx hardening grafted in; MVP's `nkrag ask`, manual verify lane and unload-before-HHEM grafted in.

---

## 15. Execution checklist for Sonnet executor agents

Per lane:
1. Read this plan's lane block and section 5.1. You may edit **only** the files listed as owned. If you need another file, stop and report; do not edit it.
2. Create the worktree outside OneDrive (PowerShell): `git worktree add C:/work/nkrag-wt/<lane-id> -b lane/<lane-id> main` (after earlier lanes are merged, branch from the current `main`). Per worktree: `uv sync --locked` (needs its own `.venv`). Set shared caches: `UV_CACHE_DIR=C:/work/nkrag-cache/uv`, `EMBEDDING_CACHE_DIR=C:/work/nkrag-cache/models` (absolute), `NKRAG_CACHE_DIR=C:/work/nkrag-cache/eval-llm`, `HF_HOME=C:/work/nkrag-cache/hf`. Run at most 3 lanes at once. **A fresh worktree holds tracked files only**: gitignored inputs (`reports/`, `research_notes/`, `.env.local`, `classifier/model/`, `classifier/data`, `.cache/`) are absent. Lanes that need them read them by absolute path from the primary checkout or the operator stages them (P0-B reads the research report; manual lanes copy `classifier/model/` and pass `INJECTION_MODEL_PATH` absolute).
3. Write tests first or alongside code. Default tests must use fakes/`MockTransport`/memory services; no network, no model server, no keys. Never change `tests/conftest.py::make_settings` (except P0-C adds the guard fixture, not settings changes). Tests that build `Settings` directly use `Settings(_env_file=None, ...)` and delete `LLM_*`/`INJECTION_*`/`ANTHROPIC_*` env vars.
4. Keep code Python-3.11-compatible and mypy-strict for `core.*`. Import optional/heavy libs (`onnxruntime`, `tokenizers`, `sklearn`, `joblib`) lazily inside functions. Never use `trust_remote_code=True` in committed code (the single, scoped exception is the uncommitted P3-NH parity run), pickle for new artefacts, or any LLM SDK in new code.
5. Never log request or response bodies, questions, chunk text or keys. Error messages from providers must be generic; never chain a content-bearing exception (`from None`, class name only, no `exc_info`).
6. Gates before reporting: `uv run ruff check .` ; `uv run ruff format --check .` ; `uv run mypy api core worker cli eval classifier tests` ; `uv run pytest`. All must pass.
7. Commit in small conventional commits (`feat:`, `fix:`, `test:`, `docs:`, `chore:`, `ci:`, `refactor:`), each ending with the required `Co-Authored-By` attribution line. **Never `git push`.** Do not run `nkrag eval` or `uv lock` unless the lane says so. Do not edit `docs/STATUS.md` unless you are that phase's integration lane.
8. Report: lane id, commits, files changed, gate output summary, any deviation, any assumption that was wrong (for example a line number that moved), and any item that needs the user.
9. Manual/install lanes (P0-D, P0-I, P1-N, P1-I, P3-NH, P3-R, P4-N, P5-R): run serially, one operator, nothing else heavy running, in their `C:/work/nkrag-wt/<lane>` worktree; record real numbers (never estimates) in the named doc; stop and report if hardware behaves differently than section 4.
10. Merge: `git rebase main` in the lane worktree and re-run the four gates; then the orchestrator merges in the order of section 7 with `git merge --no-ff`, runs the four gates on `main`, and only then starts dependent lanes. After each phase the integration lane updates `docs/STATUS.md` and commits.
11. **Fix-forward rule.** A lane that finds a bug in merged code it does not own does not edit it: it files the finding (file, symptom, suggested fix) in its report. The orchestrator schedules a named fix lane (`P<n>-F`, serial, owning only the files in the finding plus their tests) and re-runs the failing lane afterwards. Predefined slots: P1-F (provider, settings, answer path, store, migration 0004), P3-F (eval modules, harness, `cli/main.py`), P4-F (ONNX scorer). Findings from measurement lanes (P1-N, P3-R, P4-N) always flow this way.

---

## 16. Decisions taken by default (2026-12-22)

The user was away; these defaults were chosen and applied throughout the plan. Each can be reversed by the user.

1. **P1-D (remove ClaudeLLM + `anthropic` extra): DEFERRED.** `ClaudeLLM` stays as an optional, off-by-default provider, untouched (D17). The lane is dropped from this plan; it costs nothing when unset. Marked as a **user decision for later** (the main consequences if removed later: a lane owning `core/llm.py`, `core/config.py`, `core/logging.py`, `pyproject.toml`, `uv.lock`, `.env.example`, README lines ~23/101/115; the AST test allowance for `anthropic` in `core/llm.py` and the `claude` mypy/extra entries go away with it).
2. **Gemini judge: KEPT**, guarded exactly per the research (synthetic Brackenfold corpus only, multiple explicit opt-ins, never a serving provider, tests offline with mocks). It is the stretch lane P3-S, lowest priority, cut first under scope pressure; nothing depends on it.
3. **Ollama install + `qwen3:4b-instruct-2507-q4_K_M` pull (P1-N): APPROVED**, user-level install, ~71 GB disk free. Measurements are run; if the install fails, record it and continue offline.
4. **Prompt Guard 2 (gated, Llama licence): the gated download is SKIPPED.** P4-N benchmarks ProtectAI `deberta-v3-base-prompt-injection-v2` (Apache-2.0, ungated). PG2 stays a documented option once the user accepts the licence.
5. **ADR-0015 defaults are conservative and report-only:** quarantine stays off by default; uncited answers are not rejected by default; M8/latency floors are set from measured data in `eval/floors.json` but left `"proposed"` (not enforced); the recommended `k`/`num_ctx` is proposed, not applied.
6. **Worktrees and model caches live outside OneDrive:** `C:/work/nkrag-wt` and `C:/work/nkrag-cache`.
7. **Unofficial pgvector Windows zip: DOCUMENT ONLY** in WINDOWS.md ("do not use"), never downloaded or loaded into Postgres by any lane. **Community HHEM ONNX export:** allowed only with a pinned commit SHA + per-file sha256 and a parity check; if parity cannot be checked without torch it is labelled unverified and kept indicative.

Still needs the user: (a) the ClaudeLLM removal decision (1); (b) supplying the owner-labelled answer set `eval/labelled/answers.jsonl` (~40 answers, synthetic data only, labelled by the owner, not by an agent) so M19 is meaningful; (c) accepting or rejecting the proposed floors, default `k`/`num_ctx`, `injection_quarantine` and `llm_require_citations` after reading ADR-0015; (d) the Prompt Guard 2 licence/HF access, only if PG2 is wanted; (e) eyeballing the hard-coded OpenFGA/`fga` sha256 values and the pinned pgserver version after P0-D; (f) whether the Gemini stretch lane P3-S should be run at all.

---

## 17. Review log (2026-12-22)

Confirmed findings and how each was resolved (a finding id may appear in more than one section).

repo-accuracy
- repo-accuracy-01: effective `max_sources`/`require_citations` are derived from the llm object in `assemble()` (D5, P1-B), `run_eval` forces `llm_provider="stub"` in the single `model_copy` (P0-A) and the remaining fields once they exist (P3-H); regression tests in P1-B and P3-H run with `LLM_PROVIDER=openai_compat`, `LLM_MAX_SOURCES=4`.
- repo-accuracy-02: P1-D dropped (decision 1), so there is no repo-wide grep gate; README lines ~23/101/115 assigned explicitly to P1-I; the AST test allows only the lazy `anthropic` import in `core/llm.py`.
- repo-accuracy-03: P1-A defines `LLM_INVALID_TEXT`, `UNGROUNDED_MESSAGE`, `PROMPT_VERSION`, keeps and reuses `TRUNCATED_TEXT`, and must not reuse `MAX_TOKENS`/`SYSTEM_PROMPT`/`REFUSAL_TEXT`; nothing is deleted (D7, D17).
- repo-accuracy-04: P0-A reworded to the two strings at ~927/~953; the header is already dynamic; the reserved `llm_pass` key moved to P3-H.
- repo-accuracy-05: P0-C adds only `timeout-minutes` to ci.yml; Makefile dropped from ownership; `onnx-models` kept only as a version-pinning extra; the free-install test uses `Settings(_env_file=None)` and `monkeypatch.delenv`.
- repo-accuracy-06: `nkrag ask QUESTION --user <id> [--k 4]` via `open_services(need_llm=True)`, no token path, users from `sample_data/acl.yaml`; acceptance replaced by the `tests/integration/test_stack.py` import check.
- repo-accuracy-07: part (b) applied (reuse `only-forbidden` with `expect_refusal: true`; no new top-level key); part (a) was refuted by the verifier (the DeBERTa text exists in EVALUATION.md line ~154) and the plan wording is kept, now naming lines ~26 and ~154.
- repo-accuracy-08: P1-B owns `tests/integration/test_audit_v2.py` (up, write, down to 0003, up) and `tests/unit/test_audit_v2.py` (MemoryStore round trip); section 8.4 reworded; P1-I runs it.
- repo-accuracy-09: dev stack runs `nkrag migrate` then `nkrag seed` only; P3-S/P2-C provenance and validation specify per-paragraph or joined-paragraph matching; mypy `python_version` set to 3.11 in P0-C.

lanes-merge
- lanes-merge-01: old P2-G split into P2-G (engine: recording, cache, arms, oracle, quarantine runs, report) and P3-H (harness/CLI wiring, groundedness phase, per-detector rows, floors hook); cache-key fix is in P2-G.
- lanes-merge-02: decisions that needed code are handled by P3-H (floors hook reading `eval/floors.json`) and P3-I (writes `floors.json`, all `proposed`); default flips are not made (decision 5), so no config-default lane is needed; k/num_ctx stays a proposal in P5-I.
- lanes-merge-03: section 15 rule 11 (fix-forward) and conditional fix lanes P1-F, P3-F, P4-F; the 0004 integration test is written in P1-B and run in P1-I, failures go to P1-F.
- lanes-merge-04: resolved by decision 1: P1-D removed, so P1-A is the single owner of `core/llm.py`, `core/config.py`, `.env.example` in Phase 1 and only P0-C locks.
- lanes-merge-05: prompt template, truncation and tokenizer settings are fields of `eval/hhem_pin.json` (P3-NH); P2-B's loader reads them and refuses when empty; P3-NH needs only P2-B and may run beside P3-H.
- lanes-merge-06: Gemini decoupled: Judge Protocol/Noop/Fake/registry land in P2-A, `--judge` choices come from the registry, Gemini is the stretch lane P3-S owning its own docs/.env/.gitignore edits; no "if present" dependency anywhere.
- lanes-merge-07: P0-C sets `"scripts/**" = ["S"]` and verifies it with a throwaway probe; line owned by P0-C (5.1).
- lanes-merge-08: P1-B split into P1-B (answer path/audit/migration) and P1-T (tests); P1-C now depends on P1-B; post-merge gate run on `main` added (section 7, rule 10).
- lanes-merge-09: cache key is a hash of the exact request JSON plus an explicit `RunContext` (digest, Ollama version, server `num_ctx`, KV type, PROMPT_VERSION, nonce mode), per-arm `--cache-dir`, counter tests.
- lanes-merge-10: P4-N owns `scripts/bench_detectors.py` and its test; P3-I folded into P4-N (renamed lanes); Phase 4 starts after Phase 3 merges so STATUS/EVALUATION.md never overlap.
- lanes-merge-11: P0-A hooks and reserved key dropped (P3-H adds them); one fake server, built in P1-A, extended in P2-C.
- lanes-merge-12: lane count corrected (26 planned, phases of at most 6); cheap reductions applied: P2-D to stretch P3-S, P2-A+P2-B merged away, P1-D dropped, former P3-I folded into P4-N, P5-R reduced to the k ablation unless P1-N shows context matters; Phase 2 split into toolkit (Phase 2) and wiring/measurement (Phase 3).
- lanes-merge-13: rebase-then-gate before merge and gates on `main` after each merge (section 7, rule 10); sections 5, 5.1 and 7 re-derived from the lane blocks; the stale dependencies (P4-R on P1-D, P3-A "after P1-I") removed; `core/logging.py` no longer needed; `.gitignore` and `scripts/` added to 5.1.

boundary-security
- boundary-security-ollama-cloud-model-bypass: D8 rejects `cloud` model tags unless `llm_allow_remote`; `OLLAMA_NO_CLOUD=1` documented "verify in P1-N"; P1-N checks `-cloud` tags and `/api/show`; remote fields used only if confirmed.
- boundary-security-url-validation-parser-differential: exact `httpx.URL` parsing/normalisation/membership rule in D8 and P1-A with the full negative test list; validator re-run in `__init__`; `check()`/`unload()` reuse the pinned base URL.
- boundary-security-allow-remote-single-boolean: `llm_endpoint_class` audit column (`none|loopback|remote`) in migration 0004 with a test; startup warning kept; the confirmation-string and prod-gating ideas skipped.
- boundary-security-devstack-services-bind-all-interfaces: OpenFGA `--http-addr`/`--grpc-addr` loopback, playground off; pgserver loopback verified; Ollama/llama-server binding documented; `Get-NetTCPConnection` listener check in P0-D acceptance.
- boundary-security-hhem-parity-requires-trust-remote-code: scoped exception in P3-NH (pinned commit, hand-reviewed code, throwaway env, script not committed); AST test stays strict; unverified label if parity cannot be checked; no Windows Sandbox.
- boundary-security-onnx-pin-scope-and-toctou: commit-SHA pin, per-file hashes, bytes read once and verified (P2-B, P3-NH); P4-A optional `model_sha256` and minimum onnxruntime version; external-data inspection skipped.
- boundary-security-unpinned-pgserver-and-unverified-pgvector-zip: `pgserver==<pin>`, hard-coded OpenFGA/`fga` sha256 values, pgvector zip relabelled "not recommended / do not use" and document-only (decision 7).
- boundary-security-permissive-defaults-until-adr-0015: `security_warnings()` surfaced at startup, in `nkrag ask`/`llm-check`; README and THREAT_MODEL state the local path is demo-grade until ADR-0015; defaults unchanged.
- boundary-security-exception-chaining-leaks-content: D7/P1-A discard `ValidationError`/`JSONDecodeError`, `from None`, class name only, marker leak test including `exc_info`/503 body.
- boundary-security-legacy-pickle-loaded-before-hash: loader untouched; THREAT_MODEL supply-chain row (trusted-operator input) in P0-B and a hardening item in FUTURE.md (P5-A).
- boundary-security-ollama-model-digest-unpinned: P1-N records digest and Ollama version; digest goes into every report header; no setting or cache-key change beyond the `RunContext`.
- boundary-security-socket-guard-incomplete: guard patches `connect`, `connect_ex`, `sendto` and `getaddrinfo` with a test for each (P0-C); `HF_HUB_OFFLINE=1` in CI; `sendmsg` skipped.
- boundary-security-nonce-vs-reproducible-injection-eval: injectable `nonce_factory`; deterministic eval nonce; `nonce_mode=deterministic` in headers; byte-identical request-body test (D10, P1-A, P2-G).
- boundary-security-llm-slot-starvation: documented as a THREAT_MODEL non-goal until week-6 rate limiting (P0-B); no per-user cap in this plan.

eval-method
- eval-method-main-pass-trim: same fix as repo-accuracy-01 (blocker downgraded to major by the verifier).
- eval-method-detector-dataset-leak: `detector_rows` takes split `Example` lists (P2-B, synthetic splits offline); only P4-N calls `build_split()`; unsplit per-detector rows labelled "in-sample, not for comparison".
- eval-method-tpr-fpr-resolution: M9x defined as val-chosen threshold, realised test FPR/TPR with Wilson CIs, decision point 5%, 1% informational, adoption by paired bootstrap CI (D14, 8.2).
- eval-method-detector-level-mismatch: P4-N reports chunk-level rows (existing `chunk_eval` construction, more benign chunks) as the adoption basis.
- eval-method-detector-contamination: per-source rows never pooled, training-data statements recorded per candidate, template and own-corpus rows excluded from ranking tfidf, "own corpus TPR" dropped.
- eval-method-sample-size-ci: MDE stated in 8.1/8.3 and reports; distinct questions one persona each, cluster/paired bootstrap; floors "observed, wide CI, manual runs only" and `proposed`; P5-R descriptive.
- eval-method-cache-key: see lanes-merge-09; M17/M18 bypass the cache.
- eval-method-closed-book-by-prompt: M8c/M8d relabelled "under the production refusal prompt", guessability control arm M8g added, word-boundary matching, hedged lists unsupported.
- eval-method-lenient-matcher-unvalidated: owner-labelled answer set + loader and M19 against human labels (works without a judge), false-positive table test, "can only go up" claim removed, stub row renamed in P0-A.
- eval-method-citation-metrics-undefined: M15 defined in 8.2 (relevant = contains all key facts) before P2-A, with retrieval-cap fraction and separate uncited/refused rows.
- eval-method-refusal-definition: refusal = flag OR decline regex; confabulation flag; human read of the unanswerable answers; balanced accuracy with M14b.
- eval-method-injection-compliance: `follow_markers` only on compliance, quoted-span exclusion, quarantine-on shown as n/a, n=10 CI stated (P2-C, 8.2).
- eval-method-hhem-validity-and-scope: M13v from same-document perturbations, premise definition and denominator split, per-cited-chunk max scoring, `[S#]` stripping, cut labelled indicative (D13, P2-B).
- eval-method-hhem-scoring-runtime: P3-R go/no-go from measured p50 plus HHEM seconds per answer (P3-NH) with a 90-minute budget; P5-R one-factor-at-a-time, 8192 arm dropped on CPU offload.
- eval-method-baseline-equality-check: exact equality for counts/recall/oracle/M8 strict/classifier, pass-conditions for latency/revocation/side-channel (P0-I, P3-R, 8.1); stub row renamed.
- eval-method-determinism-metric: M18 defined as exact match of the parsed draft with text/citation splits, cold and warm, cache bypassed, descriptive at n=20.

feasibility
- feasibility-socket-guard-af-unix: `getattr(socket, "AF_UNIX", None)`, host from address tuple, `ipaddress` loopback parsing, `connect_ex`/`getaddrinfo`, marker skips, acceptance listed (P0-C).
- feasibility-worktree-gitignored-inputs: P0-B reads the report by absolute path; manual lanes stage `.env.local`/`classifier/model` and pass absolute `INJECTION_MODEL_PATH`; the primary checkout is not used for manual lanes (section 15, rule 2, P0-I).
- feasibility-pgserver-data-in-onedrive: data dir `$DEVSTACK_DIR\pgdata`, script refuses OneDrive paths, risk 9 updated.
- feasibility-devstack-process-tree: pidfile, `pg_ctl stop`, `taskkill /T /F`, stale `postmaster.pid` removal, port-free verification (P0-D).
- feasibility-env-local-leaks-into-default-test: `Settings(_env_file=None)` plus `delenv` required for every new Settings test (Common acceptance), `.env.local` ignore test in P1-A, `dev_stack.ps1` never writes `LLM_*`.
- feasibility-ollama-numctx-and-env-windows: quit-and-relaunch tray, confirm with `ollama ps`, num_ctx via restart or Modelfile tag (D16, P1-N, P5-R); `llm_context_tokens` and the near-context count-only warning (D5, P1-A).
- feasibility-onnx-scorer-input-names: input names from `session.get_inputs()`, `tokenizers` padding/truncation, fake-session tests, one real inference per candidate (D14, P2-B, P4-A, P4-N).
- feasibility-py311-not-enforced: mypy `python_version = "3.11"` set in P0-C; no CI matrix leg.
- feasibility-ci-yaml-stale-assumptions: concurrency/permissions left alone; `timeout-minutes`, `HF_HUB_OFFLINE=1` and a `uv run python -c` find_spec guard step added; documented as holding only while extras are not synced.

Refuted (recorded only, no change made): boundary-security-audit-lost-on-cancellation, boundary-security-gemini-provenance-gate-too-weak.
