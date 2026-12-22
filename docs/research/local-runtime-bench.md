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
5. The tag lists the `thinking` capability in `/api/show`, but its chat template never opens a `<think>` block, so no reasoning is produced
   (verified in section 5).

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
FA made no difference in any row). "fit" is `LLAMA_ARG_FIT_TARGET` (MiB; default 1024).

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
