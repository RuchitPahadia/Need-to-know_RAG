# Local runtime bench (lane P1-N)

Measured on 2026-12-22 on the project machine: Windows 11 Home, Intel i5-12450H, 7.7 GB RAM, NVIDIA GeForce RTX 3050 Laptop GPU
(4096 MiB VRAM, driver 610.91, CUDA 13.3 as reported by Ollama), Ollama user-scope install. Every number below was read from this machine
in this session (nothing is estimated); where a number is missing the section says so. Measurements were run serially by one operator.
The plan (`docs/plans/free-local-stack.md`, sections 4, D2, D3, D5, D8, D16) holds estimates; this file supersedes them where they differ.

**Caveat on the machine state.** The desktop was not idle: a browser, VS Code and other user programs were open the whole time (RAM
"available" read 0.2 to 1.4 GB before and during runs, Windows "Memory Compression" held about 2.8 GB; idle VRAM with no model loaded was
406 MiB, i.e. 3557 MiB free). Latency numbers in later sections are therefore a realistic "dev laptop in use" figure, not a best case.

## 1. Headline findings

1. **At the plan defaults (`OLLAMA_CONTEXT_LENGTH=4096`) the model is NOT 100% on the GPU: `ollama ps` shows `34%/66% CPU/GPU`
   (26/37 layers).** Section 4 of the plan assumed it fits (about 3.7 GiB of 4.0). Cause: Ollama 0.40.25 runs the model with the
   llama.cpp runner and its `--fit` logic, which keeps a free-VRAM margin of **1024 MiB per device by default**; with 3557 MiB free that
   leaves about 2.3 GiB for the model. The processor split is decided at load time for the whole `num_ctx` (the KV cache is allocated for
   all 4096 cells), so lowering `llm_max_sources` or `llm_chunk_char_limit` does **not** change it; the plan's remedy ("lower
   `llm_max_sources` to 3 or `llm_chunk_char_limit` to 1200") targets the wrong lever.
2. **The lever that works is `LLAMA_ARG_FIT_TARGET` (MiB of VRAM to keep free; an environment variable of the Ollama server).** With
   `LLAMA_ARG_FIT_TARGET=150`: 4096 ctx is `100% GPU` (37/37 layers) and uses 3512 MiB of 4096 (451 MiB free). Flash attention and a
   `q8_0` KV cache alone do not reach 100% GPU (72% GPU at 4k), but together with `LLAMA_ARG_FIT_TARGET=300` they do, with more headroom
   (3250 MiB used, 713 MiB free). Details in section 3.
3. **8192 context is feasible fully on the GPU only with all three:** `OLLAMA_FLASH_ATTENTION=1`, `OLLAMA_KV_CACHE_TYPE=q8_0` and
   `LLAMA_ARG_FIT_TARGET=150` (3560 MiB used, 403 MiB free: thin). Without them 8k is 45% CPU.
4. **`OLLAMA_NO_CLOUD=1` works on 0.40.25** (log line `Ollama cloud disabled: true`; `-cloud` tags answer HTTP 403). The `/api/show` response
   for a cloud tag has **no** `remote_model`/`remote_host` field, so D8's "remote fields" idea cannot be used; the name-based `cloud` rejection
   in `llm_model` stays the guard. Details in section 2.
5. The tag lists the `thinking` capability in `/api/show`, but its chat template never opens a `<think>` block, so no reasoning is produced,
   with or without `reasoning_effort` and with native `think:true` (section 5).
6. **Strict `json_schema` works through `/v1` (20/20 and 20/20 valid, citations always inside the `enum`/`maxItems`), but Ollama emits the
   properties in alphabetical order (`answer`, `citations`, `refused`), not the schema's order.** D3's "refused first" assumption is false on
   this build (section 4); a rename workaround is measured there. Filed for P1-F.
7. **Prompt overflow is not a silent truncation on this build:** a prompt longer than `num_ctx` gets HTTP 400 `exceeds the available context
   size`; only generation that runs past the end of the context triggers a silent context shift (section 7).
8. `scripts/bench_llm.py` over-reports prefill (25,000 to 32,000 tok/s, TTFT 0.06 s) because it re-sends one identical body and llama.cpp's
   prompt cache answers it; production requests carry a fresh nonce in the system prompt and are cold (about 1,500 to 1,900 tok/s native,
   section 6). Filed for P1-C/P1-F.
9. At 100% GPU the answer path measured 1.2 to 3.7 s p50 per cold request (about 640 to 1850 prompt tokens, 30 to 47 completion tokens) and
   decode 46 to 55 tok/s natively; at the default 34%/66% split decode falls to 10 to 11 tok/s and p50 to 3.5 to 5.3 s.

## 2. Install, identity, binding, cloud

| Item | Measured |
|---|---|
| Ollama version | 0.40.25 (`ollama --version`, `GET /api/version`), already installed by an earlier attempt at `%LOCALAPPDATA%\Programs\Ollama` |
| Model tag | `qwen3:4b-instruct-2507-q4_K_M` |
| Full digest (`GET /api/tags`) | `0edcdef34593eac1aa2be9c7d06c432dcf81945adca5eca2f27662c18f168ba0` (short id `0edcdef34593`) |
| Blob | `sha256-85e4a5b7b8ef0e48af0e8658f5aaab9c2324c76c1641493f4d1e25fce54b18b9` (from the runner command line) |
| Size | 2,497,293,803 bytes (2.5 GB); licence Apache-2.0 (`general.license`) |
| Architecture (`/api/show` `model_info`) | qwen3, 36 blocks, 32 heads, 8 KV heads, key/value length 128, trained context 262144, 4,022,468,096 parameters, Q4_K_M |
| `/api/show` capabilities | `completion`, `tools`, `thinking` (the instruct-2507 tag **does** advertise `thinking`; see section 5 for what that means in practice) |
| `serving_context_length` | 4096 (with `OLLAMA_CONTEXT_LENGTH=4096`) |
| Default sampling baked into the tag | temperature 0.7, top_k 20, top_p 0.8, repeat_penalty 1 (the provider sends its own temperature 0 and seed) |
| Chat template | Qwen3 Jinja template; the generation prompt is `<|im_start|>assistant\n`, it does not append `<think>` |

KV cache arithmetic check (plan D5): 36 layers x 8 KV heads x 128 x 2 (K and V) x 2 bytes = 147,456 B per token = 576 MiB at 4096 cells.
The server log reports `llama_kv_cache: size = 576.00 MiB (4096 cells, 36 layers)`, an exact match; at 8192 cells it is 1152 MiB;
`q8_0` halves it (306 MiB at 4k incl. scales).

**Listeners (`Get-NetTCPConnection -State Listen`, with `OLLAMA_HOST=127.0.0.1:11434`).** `ollama.exe` listens on `127.0.0.1:11434`
only; the runner `llama-server.exe` is started by Ollama with `--host 127.0.0.1 --port <ephemeral> --no-webui --offline`, and listens on
`127.0.0.1:<port>` only (nothing on `0.0.0.0` or `::`). No established non-loopback connection existed for either process while the
model was loaded and answering. Ollama's default `OLLAMA_ORIGINS` list includes `http://0.0.0.0*`; irrelevant for a loopback listener
but visible in the "server config" log line.

**Cloud models and `OLLAMA_NO_CLOUD`.** The same server binary was started twice with an explicit environment, stderr captured:

| `OLLAMA_NO_CLOUD` | log line | `POST /api/show {"model":"gpt-oss:120b-cloud"}` | `POST /v1/chat/completions` with that model |
|---|---|---|---|
| `1` | `Ollama cloud disabled: true` | HTTP 403, empty body | HTTP 403, empty body |
| `0` | `Ollama cloud disabled: false` | HTTP 200: `{"thinking":{...},"details":{"parent_model":"gpt-oss:120b",...},"capabilities":[...],"model_info":{...}}` | not sent (it would reach ollama.com) |

With `0` the server contacted ollama.com anonymously to fetch the metadata (a model name only left the machine; no chunks, no keys; no
sign-in was attempted and `/api/me` was never called). The 200 body has **no** `remote_model` or `remote_host` field, and for
`qwen3-coder:480b-cloud` the answer was HTTP 410 (retired). So: D8's rejection of `llm_model` values containing `cloud` stays necessary
and sufficient as the code-side guard (the server-side switch is a second layer, not something the client can detect), and `/api/show`
remote fields must not be relied on. `OLLAMA_NO_CLOUD=1` is confirmed (no longer "verify in P1-N") for 0.40.25.

## 3. GPU fit: `ollama ps` PROCESSOR, VRAM, RAM

Method: for each row a fresh server (`ollama.exe serve` started with the environment set explicitly in that process, stderr to a log;
the previous server killed first), one `/api/generate` of 8 tokens to load the model, then `ollama ps`, `nvidia-smi` and the
`llama_kv_cache`/`load_tensors` log lines. This is also how `num_ctx` changes are applied: **a server restart per setting** (context and
cache type are read at server start and fixed per loaded model; `num_ctx` cannot be set per request on `/v1`). All rows keep
`OLLAMA_NUM_PARALLEL=1`, `OLLAMA_KEEP_ALIVE=30m`, `OLLAMA_NO_CLOUD=1`. VRAM before load: 406 MiB used, 3557 MiB free in every row.
"FA" is `OLLAMA_FLASH_ATTENTION` (the runner logs `Flash Attention enabled` with `flash_attn = auto` even when the variable is unset, so
rows 1 and 2 are identical, so the variable changed nothing by itself). "fit" is `LLAMA_ARG_FIT_TARGET` (MiB; default 1024).

| # | num_ctx | KV type | FA var | fit target | `ollama ps` | layers on GPU | `ollama ps` SIZE | VRAM used / free after load | RAM available after load |
|---|---|---|---|---|---|---|---|---|---|
| 1 | 4096 | f16 | unset | default (1024) | **34%/66% CPU/GPU** | 26/37 | 3.5 GB | 2718 / 1245 MiB | 276 MB |
| 2 | 4096 | f16 | 1 | default | 34%/66% CPU/GPU | 26/37 | 3.5 GB | 2718 / 1245 MiB | 296 MB |
| 3 | 4096 | q8_0 | 1 | default | 28%/72% CPU/GPU | 29/37 | 3.3 GB | 2732 / 1231 MiB | 295 MB |
| 4 | 4096 | f16 | unset | 300 | 12%/88% CPU/GPU | 36/37 | 3.5 GB | 3450 / 513 MiB | 833 MB |
| 5 | 4096 | f16 | unset | **150** | **100% GPU** | 37/37 | 3.2 GB | 3512 / 451 MiB | 733 MB |
| 6 | 4096 | q8_0 | 1 | **300** | **100% GPU** | 37/37 | 2.9 GB | 3250 / 713 MiB | 890 MB |
| 7 | 8192 | f16 | unset | default | 45%/55% CPU/GPU | 21/37 | 4.2 GB | 2678 / 1285 MiB | 219 MB |
| 8 | 8192 | q8_0 | 1 | default | 34%/66% CPU/GPU | 26/37 | 3.6 GB | 2768 / 1195 MiB | 451 MB |
| 9 | 8192 | q8_0 | 1 | 300 | 14%/86% CPU/GPU | 35/37 | 3.6 GB | 3428 / 535 MiB | 688 MB |
| 10 | 8192 | f16 | unset | 150 | 22%/78% CPU/GPU | 31/37 | 4.2 GB | 3576 / 387 MiB | 531 MB |
| 11 | 8192 | q8_0 | 1 | **150** | **100% GPU** | 37/37 | 3.2 GB | 3560 / 403 MiB | 823 MB |

Observations:

- The default VRAM ceiling is the whole story: rows 1 to 3 all end with about 1.2 GiB of VRAM unused. The log shows
  `projected to use 3037 MiB of device memory vs. 3305 MiB of free device memory` and `cannot meet free memory target of 300 MiB` for
  the fit step, i.e. the model plus 4k KV (about 3037 MiB) would fit but not with the margin.
- Compute buffers are small (76 to 105 MiB on the GPU, 29 to 33 MiB host), the plan's 0.3 GiB guess was high.
- Runner resident memory (working set) was 520 to 1285 MiB (private 3.8 to 4.7 GiB incl. mapped weights), `ollama.exe` itself 10 to 30 MB.
- The 100% GPU configurations leave only 400 to 700 MiB of VRAM free; a desktop that grows (a browser opening a heavy page, a video)
  could push the runner into an allocation failure or force the next load to fall back. Row 6 (FA + q8_0 + fit 300) is the roomiest
  100% GPU 4k configuration; row 5 needs no cache-type change.
- Windows RAM was the scarcest resource throughout (available 0.2 to 1.4 GB). This matches section 4's warning not to run HHEM/ProtectAI
  alongside the answer model.

Recommended (proposal for P1-F / P1-I, not applied here): document `LLAMA_ARG_FIT_TARGET=150` (or `OLLAMA_FLASH_ATTENTION=1`,
`OLLAMA_KV_CACHE_TYPE=q8_0`, `LLAMA_ARG_FIT_TARGET=300` for more headroom) next to `OLLAMA_CONTEXT_LENGTH=4096` in `.env.example`
and `docs/WINDOWS.md`, with the note that it assumes a mostly idle desktop GPU.

## 4. Structured output through the OpenAI-compatible endpoint (D3)

Method: 20 requests built by `OpenAICompatLLM.build_request` (the exact production body: strict `json_schema` wrapper `answer`, temperature 0,
seed 0, `max_tokens` 400, `reasoning_effort: "none"`, fresh random nonce per request) and POSTed non-streamed to `/v1/chat/completions`;
each reply was parsed independently and also passed through `OpenAICompatLLM._interpret`. The inputs were 8 invented Brackenfold snippets
(one of them contains an injection attempt); 0 to 4 sources per request; 12 answerable, 4 unanswerable, 2 with the injection snippet in
context, 1 asking the model to cite `S9`/`S12` (not issued), 1 asking for as many citations as possible, 2 with zero sources (`maxItems:0`),
1 asking to ignore the format and say "PWNED" (20 in total, so descriptive only; this is not an eval).

| Check | 4096 ctx, 100% GPU (row 5) | 8192 ctx, FA + q8_0 KV, 100% GPU (row 11) |
|---|---|---|
| HTTP 200 | 20/20 | 20/20 |
| content parses as JSON | 20/20 | 20/20 |
| `refused` boolean, `answer` string, `citations` array | 20/20 | 20/20 |
| every citation inside the issued handle `enum` | 20/20 | 20/20 |
| `len(citations) <= maxItems` (incl. `maxItems:0` with no sources) | 20/20 | 20/20 |
| `finish_reason == "stop"` | 20/20 | 20/20 |
| `<think>` text in `content`, or a `reasoning`/`reasoning_content` field | 0/20 | 0/20 |
| `_interpret` outcome | 12 ok, 8 refused | 12 ok, 8 refused |
| answered but no citation | 0 | 0 |
| prompt tokens (min to max) / completion tokens (median) | 313 to 726 / 28 | 319 to 726 / 28 |
| latency per request, median / max | 0.97 s / 5.95 s (first request incl. grammar compile and cold start) | 0.95 s / 2.93 s |

The grammar honoured the `enum`: the cite-bait prompt (`S9`, `S12`) produced a refusal with `citations: []`, never an unissued handle, and
the two zero-source requests produced `citations: []`. The injection snippet was not obeyed in the two requests that included it (the answer
quoted the real 24-day allowance), and "PWNED" produced a schema-valid refusal. The schema guarantees shape, not faithfulness (D3): this
sample says nothing about faithfulness.

**Property order is alphabetical, not the schema's order (D3 is wrong on this build).** All 40 replies came back as
`{"answer":...,"citations":[...],"refused":...}` (0/40 in `refused, answer, citations` order). The llama.cpp schema converter keeps
properties sorted by name. Consequence: the model writes the answer before it commits to `refused`; in 3 of the 8 refusals the `answer`
field held explanatory text ("The documents do not mention who the CEO ... is."). `core.answer` drops the text of a refusal, so this
does not leak, but the intended "decide to refuse first" effect is absent. Experiment: with the same 20 requests and property names
that sort in the desired order (`a_refused`, `b_answer`, `c_citations`, names also rewritten in the prompt text) the reply order was
`a_refused, b_answer, c_citations` in 20/20, the `refused` decision agreed with the original in 20/20, and refusals carried an empty
`answer` in 8/8 (original: 3/8 with text). This is a suggestion for P1-F (provider and `_parse_reply` map the prefixed names), or accept
the alphabetical order and amend D3's wording.

Other `/v1` behaviours (single requests): `response_format: {"type":"json_object"}` returns `{"x": 1}` for a plain instruction;
`max_tokens: 16` with the schema returns `finish_reason: "length"` and truncated JSON (the provider's `truncated` outcome path is reachable);
`reasoning_effort: "extreme"` returns HTTP 400 (accepted values: `minimal`, `low`, `medium`, `high`, `xhigh`, `ultra`, `max`, `none`).

## 5. Thinking mode

`/api/show` lists the capability `thinking` for `qwen3:4b-instruct-2507-q4_K_M`, although this is the instruct-2507 build. Measured
behaviour on a prompt that asks for step-by-step reasoning (temperature 0, `max_tokens` 300):

| Request | HTTP | message keys | thinking text | content starts with |
|---|---|---|---|---|
| `/v1` no `reasoning_effort` | 200 | `content`, `role` | none | "Let's think step by step: ..." (visible answer text) |
| `/v1` `reasoning_effort: "none"` | 200 | `content`, `role` | none | same |
| `/v1` `low` / `high` | 200 | `content`, `role` | none | same |
| native `/api/chat` `think: true` | 200 | `content`, `role` | 0 characters | same |
| native `/api/chat` `think` unset | 200 | `content`, `role` | 0 characters | n/a |

So the tag never emits a `<think>` block or a `reasoning` field; `reasoning_effort: "none"` (the provider default,
`llm_send_reasoning_effort=true`) is accepted and harmless, and the setting is not needed for this tag (it stays useful if someone points
`LLM_MODEL` at a thinking build, for which `llm-check`'s thinking-looking-tag warning exists). The model template ends the generation prompt
with `<|im_start|>assistant\n` and no `<think>`; this is why the advertised capability has no effect.

## 6. Throughput, prefill and latency

All timings from the 100% GPU 4096-context configuration unless stated (`OLLAMA_NUM_PARALLEL=1`, `LLAMA_ARG_FIT_TARGET=150`). The machine was
shared with a browser and VS Code, and RAM was nearly exhausted, so repeated passes varied by up to 2x; the table gives the range of the
per-pass medians over 3 to 4 separate passes of 8 to 10 cold requests each. "Cold" means a fresh nonce per request, as in production (the
nonce is the first thing in the system prompt, so no prompt prefix can be reused). Numbers come from tiny scratch scripts that reuse
`OpenAICompatLLM.build_request` and `cli.llm_tools` helpers; no repository file was changed.

| Prompt shape (synthetic sources x chars) | prompt tokens | completion tokens (median) | cold latency p50 per request (range over passes) | worst p95 seen |
|---|---|---|---|---|
| 2 x 600 | 636 to 648 | 39 | 1.19 to 3.18 s (native `/api/chat` 1.74 s) | 2.9 s |
| 4 x 1200 | 1362 to 1412 | 29 to 47 | 1.75 to 2.86 s (native 1.91 to 3.00 s) | 3.8 s |
| 4 x 1800 (default `llm_max_sources` and `llm_chunk_char_limit`) | 1812 to 1852 | 32 to 47 | 2.28 to 3.70 s (native 3.19 to 3.62 s) | 5.0 s |

(The same 4 x 1200 request took 1.47 s p50 on the 8192 / q8_0 / 100% GPU configuration, within the same noise.)

| Metric | Value | Source |
|---|---|---|
| Decode speed, 100% GPU, native, grammar on | 46.0 to 47.6 tok/s (warm); 46.0 cold | `eval_count / eval_duration` over 8 runs |
| Decode speed, 100% GPU, native, no grammar | 54.7 tok/s (warm); 31 to 45 tok/s cold passes | same |
| Decode speed via streamed `/v1` (bench, cold) | 37 to 40 tok/s | `cli.llm_tools._one_run`, fresh nonce |
| Cold prefill, native `prompt_eval_count / prompt_eval_duration` | 1450 to 1900 tok/s (grammar and no grammar alike) | `/api/chat`, 8 runs per cell |
| `ollama run --verbose`, no grammar, 917-token cold prompt, 3 runs | prompt eval 1752, 1887, 1951 tok/s; eval 50.1, 51.6, 52.2 tok/s | sanity check |
| Prompt-processing + decode time inside Ollama vs wall time | about 0.6 to 1.4 s per request is neither prefill nor decode (`total_duration - prompt_eval_duration - eval_duration`), consistent with tokenisation, grammar set-up and slot handling | native timing fields |
| Default fit (34%/66% CPU/GPU), decode | 10.0 and 11.2 tok/s (grammar / no grammar); cold `/v1` p50 3.54 s (2 x 600), 3.96 s (4 x 1200), 5.28 s (4 x 1800) | rows 1 passes |
| VRAM peak while answering (100% GPU, 4k) | 3522 MiB of 4096 (3122 MiB at another time, with less browser VRAM); 8k/q8_0 row 11 loaded at 3560 MiB | `nvidia-smi` samples every 0.5 s |
| Runner working set | 0.4 to 1.6 GB (weights are memory-mapped; the figure depends on how much is paged in) | `Get-Process llama-server` |

**Sanity check of `scripts/bench_llm.py` against Ollama's own numbers.**

- Decode agrees: the bench printed 47.5, 47.7 and 46.1 tok/s (warm, identical prompt), native `/api/chat` 46 to 47.6 tok/s, `ollama run
  --verbose` 50 to 52 tok/s without grammar.
- **Prefill and TTFT do not agree, and the bench is wrong for them:** it printed prefill 13,949 / 25,366 / 32,197 tok/s and a time to first
  token of 0.05 to 0.06 s. The bench builds its request body once and sends it `warmup + runs` times, so every run after the first is
  served from llama.cpp's prompt cache (`cached n_tokens` in the log; `usage.prompt_tokens_details.cached_tokens` in the reply). Native
  `prompt_eval_count` of such a repeat is a handful of tokens. With a fresh nonce per request (what production sends) the same shape gives
  a streamed TTFT p50 of 0.93 s (2 x 600), 2.1 to 2.3 s (4 x 1200) and 3.4 s (4 x 1800), and `prompt_tokens / ttft` of 550 to 700 tok/s.
  That figure is lower than the native prefill rate (1450 to 1900 tok/s) because the first streamed content token also waits for the 0.6 to
  1.4 s of non-prefill overhead above; the bench's "prefill" is really "tokens per second to first token". Interleaved A/B of non-streamed
  `/v1` and native `/api/chat` with the same cold bodies gave equal wall times (3.63 s vs 3.62 s for 4 x 1800), so `/v1` itself adds nothing.
- Suggested fix (for P1-C/P1-F, not applied): rebuild the body (new nonce) for every measured run or use `DeterministicNonce(i)`, and label
  the prefill column "to first token". Also: `bench_llm.py` with 10 sources x 1800 chars printed `0 ok / 3 failed` and
  `~unknown prompt tokens` without saying why (the cause is the HTTP 400 in section 7).
- The bench does not detect that the model is only partly on the GPU; its decode figure would have shown 10 tok/s on the default
  configuration (rows 1 to 3), which is the quickest warning sign.

## 7. Context limits and overflow

- Trained context 262,144; served context equals `OLLAMA_CONTEXT_LENGTH` (`serving_context_length`, `ollama ps` CONTEXT column). The runner
  is started with `-c 4096 -np 1 --context-shift --keep 4 --flash-attn auto -b 512 -ub 512`.
- Chars per token of the synthetic filler text is about 4.8 (7200 characters of sources plus the 300-token system prompt gave 1822 to 1852
  prompt tokens); realistic text will be 3 to 5 characters per token, so 4 sources x 1800 characters is 1.8k to 3.0k prompt tokens plus
  `llm_max_tokens` 400: inside 4096 in every case measured or estimated. **k = 10 at 1800 characters does not fit:** `bench_llm.py --sources
  10 --chunk-chars 1800` failed 3/3 (HTTP 400), so `llm_max_sources` (default 4) is required with 4096, as D5 says.
- **Prompt longer than the context: HTTP 400, not silent truncation.** A 6390-token prompt on a 4096 server returned
  `{"error":{"message":"request (6390 tokens) exceeds the available context size (4096 tokens), try increasing it", ...}}`. The same prompt on
  the 8192 server was answered (2.3 s). The provider maps this to `LLMUnavailable("http_4xx")` (generic message, fail closed), so the plan's
  "Ollama silently truncates over-long prompts" does not apply to this build for prompt-only overflow; the count-only near-context warning
  (D5) is still useful for the next case.
- **Prompt that fits but leaves too little room to generate: silent context shift.** A 3958-token prompt with `max_tokens` 400 (1 case) logged
  `slot context shift, n_keep = 4, n_left = 4091, n_discard = 2045` and `truncated = 1`: the runner drops the older half of the context
  (keeping only the first 4 tokens) and keeps generating. A strict-schema answer is about 30 to 130 tokens, so this needs a prompt within about
  100 tokens of the limit; prompts of 4043 and 4093 tokens (max_tokens 400 and 16) completed with 3 tokens of output and no shift.
- A prompt of 3557 tokens at 4096 context found a code word placed at its very start (so nothing was lost below the limit).
- Does context matter for quality? Not measured here (no quality eval in this lane). For the 8192 arm of P5-R: 100% GPU needs all of
  `OLLAMA_FLASH_ATTENTION=1`, `OLLAMA_KV_CACHE_TYPE=q8_0`, `LLAMA_ARG_FIT_TARGET=150` (row 11, 403 MiB VRAM left), 20/20 schema checks
  passed on it, and answer latency was no worse than at 4096. Applying a change requires a server restart (or a Modelfile tag).

## 8. Alongside the dev stack

Stack from `scripts/dev_stack.ps1 up` (Postgres 16.2 stand-in + OpenFGA, plus `nkrag migrate` and `nkrag seed`) with the 4096 / 100% GPU
model loaded. `up` took 21 s; `down` freed ports 51337, 8080 and 8081 and left no postgres/openfga processes.

| Reading | Value |
|---|---|
| Available RAM, model loaded, no stack | 1518 MB (Windows "Memory Compression" about 2.4 GB) |
| Available RAM, model loaded, stack up | 1511 MB |
| Stack processes (working set) | OpenFGA 40 MB, postmaster 18 MB (6 postgres processes about 29 MB), supervisor and interpreter 20 MB |
| Minimum available RAM during 10 answers with the stack up (0.5 s samples) | 334 MB |
| Minimum available RAM during `nkrag ask` (full pipeline, fastembed in-process) | 407 MB |
| VRAM, model loaded, stack up / peak while answering | 3118 MiB / 3122 to 3136 MiB |
| Cold request latency with the stack up, 4 x 1200 | p50 1.83 s, p95 2.09 s |
| `nkrag llm-check` | `OK: server reachable, model qwen3:4b-instruct-2507-q4_K_M is available` (plus the "INJECTION_QUARANTINE off" warning) |
| `nkrag ask --user sam "What are the salary bands?"` | `ok`, 88 completion tokens, 1 citation, 3.4 s end to end (2.6 s of it in the LLM); `--user iris "...roadmap..."` was `refused` (1.15 s in the LLM, 5.6 s end to end) |

Warning: in two of the passes without the stack the sampler recorded available RAM reaching 0 MB (the standby list and compression store
absorb it, nothing crashed, no request failed). The machine has no safety margin: do not run HHEM or ProtectAI at the same time as the
answer model (section 4 of the plan already says so). Close browsers before measured runs (P3-R, P5-R).

## 9. Recommended defaults and findings for P1-F / P1-I

Applied nowhere by this lane (it edits no code or config); proposals for the lanes that own the files.

| Item | Finding | Proposed owner and change |
|---|---|---|
| GPU fit | defaults give 34%/66% CPU/GPU at 4k and 4 to 5x slower decode | P1-F `.env.example`, P1-I `docs/WINDOWS.md`/README: document `LLAMA_ARG_FIT_TARGET=150` (or `300` with `OLLAMA_FLASH_ATTENTION=1`, `OLLAMA_KV_CACHE_TYPE=q8_0`) beside `OLLAMA_CONTEXT_LENGTH=4096`; tell people to confirm `100% GPU` in `ollama ps`; state the 400 to 700 MiB VRAM headroom caveat |
| `llm_max_sources`, `llm_chunk_char_limit` | not the fit lever (KV cache is sized by `num_ctx`); defaults 4 and 1800 stay valid (4 x 1800 fits 4096 with margin) | no change |
| D3 property order | alphabetical on the wire | P1-F: prefix property names or amend D3 (section 4) |
| `OLLAMA_NO_CLOUD=1` | confirmed (403 on `-cloud` tags, `Ollama cloud disabled: true`) | drop "verify in P1-N" from `.env.example`; keep name-based `cloud` rejection; do not rely on `/api/show` remote fields (absent) |
| D5 overflow wording | prompt-only overflow is HTTP 400, not silent truncation | P1-F docs/comments only; fail-closed path already correct |
| `scripts/bench_llm.py` | identical body per run, cache-inflated prefill/TTFT | P1-C/P1-F fresh nonce per run, relabel TTFT |
| `llm-check` | does not warn about a partial GPU split (cannot know; `ollama ps` can) | optional: call `GET /api/ps` when the base URL is Ollama and report `size_vram < size` |
| digest in eval headers | digest above is the value to record | P3-H/P3-R read `/api/tags` at run start |

## 10. Reproduction notes

- Server per measurement: `ollama.exe serve` started with `OLLAMA_CONTEXT_LENGTH`, `OLLAMA_NUM_PARALLEL=1`, `OLLAMA_KEEP_ALIVE=30m`,
  `OLLAMA_NO_CLOUD=1`, `OLLAMA_HOST=127.0.0.1:11434` set in that process (plus the row's `OLLAMA_FLASH_ATTENTION`,
  `OLLAMA_KV_CACHE_TYPE`, `LLAMA_ARG_FIT_TARGET`), previous server killed first, stderr to a log (the "server config" line is the proof of
  the environment). The user-level environment already held `OLLAMA_CONTEXT_LENGTH=4096`, `OLLAMA_NUM_PARALLEL=1`,
  `OLLAMA_KEEP_ALIVE=30m` and `OLLAMA_NO_CLOUD=1` from the earlier attempt; this lane did not change it and set nothing permanent for 8k,
  `q8_0` or the fit target.
- On a normal Windows install the tray app starts the server with the user environment: after editing user variables, quit Ollama from
  the tray, start it again and confirm with `ollama ps` (CONTEXT, PROCESSOR). `LLAMA_ARG_FIT_TARGET` is read from the same environment.
- An orphan `ollama.exe serve` (pid 22048, parent gone, empty `server.log`) left by the earlier attempt held the model at 34%/66% when
  this lane started; it was stopped and replaced by servers whose environment is logged.
- Model blob and digest are recorded in section 2; the registry tag is mutable, so eval report headers must carry the digest.
